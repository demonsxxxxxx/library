"""Linux-only, one-run CIFS broker, invoked by a root systemd Accept=yes socket."""
from __future__ import annotations

import argparse
import ctypes
import ipaddress
import errno
import os
import re
import socket
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from library.share_index.connector import (
    CATALOGUE_VERSION, FRAME, MAX_ENTRIES, MAX_FILE_BYTES, MAX_HEADER, MAX_SCAN_BYTES, SUPPORTED_SUFFIXES,
    VERSION, BodyScope, ConnectorError, decode_header, encode_header, peer_uid, valid_path,
)

MAX_DEPTH = 24
MOUNT = "/usr/sbin/mount.cifs"
UMOUNT = "/usr/bin/umount"
FIXED_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"}
DIALECTS = ("3.1.1", "3.0")
DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
MS_RDONLY_NOSUID_NODEV_NOEXEC = 1 | 2 | 4 | 8
CIFS_OPTIONS_BYTES = 4096  # Conservative bound even on kernels with larger pages.


@dataclass(frozen=True)
class Target:
    server: ipaddress.IPv4Address
    share: str
    subtree: str
    domain: str
    source_id: str
    client_uid: int
    dialect: str = DIALECTS[0]
    server_name: str | None = None
    file: str | None = None
    username: str | None = None
    isolated_memory: bool = False
    catalogue: bool = False
    body_root: str | None = None
    body_branch: tuple[str, ...] = ()

    @property
    def version(self) -> int:
        return CATALOGUE_VERSION if self.catalogue else VERSION

    def __post_init__(self) -> None:
        if self.body_root is not None or self.body_branch:
            if not self.catalogue or not self.isolated_memory:
                raise ValueError('Body access requires an isolated catalogue')
            BodyScope(self.body_root or '', tuple(self.body_branch))
        if (
            (self.catalogue and (self.file is not None or not self.username))
            or not self.share or "/" in self.share or not valid_path(self.share)
            or not valid_path(self.subtree) or "," in self.subtree + self.share
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", self.domain)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", self.source_id)
            or self.client_uid <= 0
            or self.dialect not in DIALECTS
            or (self.server_name is not None and not _valid_server_name(self.server_name))
            or (self.file is not None and (
                not valid_path(self.file) or "/" in self.file
                or PurePosixPath(self.file).suffix.lower() not in SUPPORTED_SUFFIXES
            ))
            or (self.username is not None and not _valid_username(self.username))
        ):
            raise ValueError("invalid broker configuration")

    @property
    def share_unc(self) -> str:
        return f"//{self.server_name or self.server}/{self.share}"

    @property
    def subtree_unc(self) -> str:
        return f"{self.share_unc}/{self.subtree}"


def _valid_server_name(name: str) -> bool:
    return 0 < len(name) <= 253 and all(DNS_LABEL.fullmatch(part) for part in name.split("."))


def _valid_username(username: str) -> bool:
    return bool(
        0 < len(username) <= 128 and username == username.strip()
        and not any(c in username for c in "\\@,=/")
        and not any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in username)
    )


def _read_exact(sock: socket.socket, count: int) -> bytes:
    result = bytearray()
    while len(result) < count:
        chunk = sock.recv(count - len(result))
        if not chunk:
            raise ConnectorError("interrupted")
        result.extend(chunk)
    return bytes(result)


def _credentials(sock: socket.socket, target: Target) -> tuple[str, str]:
    if peer_uid(sock) != target.client_uid:
        raise ConnectorError("unavailable")
    msg = _receive(sock)
    return _validate_credentials(msg, target)


def _receive(sock: socket.socket) -> dict:
    size, = FRAME.unpack(_read_exact(sock, FRAME.size))
    if not 0 < size <= MAX_HEADER:
        raise ConnectorError("limit")
    return decode_header(_read_exact(sock, size))


def _validate_credentials(msg: dict, target: Target) -> tuple[str, str]:
    if (
        set(msg) != {"type", "version", "source_id", "username", "password"}
        or msg["type"] != "open" or type(msg["version"]) is not int or msg["version"] != target.version
        or msg["source_id"] != target.source_id
    ):
        raise ConnectorError("unavailable")
    user, password = msg["username"], msg["password"]
    if (
        not isinstance(user, str) or not _valid_username(user) or not isinstance(password, str)
        or not 0 < len(password) <= 512 or (target.username is not None and user != target.username)
        or password.startswith(" ") or (target.isolated_memory and target.dialect != "3.0" and "," in password)
        or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in password)
    ):
        raise ConnectorError("authentication")
    return user, password


def _private_mount_namespace() -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    # CLONE_NEWNS; then recursively mark the mount tree private (MS_REC | MS_PRIVATE).
    if libc.unshare(ctypes.c_int(0x00020000)) != 0 or libc.mount(
        None, b"/", None, ctypes.c_ulong(16384 | 262144), None,
    ) != 0:
        raise ConnectorError("unavailable")


def _common_options(target: Target) -> tuple[str, ...]:
    return (
        f"vers={target.dialect}", "sec=ntlmsspi", "seal", "nodfs",
        "nosharesock", "nounix", "soft", "cache=none", "actimeo=0", "iocharset=utf8",
        f"ip={target.server}",
    )


def _mount_options(target: Target, fd: int) -> str:
    # Keep the established helper invocation for IP-only deployments. An
    # explicitly named physical server uses the full UNC form for older helpers.
    prefix = (f"prefixpath={target.subtree}",) if target.server_name is None else ()
    return ",".join((
        "ro", "nosuid", "nodev", "noexec", "noauto", *_common_options(target), *prefix,
        f"credentials=/proc/self/fd/{fd}",
    ))


def _mount(point: Path, target: Target, credentials: tuple[str, str]) -> None:
    if target.isolated_memory:
        _mount_in_process(point, target, credentials)
        return
    fd = os.memfd_create("library-share-credentials", flags=os.MFD_CLOEXEC)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(os.dup(fd), "wb") as output:
            username, password = credentials
            output.write(f"username={username}\npassword={password}\ndomain={target.domain}\n".encode())
        del username, password, credentials
        os.lseek(fd, 0, os.SEEK_SET)
        unc = target.subtree_unc if target.server_name is not None else target.share_unc
        result = subprocess.run(
            [MOUNT, unc, str(point), "-o", _mount_options(target, fd)],
            pass_fds=(fd,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, env=FIXED_ENV, check=False, timeout=65,
        )
    finally:
        os.close(fd)
    if result.returncode:
        # Denial can come from the local runtime or the SMB server, not necessarily login.
        # Never return or log mount helper output (it can contain source details).
        code = "mount_denied" if re.search(rb"\bmount error\((?:1|13)\):", result.stderr) else "unavailable"
        raise ConnectorError(code)


def _mount_in_process(point: Path, target: Target, credentials: tuple[str, str]) -> None:
    username, password = credentials
    # The legacy CIFS parser and cifs-utils escape a literal comma as ',,'.
    # Do not assume that behavior on the unverified 3.1.1 syscall path.
    if target.dialect != "3.0" and "," in password:
        raise ConnectorError("authentication")
    host = target.server_name or str(target.server)
    # Explicit syscall: no fstab/automount consultation. Supply both the full
    # device path and the old CIFS parser's separate UNC and prefixpath keys.
    data = bytearray(",".join((
        f"unc=\\\\{host}\\{target.share}", f"prefixpath={target.subtree}", "port=445",
        *_common_options(target), f"domain={target.domain}", f"username={username}", "pass=",
    )).encode("utf-8"))
    data.extend(password.replace(",", ",,").encode("utf-8"))
    if len(data) >= CIFS_OPTIONS_BYTES:
        # Do not pass a partial option string if the kernel mount API would truncate it.
        data[:] = b"\x00" * len(data)
        raise ConnectorError("limit")
    data.extend(b"\x00" * (CIFS_OPTIONS_BYTES - len(data)))
    buffer = (ctypes.c_char * len(data)).from_buffer(data)
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        rc = libc.mount(
            target.subtree_unc.encode("utf-8"), os.fsencode(point), b"cifs",
            ctypes.c_ulong(MS_RDONLY_NOSUID_NODEV_NOEXEC), ctypes.byref(buffer),
        )
        if rc != 0:
            code = "mount_denied" if ctypes.get_errno() in {errno.EACCES, errno.EPERM} else "unavailable"
            raise ConnectorError(code)
    finally:
        ctypes.memset(ctypes.addressof(buffer), 0, len(data))


def _verify_mount(point: Path, target: Target, mountinfo: str) -> None:
    matching = []
    for line in mountinfo.splitlines():
        left, sep, right = line.partition(" - ")
        fields, fs = left.split(), right.split()
        if sep and len(fields) >= 6 and len(fs) >= 3 and _mountinfo_path(fields[4]) == str(point):
            matching.append((fields, fs))
    if len(matching) != 1:
        raise ConnectorError("unavailable")
    fields, fs = matching[0]
    flags, opts = set(fields[5].split(",")), set(fs[2].split(","))
    required = {"ro", f"vers={target.dialect}", "sec=ntlmsspi", "seal", "nodfs", f"addr={target.server}"}
    if not (
        fs[0] == "cifs" and {"ro", "nodev", "nosuid", "noexec"} <= flags and required <= opts
        and _bound_subtree(target, _mountinfo_path(fs[1]), _mountinfo_path(fields[3]), opts)
    ):
        raise ConnectorError("unavailable")


def _bound_subtree(target: Target, source: str, mount_root: str, opts: set[str]) -> bool:
    source = source.replace("\\", "/")
    if not source.startswith("//"):
        return False
    host, _, path = source[2:].partition("/")
    if not host or host.lower() not in {str(target.server), (target.server_name or "").lower()}:
        return False
    # CIFS can expose a prefixpath as the mounted UNC, the VFS root, or a
    # superblock option. All reported subtree signals must agree exactly.
    root = f"/{target.subtree}"
    prefixes = {_mountinfo_path(opt.split("=", 1)[1]).replace("\\", "/") for opt in opts if opt.startswith("prefixpath=")}
    if prefixes and prefixes not in ({target.subtree}, {root}):
        return False
    if mount_root not in {"/", root}:
        return False
    return path == f"{target.share}{root}" or (
        path == target.share and (mount_root == root or bool(prefixes))
    )


def _mountinfo_path(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _unchanged(before: os.stat_result, after: os.stat_result) -> None:
    if _stamp(before) != _stamp(after):
        raise ConnectorError("source_changed")


def _send(sock: socket.socket, **header: object) -> None:
    sock.sendall(encode_header(header))


class Scan:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.entries = self.files = self.source_bytes = 0

    def single(self, fd: int, name: str) -> None:
        # The selector is a basename under the verified mount root. No directory
        # enumeration (including existence probes for other files) is needed.
        root = os.fstat(fd)
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_dev != root.st_dev:
            raise ConnectorError("source_read")
        self.file(fd, name, name, info)
        _unchanged(info, os.stat(name, dir_fd=fd, follow_symlinks=False))

    def walk(self, fd: int, prefix: str, dev: int, depth: int = 0) -> None:
        if depth > MAX_DEPTH:
            raise ConnectorError("limit")
        before = os.fstat(fd)
        # Iterate with scandir rather than allocating an unbounded directory list.
        with os.scandir(fd) as entries:
            for entry in entries:
                self.entries += 1
                if self.entries > MAX_ENTRIES:
                    raise ConnectorError("limit")
                name = entry.name
                path = f"{prefix}/{name}" if prefix else name
                if not valid_path(path):
                    raise ConnectorError("source_read")
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if info.st_dev != dev:
                    raise ConnectorError("source_read")
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        _unchanged(info, os.fstat(child))
                        self.walk(child, path, dev, depth + 1)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(info.st_mode):
                    self.file(fd, name, path, info)
                else:
                    # A reparse/symlink/special file must not be interpreted as an absent file.
                    raise ConnectorError("source_read")
                _unchanged(info, os.stat(name, dir_fd=fd, follow_symlinks=False))
        _unchanged(before, os.fstat(fd))

    def file(self, directory: int, name: str, path: str, info: os.stat_result) -> None:
        self.files += 1
        if PurePosixPath(path).suffix.lower() not in SUPPORTED_SUFFIXES:
            _send(self.sock, type="file", path=path, mtime_ns=info.st_mtime_ns, size=None)
            return
        remaining = info.st_size
        self.source_bytes += remaining
        if not 0 <= remaining <= MAX_FILE_BYTES or self.source_bytes > MAX_SCAN_BYTES:
            raise ConnectorError("limit")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=directory)
        try:
            _unchanged(info, os.fstat(fd))
            body = bytearray()
            while remaining:
                chunk = os.read(fd, min(remaining, 128 * 1024))
                if not chunk:
                    raise ConnectorError("source_changed")
                body.extend(chunk)
                remaining -= len(chunk)
            if os.read(fd, 1):
                raise ConnectorError("source_changed")
            _unchanged(info, os.fstat(fd))
        finally:
            os.close(fd)
        _unchanged(info, os.stat(name, dir_fd=directory, follow_symlinks=False))
        _send(self.sock, type="file", path=path, mtime_ns=info.st_mtime_ns, size=len(body))
        self.sock.sendall(body)


def _selected(scan: Scan, root: int, dev: int, scope: BodyScope, request: dict) -> None:
    path, size, stamp = request.get('path'), request.get('size'), request.get('modified')
    if (set(request) != {'type', 'path', 'size', 'modified'} or not isinstance(path, str)
            or type(size) is not int or type(stamp) is not int or not scope.accepts(path, size)
            or len(PurePosixPath(path).parts) > MAX_DEPTH + 1):
        raise ConnectorError('source_read')
    parts = path.split('/')
    fd = os.dup(root)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            if os.fstat(fd).st_dev != dev:
                raise ConnectorError('source_read')
        info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_dev != dev:
            raise ConnectorError('source_read')
        if (info.st_size, info.st_mtime_ns) != (size, stamp):
            raise ConnectorError('source_changed')
        scan.file(fd, parts[-1], path, info)
    except ConnectorError as exc:
        if exc.code != 'source_changed':
            raise
        _send(scan.sock, type='unavailable', path=path)
    except (FileNotFoundError, PermissionError):
        _send(scan.sock, type='unavailable', path=path)
    finally:
        os.close(fd)


def _list_directories(sock: socket.socket, root: int, scope: BodyScope | None = None) -> int:
    """Directory-only by default. A body session cannot mix reads and listings."""
    dev = os.fstat(root).st_dev
    total = 0
    scan = Scan(sock)
    operation = None
    while True:
        request = _receive(sock)
        if request == {"type": "finish"}:
            return total
        if operation is None:
            operation = request.get('type')
        if request.get('type') != operation:
            raise ConnectorError('source_read')
        if operation == 'read' and scope is not None:
            if total >= MAX_ENTRIES:
                raise ConnectorError('limit')
            _selected(scan, root, dev, scope, request)
            total += 1
            continue
        path = request.get("path")
        if (set(request) != {"type", "path"} or request["type"] != "list"
                or not isinstance(path, str) or (path and not valid_path(path))
                or len(PurePosixPath(path).parts) > MAX_DEPTH):
            raise ConnectorError("source_read")
        fd = os.dup(root)
        try:
            for part in PurePosixPath(path).parts:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
                if os.fstat(fd).st_dev != dev:
                    raise ConnectorError("source_read")
            before = os.fstat(fd)
            count = 0
            with os.scandir(fd) as children:
                for child in children:
                    info = child.stat(follow_symlinks=False)
                    directory = stat.S_ISDIR(info.st_mode)
                    if info.st_dev != dev or not (directory or stat.S_ISREG(info.st_mode)):
                        raise ConnectorError("source_read")
                    count += 1
                    if count > MAX_ENTRIES:
                        raise ConnectorError("limit")
                    _send(sock, type="entry", name=child.name, directory=directory,
                          size=0 if directory else info.st_size, modified=info.st_mtime_ns)
            _unchanged(before, os.fstat(fd))
            _send(sock, type="listed", entries=count)
            total += count
        except FileNotFoundError:
            # A previously queued directory or one of its children disappeared.
            # Abort this enumeration; only a fresh listing can establish its replacement.
            raise ConnectorError("source_changed") from None
        finally:
            os.close(fd)


def _serve(sock: socket.socket, target: Target, scratch: Path) -> None:
    if target.isolated_memory:
        _isolated_memory_policy(scratch)
    else:
        _host_policy(scratch)
    _private_mount_namespace()
    sock.settimeout(35)
    count = _mount_and_scan(sock, target, scratch)
    # Library may publish only once the mount has been released and its mountpoint removed.
    _send(sock, type="done", entries=count)


def _host_policy(scratch: Path) -> None:
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # A piped coredump collector is allowed to ignore RLIMIT_CORE. Require
    # documented host policy that makes the limit effective for mount helpers.
    if Path("/proc/sys/kernel/core_pattern").read_text().lstrip().startswith("|"):
        raise ConnectorError("unavailable")
    swap = Path("/proc/swaps").read_text().splitlines()
    if len(swap) != 1 or not swap[0].startswith("Filename"):
        raise ConnectorError("unavailable")
    _verify_scratch(scratch)


def _isolated_memory_policy(scratch: Path) -> None:
    from library.share_index.memory import protect_process

    try:
        protect_process()
    except OSError:
        raise ConnectorError("unavailable") from None
    _verify_scratch(scratch)


def _verify_scratch(scratch: Path) -> None:
    info = scratch.lstat()
    if (
        scratch.parent != Path("/run") or not scratch.name.startswith("library-share-broker-")
        or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077
    ):
        raise ConnectorError("unavailable")


def _mount_and_scan(sock: socket.socket, target: Target, scratch: Path) -> int:
    credentials = _credentials(sock, target)
    point = scratch / "source"
    point.mkdir(mode=0o700)
    try:
        _mount(point, target, credentials)
        del credentials
        _verify_mount(point, target, _mountinfo())
        root = os.open(point, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _send(sock, type="ready", version=target.version, source_id=target.source_id)
            if target.catalogue:
                scope = BodyScope(target.body_root, tuple(target.body_branch)) if target.body_root else None
                return _list_directories(sock, root, scope)
            scan = Scan(sock)
            if target.file is None:
                scan.walk(root, "", os.fstat(root).st_dev)
            else:
                scan.single(root, target.file)
        finally:
            os.close(root)
    finally:
        # Including mount-helper failure: it may have mounted before timing out.
        if _is_mounted(point):
            if target.isolated_memory:
                _unmount_in_process(point)
            else:
                _unmount(point)
        # Never recursively remove a directory that may still be a mount.
        point.rmdir()
    return scan.files


def _is_mounted(point: Path) -> bool:
    return any(line.split()[4] == str(point) for line in _mountinfo().splitlines())


def _mountinfo() -> str:
    return Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape")


def _unmount(point: Path) -> None:
    result = subprocess.run(
        [UMOUNT, str(point)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, env=FIXED_ENV, check=False, timeout=10,
    )
    if result.returncode or _is_mounted(point):
        raise ConnectorError("unavailable")


def _unmount_in_process(point: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.umount2(os.fsencode(point), 0) != 0 or _is_mounted(point):
        raise ConnectorError("unavailable")


def _main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", type=ipaddress.IPv4Address, required=True)
    parser.add_argument("--share", required=True)
    parser.add_argument("--subtree", required=True)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--source-id", required=True)
    parser.add_argument("--client-uid", type=int, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--dialect", choices=DIALECTS, default=DIALECTS[0])
    parser.add_argument("--server-name")
    parser.add_argument("--file")
    parser.add_argument("--username")
    parser.add_argument("--catalogue", action="store_true")
    parser.add_argument("--body-root")
    parser.add_argument("--body-branch", action="append", default=[])
    parser.add_argument("--isolated-memory", action="store_true")
    arguments = vars(parser.parse_args())
    scratch = arguments.pop("scratch")
    target = Target(**arguments)
    with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        # Never surface a traceback/local variables, credentials, or remote paths.
        try:
            _serve(sock, target, scratch)
        except (ConnectorError, OSError, subprocess.SubprocessError, ValueError, MemoryError) as exc:
            code = exc.code if isinstance(exc, ConnectorError) else "source_read"
            try:
                _send(sock, type="error", code=code)
            except OSError:
                pass


if __name__ == "__main__":
    _main()

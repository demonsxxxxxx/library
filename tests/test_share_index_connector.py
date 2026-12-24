import asyncio
import ctypes
import errno
import importlib.util
import ipaddress
import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from library.share_index import connector
from library.share_index.connector import BrokerConnector, ConnectorError, SourceFile, encode_header


@pytest.fixture(scope="module")
def broker():
    path = Path(__file__).resolve().parents[1] / "scripts" / "share_index_broker.py"
    spec = importlib.util.spec_from_file_location("share_index_broker_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name)


@pytest.fixture
def target(broker):
    return broker.Target(ipaddress.IPv4Address("192.0.2.10"), "share", "A folder/Personal", "CORP", "v1", 1234)


def test_fixed_mount_options_and_verified_target(broker, target):
    # Inspect options without mounting anything or constructing a real password.
    opts = set(broker._mount_options(target, 7).split(","))
    assert {
        "ro", "nodfs", "noexec", "nosuid", "nodev", "noauto", "seal", "sec=ntlmsspi", "vers=3.1.1",
        "ip=192.0.2.10", "prefixpath=A folder/Personal", "credentials=/proc/self/fd/7",
    } <= opts
    assert target.subtree_unc == "//192.0.2.10/share/A folder/Personal"
    point = Path("/run/library-share-broker-example/source")
    valid = (
        f"27 20 0:22 /A\\040folder/Personal {point} ro,nosuid,nodev,noexec - cifs //192.0.2.10/share "
        "ro,vers=3.1.1,sec=ntlmsspi,seal,nodfs,addr=192.0.2.10"
    )
    broker._verify_mount(point, target, valid)
    for bad in (
        valid.replace("/A\\040folder/Personal", "/"), valid.replace("nodfs,", ""),
        valid.replace("seal,", ""), valid.replace("3.1.1", "3.0"), valid.replace("ro,nosuid", "rw,nosuid"),
        valid.replace("addr=192.0.2.10", "addr=192.0.2.11"), valid.replace("- cifs", "- ext4"),
    ):
        with pytest.raises(ConnectorError, match="^unavailable$"):
            broker._verify_mount(point, target, bad)


def test_explicit_dialect_and_exact_legacy_mount_layouts(broker, target):
    target = replace(target, server_name="physical.example.test", dialect="3.0")
    point = Path("/run/library-share-broker-example/source")
    opts = set(broker._mount_options(target, 7).split(","))
    assert "vers=3.0" in opts and not any(opt.startswith("prefixpath=") for opt in opts)

    def mountinfo(root="/", source="//physical.example.test/share", other=""):
        return (
            f"27 20 0:22 {root} {point} ro,nosuid,nodev,noexec - cifs {source} "
            f"ro,vers=3.0,sec=ntlmsspi,seal,nodfs,addr=192.0.2.10{other}"
        )

    expected = "/A\\040folder/Personal"
    broker._verify_mount(point, target, mountinfo(root=expected))
    broker._verify_mount(point, target, mountinfo(source=f"//192.0.2.10/share{expected}"))
    broker._verify_mount(point, target, mountinfo(other=",prefixpath=A\\040folder/Personal"))
    for bad in (
        mountinfo(), mountinfo(root=f"{expected}-sibling"), mountinfo(root=expected, other=",prefixpath=outside"),
        mountinfo(root=expected, source="//dfs.example.test/share"),
        mountinfo(source=f"//physical.example.test/share{expected}-sibling"),
        mountinfo(root=expected) + "\n" + mountinfo(root=expected),
    ):
        with pytest.raises(ConnectorError, match="^unavailable$"):
            broker._verify_mount(point, target, bad)
    for invalid in ({"dialect": "2.1"}, {"server_name": "dfs.test/reset"}, {"file": "../fixture.docx"}):
        with pytest.raises(ValueError, match="^invalid broker configuration$"):
            replace(target, **invalid)


def test_isolated_mount_uses_only_syscall_and_clears_options(broker, target, monkeypatch):
    target = replace(target, server_name="physical.example.test", dialect="3.0", isolated_memory=True)
    saved_buffer = None
    expected_password = b"fixture=secret"

    class MountStub:
        def mount(self, source, point, fstype, flags, data):
            nonlocal saved_buffer
            assert source == b"//physical.example.test/share/A folder/Personal"
            assert fstype == b"cifs" and flags.value == 15
            saved_buffer = data._obj
            raw = ctypes.string_at(data)
            options, password = raw.rsplit(b",pass=", 1)
            assert password == expected_password
            assert {
                b"unc=\\\\physical.example.test\\share", b"prefixpath=A folder/Personal",
                b"vers=3.0", b"seal", b"sec=ntlmsspi", b"nodfs", b"ip=192.0.2.10",
                b"username=fake_user",
            } <= set(options.split(b","))
            return 0

    monkeypatch.setattr(broker.ctypes, "CDLL", lambda *_args, **_kwargs: MountStub())

    def no_subprocess(*_args, **_kwargs):
        pytest.fail("isolated mount must not exec a helper")

    monkeypatch.setattr(broker.subprocess, "run", no_subprocess)
    broker._mount(Path("/run/library-share-broker-example/source"), target, ("fake_user", "fixture=secret"))
    assert saved_buffer is not None and not any(bytes(saved_buffer))
    expected_password = b",,a,,,,vers=9,,"
    broker._mount(Path("/run/library-share-broker-example/source"), target, ("fake_user", ",a,,vers=9,"))
    assert not any(bytes(saved_buffer))
    with pytest.raises(ConnectorError, match="^authentication$"):
        unverified = replace(target, dialect="3.1.1")
        broker._mount(Path("/run/library-share-broker-example/source"), unverified, ("fake_user", "a,b"))
    with pytest.raises(ConnectorError, match="^limit$"):
        long_target = replace(target, subtree="字" * 2048)
        broker._mount(Path("/run/library-share-broker-example/source"), long_target, ("fake_user", "fixture"))


@pytest.mark.parametrize("number", [errno.EACCES, errno.EPERM])
def test_mount_permission_error_does_not_blame_credentials(broker, target, monkeypatch, number):
    class Denied:
        def mount(self, *_):
            ctypes.set_errno(number)
            return -1

    denied = Denied()
    monkeypatch.setattr(broker.ctypes, "CDLL", lambda *_args, **_kwargs: denied)
    with pytest.raises(ConnectorError, match="^mount_denied$"):
        broker._mount(Path("/run/library-share-broker-example/source"), replace(target, isolated_memory=True),
                      ("fake_user", "synthetic-secret"))


class FakeSocket:
    def __init__(self, request=None):
        self.request = bytearray(encode_header(request) if request is not None else b"")
        self.sent = []

    def recv(self, count):
        value = self.request[:count]
        del self.request[:count]
        return bytes(value)

    def sendall(self, value):
        self.sent.append(bytes(value))

    def settimeout(self, seconds):
        pass


def _request(**overrides):
    return {
        "type": "open", "version": 1, "source_id": "v1", "username": "fake_user",
        "password": "fixture-only,=secret", **overrides,
    }


def test_credentials_reject_untrusted_peer_target_and_option_injection(broker, target, monkeypatch):
    monkeypatch.setattr(broker, "peer_uid", lambda _: 101)
    unauthorized = FakeSocket(_request())
    with pytest.raises(ConnectorError, match="^unavailable$"):
        broker._credentials(unauthorized, target)
    assert unauthorized.request == encode_header(_request())
    monkeypatch.setattr(broker, "peer_uid", lambda _: 1234)
    for payload, error in (
        (_request(host="different"), "unavailable"),
        (_request(source_id="different"), "unavailable"),
        (_request(username="OTHER\\alice"), "authentication"),
        (_request(password="fixture\ndomain=OTHER"), "authentication"),
    ):
        with pytest.raises(ConnectorError, match=f"^{error}$"):
            broker._credentials(FakeSocket(payload), target)
    assert broker._credentials(FakeSocket(_request()), target) == ("fake_user", "fixture-only,=secret")
    fixed = replace(target, username="fake_user", isolated_memory=True)
    with pytest.raises(ConnectorError, match="^authentication$"):
        broker._credentials(FakeSocket(_request(username="other", password="no-comma")), fixed)
    with pytest.raises(ConnectorError, match="^authentication$"):
        broker._credentials(FakeSocket(_request()), fixed)
    assert broker._credentials(FakeSocket(_request(password="no-comma")), fixed) == ("fake_user", "no-comma")
    assert broker._credentials(FakeSocket(_request()), replace(fixed, dialect="3.0")) == (
        "fake_user", "fixture-only,=secret",
    )


def test_unsupported_file_is_never_opened(broker):
    info = Path(__file__).stat()
    sock = FakeSocket()
    broker.Scan(sock).file(-1, "fixture.txt", "fixture.txt", info)
    expected = {"type": "file", "path": "fixture.txt", "mtime_ns": info.st_mtime_ns, "size": None}
    assert sock.sent == [encode_header(expected)]


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Linux descriptor semantics required")
def test_supported_file_never_follows_replacement_link(broker, tmp_path):
    original = tmp_path / "fixture.docx"
    original.write_bytes(b"original")
    info = original.stat()
    sock = FakeSocket()
    scan = broker.Scan(sock)
    link = tmp_path / "link.docx"
    link.symlink_to(original)
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(OSError):
            scan.file(directory, link.name, link.name, info)
        assert not sock.sent
        scan.file(directory, original.name, original.name, info)
        assert sock.sent[-1] == b"original"
    finally:
        os.close(directory)


@pytest.mark.parametrize("selected", [None, "only.docx"])
def test_done_emitted_only_after_cleanup(broker, target, monkeypatch, tmp_path, selected):
    target = replace(target, file=selected)
    point = tmp_path / "source"
    mounted = False
    events = []

    def mount(where, actual_target, credentials):
        nonlocal mounted
        assert where == point and point.is_dir() and actual_target == target
        assert credentials == ("fake_user", "fixture-only,=secret")
        mounted = True
        events.append("mounted")

    def unmount(where):
        nonlocal mounted
        assert where == point and mounted
        mounted = False
        events.append("unmounted")

    class FixtureScan:
        files = 3

        def __init__(self, _sock):
            pass

        def walk(self, _root, _prefix, _dev):
            assert mounted and selected is None
            events.append("scanned")

        def single(self, _root, basename):
            assert mounted and basename == selected == "only.docx"
            events.append("scanned")

    actual_os = broker.os
    # Stand-in descriptors are used only to exercise lifecycle, not path safety.
    class TestOS:
        O_RDONLY = O_DIRECTORY = O_NOFOLLOW = 0

        def open(self, path, *_args):
            assert path == point and mounted
            return actual_os.open(__file__, actual_os.O_RDONLY)

        close = staticmethod(actual_os.close)
        fstat = staticmethod(actual_os.fstat)

    monkeypatch.setattr(broker, "_host_policy", lambda _: None)
    monkeypatch.setattr(broker, "_private_mount_namespace", lambda: None)
    monkeypatch.setattr(broker, "peer_uid", lambda _: target.client_uid)
    monkeypatch.setattr(broker, "_mount", mount)
    monkeypatch.setattr(broker, "_verify_mount", lambda *_: None)
    monkeypatch.setattr(broker, "_mountinfo", lambda: "")
    monkeypatch.setattr(broker, "_is_mounted", lambda _: mounted)
    monkeypatch.setattr(broker, "_unmount", unmount)
    monkeypatch.setattr(broker, "Scan", FixtureScan)
    monkeypatch.setattr(broker, "os", TestOS())
    sock = FakeSocket(_request())
    broker._serve(sock, target, tmp_path)
    assert events == ["mounted", "scanned", "unmounted"] and not point.exists()
    assert sock.sent == [_ready(), encode_header({"type": "done", "entries": 3})]

    def cleanup_error(*args):
        raise ConnectorError("unavailable")

    monkeypatch.setattr(broker, "_unmount", cleanup_error)
    failed = FakeSocket(_request())
    with pytest.raises(ConnectorError, match="^unavailable$"):
        broker._serve(failed, target, tmp_path)
    assert failed.sent == [_ready()] and point.is_dir()


def _ready():
    return encode_header({"type": "ready", "version": 1, "source_id": "v1"})


def _file(path="样本.docx", size=4):
    return encode_header({"type": "file", "path": path, "mtime_ns": 42, "size": size})


class FakeWriter:
    def __init__(self):
        self.transport = self
        self.data = []
        self.closed = False

    def get_extra_info(self, name):
        assert name == "socket"

    def write(self, data):
        self.data.append(data)

    async def drain(self):
        pass

    def abort(self):
        self.closed = True


def _connect_fake(monkeypatch, stream, uid=0):
    writer = FakeWriter()

    async def stream_connection(path):
        assert path == "/run/test.sock"
        reader = asyncio.StreamReader()
        reader.feed_data(stream)
        reader.feed_eof()
        return reader, writer

    monkeypatch.setattr(connector, "open_unix_connection", stream_connection)
    monkeypatch.setattr(connector, "peer_uid", lambda _: uid)
    return BrokerConnector("/run/test.sock", "v1"), writer


async def test_stream_read_only_documents_and_bind_source(monkeypatch):
    stream = _ready() + _file() + b"DATA" + _file("other.txt", None) + encode_header({"type": "done", "entries": 2})
    conn, writer = _connect_fake(monkeypatch, stream)
    async with conn.connect("fake_user", "fixture-only,=secret") as files:
        assert [row async for row in files] == [SourceFile("样本.docx", b"DATA", 42), SourceFile("other.txt", None, 42)]
    assert writer.closed
    assert writer.data == [encode_header(_request())]


async def test_untrusted_server_is_rejected_before_credential_write(monkeypatch):
    conn, writer = _connect_fake(monkeypatch, _ready(), uid=1001)
    with pytest.raises(ConnectorError, match="^unavailable$"):
        async with conn.connect("user", "secret"):
            pytest.fail("untrusted broker was accepted")
    assert writer.closed and not writer.data


@pytest.mark.parametrize(("stream", "error"), [
    (_ready() + _file() + b"DATA", "unavailable"),
    (_ready() + _file() + b"DA", "unavailable"),
    (_ready() + _file("../fixture.docx"), "source_read"),
    (_ready() + _file(size=connector.MAX_FILE_BYTES + 1), "source_read"),
    (_ready() + encode_header({"type": "done", "entries": 1}), "source_read"),
    (_ready() + encode_header({"type": "error", "code": "sensitive debug text"}), "unavailable"),
    (encode_header({"type": "error", "code": "authentication"}), "authentication"),
])
async def test_truncated_or_invalid_stream_never_completes(monkeypatch, stream, error):
    conn, writer = _connect_fake(monkeypatch, stream)
    with pytest.raises(ConnectorError, match=f"^{error}$"):
        async with conn.connect("user", "secret") as files:
            _ = [row async for row in files]
    assert writer.closed


async def test_catalogue_metadata_and_unmount_receipt(monkeypatch):
    ready = encode_header({"type": "ready", "version": 2, "source_id": "v1"})
    entry = {"type": "entry", "name": "odd\x7f.pdf", "directory": False, "size": 1 << 32,
             "modified": -11637568811298830500}
    stream = ready + encode_header(entry) + encode_header({"type": "listed", "entries": 1})
    _, writer = _connect_fake(monkeypatch, stream + encode_header({"type": "done", "entries": 1}))
    conn = BrokerConnector("/run/test.sock", "v1", catalogue=True)
    async with conn.connect("fixture", "test") as session:
        assert await session.listing("approved") == [("approved/odd\x7f.pdf", False, 1 << 32, entry["modified"])]
        await session.finish()
    assert writer.closed and writer.data[-1] == encode_header({"type": "finish"})
    for broken in (stream, stream + encode_header({"type": "done", "entries": 2}),
                   ready + encode_header({**entry, "name": "../other"})):
        _connect_fake(monkeypatch, broken)
        with pytest.raises(ConnectorError):
            async with conn.connect("fixture", "test") as session:
                await session.listing("approved")
                await session.finish()


async def test_scoped_reads_require_matching_metadata_and_receipt(monkeypatch):
    ready = encode_header({"type": "ready", "version": 2, "source_id": "v1"})
    file = {"type": "file", "path": "scope/a.pdf", "size": 3, "mtime_ns": 52}
    missing = encode_header({"type": "unavailable", "path": "scope/b.pdf"})
    done = encode_header({"type": "done", "entries": 2})
    conn = BrokerConnector("/run/test.sock", "v1", catalogue=True)
    _connect_fake(monkeypatch, ready + encode_header(file) + b"abc" + missing + done)
    async with conn.connect("fixture", "test") as session:
        assert await session.read_selected("scope/a.pdf", 3, 52) == b"abc"
        assert await session.read_selected("scope/b.pdf", 1, 42) is None
        await session.finish()
    for change in ({"size": 2}, {"mtime_ns": 51}, {"path": "other.pdf"}):
        _connect_fake(monkeypatch, ready + encode_header({**file, **change}) + b"abc" + done)
        with pytest.raises(ConnectorError):
            async with conn.connect("fixture", "test") as session:
                await session.read_selected("scope/a.pdf", 3, 52)


def test_catalogue_does_not_grant_body_access_by_default(broker, target, tmp_path):
    pinned = replace(target, username="fake_user", catalogue=True)
    with pytest.raises(ValueError):
        replace(pinned, body_root="active", body_branch=("data",))
    scope = connector.BodyScope("active", ("data",))
    req = {"type": "read", "path": "active/Alpha/data/doc.pdf", "size": 1, "modified": 1}
    with (tmp_path / "test").open("wb") as root:
        with pytest.raises(ConnectorError):
            broker._list_directories(FakeSocket(req), root.fileno())
        with pytest.raises(ConnectorError):
            broker._list_directories(FakeSocket({**req, "path": "active/Alpha/admin/doc.pdf"}), root.fileno(), scope)


def test_catalogue_is_operator_pinned_and_does_not_accept_v1(broker, target, monkeypatch, tmp_path):
    monkeypatch.setattr(broker, "peer_uid", lambda _: target.client_uid)
    with pytest.raises(ValueError):
        replace(target, catalogue=True)
    approved = replace(target, username="fake_user", catalogue=True)
    with pytest.raises(ConnectorError):
        broker._credentials(FakeSocket(_request()), approved)
    assert broker._credentials(FakeSocket(_request(version=2)), approved)[0] == "fake_user"
    with (tmp_path / "test").open("wb") as root:
        for path in ("..", "dir/../private", "/root", "bad\\root"):
            with pytest.raises(ConnectorError):
                broker._list_directories(FakeSocket({"type": "list", "path": path}), root.fileno())


def test_catalogue_disappearing_directory_is_not_a_permission_failure(broker, monkeypatch, tmp_path):
    class FileOps:
        O_RDONLY = O_DIRECTORY = O_NOFOLLOW = 0
        fstat = staticmethod(os.fstat)
        dup = staticmethod(os.dup)
        close = staticmethod(os.close)

        def open(self, *args, **kwargs):
            raise self.error

    ops = FileOps()
    monkeypatch.setattr(broker, 'os', ops)
    with (tmp_path / 'root').open('wb') as root:
        ops.error = FileNotFoundError()
        with pytest.raises(ConnectorError, match='^source_changed$'):
            broker._list_directories(FakeSocket({'type': 'list', 'path': 'moved'}), root.fileno())
        ops.error = PermissionError()
        with pytest.raises(PermissionError):
            broker._list_directories(FakeSocket({'type': 'list', 'path': 'denied'}), root.fileno())

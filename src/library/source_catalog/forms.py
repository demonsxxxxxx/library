"""Single-user selection from live source files. Nothing here is exposed to chat."""
from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import ZipFile

from lxml import etree

from library.config import get_settings
from library.document_revisions.encrypted_input import reject_encrypted_input
from library.document_revisions.models import DocumentRef
from library.document_revisions.weknora_office import project_office
from library.repositories.form_catalog import (
    Candidate, FolderNode, IncompleteCatalog, compact, draft_candidates, draft_role,
    match_scope, matches_project,
)
from library.services.form_labels import form_kind, locate_in_body, verify_title
from library.services.form_selection import (
    UNCONFIRMED, dated, latest, parse_question, version_label, version_number,
)

from .manifest import Inventory, SourceUnavailable

_READ_LIMIT = 32 * 1024**2
_UNAVAILABLE = "无法核实当前来源，请检查访问权限和扫描状态后重新选版。"
_CHANGED = "来源或版本已变化，请刷新清单并重新选版。"
_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


@dataclass(frozen=True)
class Answer:
    message: str
    originals: tuple[str, ...] = ()
    register: tuple[str, ...] = ()


def _has_edits(data: bytes) -> bool:
    # Run only after the Office package size checks. Do not read comments,
    # authors, values or any external XML resources for the review indicator.
    with ZipFile(BytesIO(data)) as archive:
        doc = etree.fromstring(archive.read("word/document.xml"), parser=etree.XMLParser(
            resolve_entities=False, no_network=True,
        ))
    return any(next(doc.iter(_WORD + tag), None) is not None
               for tag in ("ins", "del", "moveFrom", "moveTo", "rPrChange", "pPrChange"))


def _verify(data: bytes, name: str, kind: str, digest: str, version: str):
    ref = DocumentRef(file_id=digest, entry_id=digest, sha256=digest)
    try:
        settings = get_settings()
        reject_encrypted_input(data, "docx")
        body, _, _ = project_office(
            data, document=ref, filename=name, fmt="docx", max_input=_READ_LIMIT, private=True,
            python=settings.pdf_revision_weknora_python, checkout=settings.pdf_revision_weknora_source,
        )
        if not verify_title(body.separator.join(body.fragments), kind, version):
            return None
        return body, _has_edits(data)
    except Exception:  # Third-party ZIP/OOXML exceptions can include private paths and text.
        return None


def _scope(paths: Iterable[str], question: str):
    folders = {p: FolderNode(p, p.rpartition("/")[0] or None, compact(p.rpartition("/")[2]))
               for p in paths}
    return match_scope(folders, question)


def _records(paths: Iterable[str], stage: str, project: str) -> list[Candidate]:
    records = []
    for path in paths:
        if "表" not in path.rpartition("/")[2]:
            continue
        parts = PurePosixPath(path).relative_to(stage).parts
        entry = Candidate(path, parts[-1], path, tuple(map(compact, parts[:-1])))
        if form_kind(entry.name) and matches_project(entry, project):
            records.append(entry)
    return records


def _register(records: list[Candidate], kinds: tuple[str, ...]) -> tuple[str, ...]:
    """Current project view over the metadata inventory. No cached paths or field values."""
    labels = {"internal": "内部稿", "excluded": "模板、历史等已排除",
              "other_branch": "交付、反馈等其他用途", "unclassified": "用途待核"}
    lines = []
    for kind in kinds:
        counts = Counter()
        for entry in records:
            if form_kind(entry.name) != kind:
                continue
            role = draft_role(entry)
            label = labels[role]
            if role == "internal":
                number = version_number(entry.name)
                label += " " + (version_label(number) if number else "版号待核")
                if stamp := dated(entry.name):
                    label += f" {stamp}"
            counts[label] += 1
        if counts:
            lines.append(kind + "：" + "；".join(f"{k} × {v}" for k, v in sorted(counts.items())))
    return tuple(lines)


class SourceSession:
    """Keep only scope and content pins in memory, never persist questions or bodies."""

    def __init__(self, inventory: Inventory):
        self.inventory = inventory
        self._question = ""
        self._stage = ""
        self._pins: dict[str, tuple[str, str]] = {}

    def _clear(self):
        self._question = self._stage = ""
        self._pins.clear()

    def ask(self, message: str) -> Answer:
        try:
            return self._answer(message)
        except (OSError, sqlite3.Error, SourceUnavailable, IncompleteCatalog):
            self._clear()
            return Answer(_UNAVAILABLE)

    def _answer(self, message: str) -> Answer:
        request = parse_question(message)
        if not request or not request.followup:
            self._clear()
        if not request or (request.followup and not self._pins):
            return Answer("请先指定项目、申报阶段和情况信息表重新选版。")
        if request.submitted:
            return Answer(UNCONFIRMED)
        kinds = request.kinds or tuple(self._pins)
        if request.followup and not set(kinds).issubset(self._pins):
            return Answer("上一轮未核实这张表，请重新选版。")
        generation, paths = self.inventory.folders()
        question = self._question or message
        scope = _scope(paths, question)
        if not scope:
            self._clear()
            return Answer("无法唯一确定项目和申报阶段，请核对当前可见目录。")
        if request.followup and self._stage != scope.stage:
            self._clear()
            return Answer(_CHANGED)
        current_paths = self.inventory.current_level(paths, scope.stage.count("/") + 1)
        if _scope(current_paths, question) != scope:
            self._clear()
            return Answer(_CHANGED)
        project = compact(scope.project.rpartition("/")[2])
        files = {item.path: item for item in self.inventory.live_files(scope.stage, generation)}
        records = _records(files, scope.stage, project)
        entries = draft_candidates(records, require_internal=True)
        snapshot = _records(self.inventory.file_paths(scope.stage, generation), scope.stage, project)
        registered = draft_candidates(snapshot, require_internal=True)
        lines, originals, pins = [], [], {}
        for kind in kinds:
            title = kind + "情况信息表"
            entry, version = latest(entries, kind)
            # Missing or newly hidden contenders must not resolve a tie or promote older copies.
            if any(form_kind(old.name) == kind and old.entry_id not in files for old in registered):
                lines.append(f"{title}：{_CHANGED}")
                continue
            if not entry:
                if not any(form_kind(e.name) == kind for e in entries) and any(
                    form_kind(e.name) == kind for e in records
                ):
                    version = "发现同类资料，但用途不符或不明，无法推荐内部稿。"
                lines.append(f"{title}：{version}")
                continue
            if request.followup and entry.entry_id != self._pins[kind][0]:
                lines.append(f"{title}：{_CHANGED}")
                continue
            item = files[entry.entry_id]
            if not entry.name.casefold().endswith(".docx"):
                lines.append(f"{title}：最新候选不是可核实的 Word 底稿，不能推荐旧版。")
                continue
            data = self.inventory.read(item, _READ_LIMIT)
            digest = sha256(data).hexdigest()
            if request.followup and digest != self._pins[kind][1]:
                lines.append(f"{title}：{_CHANGED}")
                continue
            evidence = _verify(data, entry.name, kind, digest, version)
            self.inventory.check_item(item)
            if not evidence:
                lines.append(f"{title}：无法核实原件或标题，不能推荐旧版。")
                continue
            body, edits = evidence
            pins[kind] = item.path, digest
            if request.field:
                location = locate_in_body(request.field, body.tables, body.fragments)
                if not location:
                    continue
                lines.append(f"{title} {version} 中「{request.field}」{location.description}")
            else:
                stamp = dated(entry.name)
                when = f"（文件名日期 {stamp}）" if stamp else ""
                note = "有修订标记，请先复核。" if edits else ""
                lines.append(f"{title}：内部撰写版 {version}{when}。{note}")
            originals.append(item.path)
        self.inventory.require_current(generation)
        if not request.followup and pins:
            self._stage, self._question, self._pins = scope.stage, message, pins
        if request.field and pins and not originals:
            lines.append(f"在当前底稿可读正文中未找到「{request.field}」的位置证据。")
        if not request.field and originals:
            lines.append("仅限当前可见的内部撰写稿，未核实已审定或递交。")
        register = _register(records, kinds) if not request.followup else ()
        return Answer("\n".join(lines), tuple(originals), register)

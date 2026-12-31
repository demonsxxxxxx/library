"""Exercise the owner-only command with a synthetic catalogue and mock socket."""

import io
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

import pytest
from test_share_agent import QUESTION, call, request, search
from test_share_agent import owner as owner_fixture
from test_share_partitions import A, B, PLAN
from test_share_partitions import store as store_fixture

from tools import share_owner_stdio as command
from tools.share_agent import _session

store = store_fixture
owner = owner_fixture
DIGEST = sha256(b"synthetic Word source").hexdigest()


def test_owner_startup_skips_upload_backend():
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import sys; import tools.share_owner_stdio; "
            "assert 'library.agent.tools' not in sys.modules; "
            "assert 'library.db.session' not in sys.modules",
        ],
        check=True,
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
    )


@pytest.fixture
def private_host(owner, store, monkeypatch):
    original, _ = owner
    with store._transaction() as db:
        # Only A gets a real SHA-256. B's fixture digest matches the content
        # row but cannot identify an approved source.
        db.execute("UPDATE body_job SET digest=? WHERE path=?", (DIGEST, A))
        db.execute(
            """INSERT INTO body_content(digest,parser,suffix,text)
               SELECT ?,parser,suffix,text FROM body_content WHERE digest='same'""",
            (DIGEST,),
        )

    sessions = []

    @asynccontextmanager
    async def open_owner(*, allow_docx):
        with _session(original.client, store.path, store.source, PLAN, allow_docx) as session:
            sessions.append(session)
            yield session

    monkeypatch.setattr(command, "owner_session", open_owner)
    return sessions


@pytest.mark.parametrize("argv", [[], ["--native-docx"]])
def test_cli_exposes_only_session_tools(private_host, monkeypatch, argv):
    messages = [
        {"jsonrpc": "2.0", "method": "tools/list"},
        request("share_search", query=QUESTION, terms=["交付记录"]),
        request("share_search", query=QUESTION, native_docx=True),
        request("share_read", ids=["unissued"]),
        request("share_read", ids=["unissued"], native_docx=True),
        request("share_read_page", candidate_id=A, page=1),
        request("read_files", ids=[A]),
    ]
    lines = [json.dumps({**message, "id": i}) for i, message in enumerate(messages)]
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(lines) + "\n"))
    monkeypatch.setattr(sys, "stdout", output)
    assert command.main(argv) == 0
    replies = {m["id"]: m["result"] for m in map(json.loads, output.getvalue().splitlines())}
    assert {tool["name"] for tool in replies[0]["tools"]} == {"share_search", "share_read"}
    hits = json.loads(replies[1]["content"][0]["text"])["hits"]
    assert {h["relative_path"] for h in hits} == {A, B}
    assert {h["relative_path"] for h in hits if h["readable"]} == ({A} if argv else set())
    assert all("page_readable" not in h for h in hits)
    assert "甲 | 15" not in output.getvalue()
    errors = [
        "invalid_query",
        "unavailable_candidate",
        "invalid_read",
        "unknown_tool",
        "unknown_tool",
    ]
    for index, error in enumerate(errors, 2):
        assert replies[index]["isError"]
        assert json.loads(replies[index]["content"][0]["text"]) == {"error": error}
    (closed,) = private_host
    assert not closed.candidates and not closed.evidence


async def test_read_requires_host_opt_in_and_current_authority(private_host, store, monkeypatch):
    issued = []

    async def investigate(*, session_tools, **streams):
        session = session_tools
        denied = {"error": "unavailable_candidate"}
        if issued:
            assert await call(session, "share_read", ids=issued) == denied
        batch = await search(session)
        assert len(batch) == 2
        assert await call(session, "share_read", ids=batch) == denied
        ids = [key for key in batch if session.candidates[key].path == A]
        issued[:] = ids
        result = await call(session, "share_read", ids=ids, term="交付记录")
        if len(private_host) == 1:
            assert result == denied and not session.evidence
            return 0
        passage = result["passages"][0]
        replay = await call(session, "share_read", ids=ids, term="交付记录")
        assert replay["passages"][0]["text"] == passage["text"]
        evidence = passage["evidence_id"]
        assert await session.verify([(evidence, "甲 | 18")]) is None
        (proof,) = await session.verify([(evidence, "甲 | 15")])
        assert proof["digest"] == DIGEST and proof["path"] == A
        store.pause_grant(revoke=True)
        assert await call(session, "share_read", ids=ids) == {"error": "source_changed"}
        assert await session.verify([(evidence, "甲 | 15")]) is None
        assert await call(session, "share_read", ids=ids) == denied
        return 0

    monkeypatch.setattr(command, "run_stdio_server", investigate)
    assert await command._serve(native_docx=False) == 0
    assert await command._serve(native_docx=True) == 0
    assert all(not session.evidence and not session.candidates for session in private_host)


def test_owner_startup_errors_are_private(monkeypatch, capsys):
    def unavailable(*, allow_docx):
        raise PermissionError("private path or credential")

    monkeypatch.setattr(command, "owner_session", unavailable)
    assert command.main([]) == 1
    captured = capsys.readouterr()
    assert not captured.out and captured.err == "Private share session unavailable.\n"


@pytest.mark.parametrize("flag", ["--native", "--pdf", "--server"])
def test_rejects_alternative_options(flag):
    with pytest.raises(SystemExit) as stop:
        command.main([flag])
    assert stop.value.code == 2

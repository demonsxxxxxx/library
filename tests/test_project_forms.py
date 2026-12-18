"""Synthetic Word originals through upload, ingestion, chat, SSE and replay."""
from __future__ import annotations

import asyncio
from io import BytesIO
from unittest.mock import AsyncMock, Mock

import pytest
from docx import Document
from sqlalchemy import update

from library.agent import runtime
from library.agent.project_forms import answer_project_forms
from library.api.routes_chat import CLIENT_STOPPED_MESSAGE
from library.config import get_settings
from library.db.models import File, FileEntry
from library.db.session import session_scope
from library.storage import get_storage
from library.tasks.handlers.ingest_file import handle_ingest_file
from test_pilot_document_search import pilot as pilot

PROJECT = "/星澜工程/申报阶段甲"
QUESTION = "我要写【星澜工程】【申报阶段甲】，研制和生产情况信息表应该用哪版？"
MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


async def _upload(client, kind, version, *, path=PROJECT, title=None, ingest=True, suffix=""):
    name = f"{kind}情况信息表-{version}{suffix}.docx"
    doc = Document()
    doc.add_heading(title or kind + "情况信息表", level=1)
    doc.add_paragraph(f"测试文号 {version}{suffix} {path}")
    if version == "V1":
        doc.add_paragraph("注册地址：仅供历史核对")
    elif kind == "研制":
        doc.add_paragraph("请在说明中注明申报单位。")
    else:
        table = doc.add_table(rows=2, cols=3)
        for i, label in enumerate(["委托单位", "受托单位"]):
            table.cell(i, 0).text = label
            table.cell(i, 1).text = "生产单位："
            table.cell(i, 2).text = f"private-value-{i}"
    data = BytesIO()
    doc.save(data)
    result = await client.post("/v1/upload", params={"remote_path": f"{path}/{name}"},
                               files={"file": (name, data.getvalue(), MIME)})
    assert result.status_code == 201, result.text
    ids = result.json()
    if ingest:
        await handle_ingest_file({"file_id": ids["file_id"]})
    return ids, data.getvalue()


async def _session(client):
    response = await client.post("/v1/sessions", json={})
    assert response.status_code == 201
    return response.json()["session_id"]


async def _chat(client, sid, question):
    stream = await client.post(f"/v1/chat/{sid}", json={"query": question, "mode": "auto"})
    assert stream.status_code == 200
    frames = stream.text.replace("\r\n", "\n").split("\n\n")
    assert "event: done" in stream.text and "event: error" not in stream.text, stream.text
    answer = next(frame for frame in frames if "event: answer\n" in frame)
    live = "\n".join(line.removeprefix("data: ") for line in answer.splitlines()
                     if line.startswith("data:"))
    replay = await client.get(f"/v1/sessions/{sid}/messages")
    turn = replay.json()["turns"][-1]
    assert turn["ended_at"] and turn["metrics"]["llm_calls"] == 0
    assert live == turn["agent_response"]
    assert "draft_revision=" not in live
    return live


async def test_five_turns_use_only_the_current_originals(pilot, monkeypatch):
    model = Mock(side_effect=AssertionError("form selection must not invoke an LLM"))
    monkeypatch.setattr(runtime, "get_chat_client", model)
    for kind in ("研制", "生产"):
        await _upload(pilot, kind, "V1")
    development, dev_data = await _upload(pilot, "研制", "V2")
    production, prod_data = await _upload(pilot, "生产", "V2", path=PROJECT + "/撰写稿")
    for directory in [PROJECT + "/待更新模板", PROJECT + "/备份", "/其他工程/申报阶段甲",
                      "/星澜工程/申报阶段乙"]:
        await _upload(pilot, "生产", "V9", path=directory, suffix="-final")
    await _upload(pilot, "研制", "V7", suffix="-模板")
    sid = await _session(pilot)
    chosen = await _chat(pilot, sid, QUESTION)
    assert chosen.count("内部撰写版 V2") == 2 and chosen.count("entry:") == 2
    for ids, expected in [(development, dev_data), (production, prod_data)]:
        assert "entry:" + ids["entry_id"] in chosen
        original = await pilot.get(f"/v1/file-entries/{ids['entry_id']}/download")
        assert original.status_code == 200 and original.content == expected
    submitted = await _chat(pilot, sid, "那已经递交的是哪版？")
    assert "递交凭证" in submitted and "entry:" not in submitted and "V2" not in submitted
    cell = await _chat(pilot, sid, "生产单位在哪一格？")
    assert "第1张表第1行第2列" in cell and "第1张表第2行第2列" in cell
    assert "委托单位" in cell and "受托单位" in cell and "private-value" not in cell
    assert cell.count("entry:") == 1 and production["entry_id"] in cell
    document = await _chat(pilot, sid, "申报单位在哪里填？")
    assert "无法核实具体单元格" in document and "第1" not in document
    assert document.count("entry:") == 1 and development["entry_id"] in document
    missing = await _chat(pilot, sid, "注册地址从哪里核对？")
    assert "未找到" in missing and "entry:" not in missing and "V1" not in missing
    model.assert_not_called()


@pytest.mark.parametrize("case", ["pending", "mismatch", "conflict", "missing_archive", "ambiguous", "tampered"])
async def test_no_fallback_for_unverified_latest_or_conflict(pilot, case):
    await _upload(pilot, "研制", "V2")
    good, _ = await _upload(pilot, "生产", "V10")
    bad, _ = await _upload(pilot, "研制", "final" if case == "ambiguous" else "V3",
                           title="质量综述\n详情参见研制情况信息表" if case == "mismatch" else None,
                           ingest=case != "pending", suffix="-20260801")
    if case == "conflict":
        await _upload(pilot, "研制", "V3", suffix="-20260801-b")
    if case == "tampered":
        async with session_scope() as db:
            file = await db.get(File, bad["file_id"])
            # Same size, different bytes. An intact archive alone is insufficient.
            get_storage()._path(file.storage_key).write_bytes(b"x" * file.size_bytes)
    if case == "missing_archive":
        async with session_scope() as db:
            await db.execute(update(File).where(File.id == bad["file_id"]).values(description={}))
            await db.commit()
    answer = await _chat(pilot, await _session(pilot), QUESTION)
    assert answer.count("entry:") == 1 and good["entry_id"] in answer
    assert "内部撰写版 V10" in answer and "V2" not in answer
    assert ("冲突" if case == "conflict" else "无法") in answer


async def test_no_scope_leak_or_silent_repin(pilot):
    await _upload(pilot, "生产", "V2")
    sid = await _session(pilot)
    question = QUESTION.replace("研制和", "")
    await _chat(pilot, sid, question)
    assert await answer_project_forms("打印机在哪里？", sid, 1) is None
    assert await answer_project_forms("其他项目生产单位在哪一格？", sid, 1) is None
    assert await answer_project_forms("生产单位在哪一格？", await _session(pilot), 1) is None
    assert await answer_project_forms("生产单位在哪一格？", sid, 2) is None
    assert await answer_project_forms("别的项目现在进展如何？", sid, 1) is None
    await _upload(pilot, "生产", "V3")
    changed = await _chat(pilot, sid, "生产单位在哪一格？")
    assert "重新选版" in changed and "entry:" not in changed
    updated = await _chat(pilot, sid, question)
    assert "V3" in updated and updated.count("entry:") == 1


async def test_replay_does_not_redirect_old_citation_to_replacement(pilot):
    old, _ = await _upload(pilot, "研制", "V2")
    sid = await _session(pilot)
    await _chat(pilot, sid, QUESTION.replace("和生产", ""))
    new, _ = await _upload(pilot, "研制", "V3")
    async with session_scope() as db:
        await db.execute(update(FileEntry).where(FileEntry.id == old["entry_id"])
                         .values(file_id=new["file_id"]))
        await db.commit()
    turn = (await pilot.get(f"/v1/sessions/{sid}/messages")).json()["turns"][0]
    assert "原件版本已变化" in turn["agent_response"] and "entry:" not in turn["agent_response"]


async def test_ambiguous_or_incomplete_scope_does_not_search_broadly(pilot):
    await _upload(pilot, "研制", "V2")
    await _upload(pilot, "研制", "V4", path="/分部" + PROJECT)
    sid = await _session(pilot)
    for question in [QUESTION, QUESTION.replace("【申报阶段甲】", ""), QUESTION.replace("星澜", "未知")]:
        answer = await _chat(pilot, sid, question)
        assert "唯一确定" in answer and "entry:" not in answer


async def test_cancel_by_conversation_id_interrupts_real_sse_turn(pilot, monkeypatch):
    sid = await _session(pilot)
    ready = asyncio.get_running_loop().create_future()

    async def blocked_plan(**kwargs):
        ready.set_result(kwargs["conversation_id"])
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime, "get_chat_client", lambda *_: object())
    monkeypatch.setattr(runtime, "_run_plan_phase", blocked_plan)
    stream = asyncio.create_task(pilot.post(f"/v1/chat/{sid}", json={"query": "hello"}))
    try:
        cid = await asyncio.wait_for(ready, 5)
        assert cid != sid
        wrong = await pilot.post(f"/v1/conversations/{sid}/cancel")
        assert wrong.status_code == 404 and not stream.done()
        stopped = await pilot.post(f"/v1/conversations/{cid}/cancel")
        assert stopped.status_code == 202 and stopped.json()["cancelled"] is True
        response = await asyncio.wait_for(stream, 5)
        assert cid in response.text and CLIENT_STOPPED_MESSAGE in response.text
        replay = (await pilot.get(f"/v1/sessions/{sid}/messages")).json()["turns"][-1]
        assert replay["ended_at"] and replay["agent_response"] == CLIENT_STOPPED_MESSAGE
    finally:
        if not stream.done():
            stream.cancel()
            await asyncio.gather(stream, return_exceptions=True)


async def test_newest_distinct_date_and_normalized_folder_names(pilot):
    path = "/项目 A/资料/申报阶段 X"
    await _upload(pilot, "研制", "V2", path=path, suffix="-20260608")
    winner, _ = await _upload(pilot, "研制", "V2", path=path, suffix="-20260609")
    await _upload(pilot, "研制", "V4", path="/项目 AB/申报阶段 X")
    await _upload(pilot, "研制", "V8", path=path + "/历史稿")
    sid = await _session(pilot)
    question = "帮我看看项目Ａ申报阶段X，研制情况信息表用哪一版？"
    answer = await _chat(pilot, sid, question)
    assert answer.count("entry:") == 1 and winner["entry_id"] in answer
    other = await _chat(pilot, sid, question.replace("项目Ａ", "项目AB"))
    assert "V4" in other and winner["entry_id"] not in other
    unknown = await _chat(pilot, sid, question.replace("项目Ａ", "项目AC"))
    assert "唯一确定" in unknown and "entry:" not in unknown


@pytest.mark.parametrize("mode,feature,word", [
    ("quick", True, True), ("deep", True, True), ("auto", False, True), ("auto", True, False),
])
async def test_only_enabled_auto_chat_bypasses_planning(pilot, monkeypatch, mode, feature, word):
    monkeypatch.setattr(get_settings(), "pilot_document_search_enabled", feature)
    monkeypatch.setattr(get_settings(), "word_revision_recall_enabled", word)
    planner = AsyncMock(return_value="NO_PLAN: ordinary planner")
    monkeypatch.setattr(runtime, "get_chat_client", lambda *_: object())
    monkeypatch.setattr(runtime, "_run_plan_phase", planner)
    monkeypatch.setattr(runtime, "_requires_library_tools", lambda _: False)
    sid = await _session(pilot)
    response = await pilot.post(f"/v1/chat/{sid}", json={"query": QUESTION, "mode": mode})
    assert "ordinary planner" in response.text
    planner.assert_awaited_once()

async def test_combined_project_and_natural_followups(pilot):
    path = "/进行中/EX123B（中国BLA）/项目交付/内部撰写版本"
    ids = {}
    for kind in ("研制", "生产"):
        ids[kind], _ = await _upload(pilot, kind, "V3", path=path + "/V3",
                                     title=f"药品{kind}情况信息表", suffix="-20260506")
    for other in (path.replace("123B", "123"), path.replace("BLA", "IND"),
                  path.replace("内部撰写版本", "客户反馈"), path + "/已递交版"):
        await _upload(pilot, "研制", "V9", path=other)
    sid = await _session(pilot)
    question = "我要写 EX123B 中国 BLA，研制和生产情况信息表应该用哪版？"
    chosen = await _chat(pilot, sid, question)
    assert chosen.count("内部撰写版 V3") == 2 and "V9" not in chosen
    assert all(item["entry_id"] in chosen for item in ids.values())
    assert "递交凭证" in await _chat(pilot, sid, "那已经递交的是哪版？")
    production = await _chat(pilot, sid, "这次写生产表，在哪一格查是哪家单位负责生产？")
    assert ids["生产"]["entry_id"] in production and "第1张表第1行第2列" in production
    assert "private-value" not in production and ids["研制"]["entry_id"] not in production
    development = await _chat(pilot, sid, "这次写研制表，报材料的单位在正文哪里填？")
    assert ids["研制"]["entry_id"] in development and "无法核实具体单元格" in development
    missing = await _chat(pilot, sid, "这次写研制表，拟填写的注册地址从哪里核对？")
    assert "未找到" in missing and "entry:" not in missing

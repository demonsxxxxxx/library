"""Real reader, simulated transport and revocation. Server tests use the same layout adapter."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
import asyncio
import base64
import json

import httpx
import pytest

from library.document_revisions.paddle_ocr import _request
from library.share_index import ocr_queue, ocr_relay
from library.share_index.body import BodyQueue, Plan
from library.share_index.connector import ConnectorError
from library.share_index.service import ShareIndexer
from test_pdf_document_revision import mixed_pdf
from test_share_body import SCOPE, publish, run, Session, store as fixture

store = fixture
A = "active/Alpha/data/a.pdf"
B = "active/Beta/data/b.pdf"


async def setup(store, monkeypatch):
    monkeypatch.setenv("LIBRARY_PRIVATE_OCR_QUEUE", "1")
    store.bodies = BodyQueue(store, Plan(SCOPE))
    data = mixed_pdf()
    publish(store, {A: (data, 11), B: (data, 11)})
    await run(store, Session({A: data, B: data}))
    return data


async def test_mixed(store, monkeypatch):
    raw = await setup(store, monkeypatch)
    task = store.bodies.ocr
    assert store.bodies.status()["ocr"]["counts"] == {"pending": 1}
    calls = []

    async def layout(blob):
        calls.append(len(blob))
        return dict(
            text="Test upload text " + str(len(calls)), table=True, figure=False, caption=False
        )

    monkeypatch.setattr(ocr_queue, "recognize", layout)
    await task.process(task.next(), raw, isolated_memory=False)
    assert len(calls) == 2
    assert task.next() is None
    assert not store.bodies.batch()
    assert len(store.search("::Test upload text 2")) == 2
    assert store.search("::Test upload text 2")[0]["excerpt"].endswith("2 页")
    assert len(store.search("GRID-REF-5281")) == 2
    # Search reads the published page map. Repeated hits must not schedule OCR.
    assert len(calls) == 2
    assert task.next() is None
    with store._transaction() as db:
        assert ocr_queue.enroll(db) == 0
        db.execute("DELETE FROM body_job WHERE path=?", (A,))
    assert len(store.search("::Test upload text 2")) == 1
    store.pause_grant(revoke=True)
    assert not store.search("::Test upload text 2")
    with store._transaction() as db:
        db.execute("DELETE FROM body_job")
        assert not db.execute("SELECT 1 FROM body_ocr").fetchone()
        assert not db.execute("SELECT 1 FROM body_content").fetchone()


@pytest.mark.parametrize("problem", ["revoke", "changed", "timeout", "missing", "different"])
async def test_fences(store, monkeypatch, problem):
    raw = await setup(store, monkeypatch)
    task = store.bodies.ocr
    calls = []

    def finish():
        if problem == "missing":
            raise ConnectorError("source_read")
        calls.append("released")

    @asynccontextmanager
    async def connect(user, password):
        data = b"not matched" if problem == "different" else raw
        yield Session({A: data, B: data}, end=finish)

    async def recognize(blob):
        assert calls[0] == "released"
        calls.append("ocr")
        if problem == "revoke":
            store.pause_grant(revoke=True)
        if problem == "changed":
            with store._transaction() as db:
                db.execute("UPDATE items SET modified=55")
        if problem == "timeout" and len(calls) == 3:
            raise TimeoutError
        return dict(text="Never published")

    monkeypatch.setattr(ocr_queue, "recognize", recognize)
    monkeypatch.setattr(ocr_queue, "extract", fake_raster)
    service = ShareIndexer(
        store,
        SimpleNamespace(connect=connect),
        "fixture",
        isolated_memory=True,
        grant=SimpleNamespace(account="fixture", open=lambda _: "fixture"),
        check_memory=lambda: None,
    )
    service._body_batch(store.grant_status()[1])
    await asyncio.wait_for(service._job, 5)
    assert task.error
    if problem in ("missing", "different"):
        assert "ocr" not in calls
    assert not store.search("Never published")
    if problem == "timeout":
        assert store.bodies.status()["ocr"]["checked_pages"] == 1
        with store._transaction() as db:
            db.execute("UPDATE body_ocr SET due=0")
        await task.process(task.next(), raw, isolated_memory=False)
        assert len(calls) == 4 and len(store.search("Never published")) == 2


async def fake_raster(path, data, *, raster, **kw):
    return json.dumps(
        [3, [[n, "scan", "YQ=="] for n in range(raster[0], 3)] + [[3, "native", None]]]
    )


async def four_rasters(path, data, *, raster, **kw):
    # Two OCR pairs, separated by a page needing no request.
    records = [
        [n, "native", None] if n == 3 else [n, "scan", base64.b64encode(bytes([n])).decode()]
        for n in range(raster[0], 6)
    ]
    return json.dumps([5, records])


async def test_two_slots_preserve_pages_and_resume_after_gap(store, monkeypatch):
    raw = await setup(store, monkeypatch)
    task = store.bodies.ocr
    monkeypatch.setattr(ocr_queue, "extract", four_rasters)
    calls, done = [], []
    finished_second = asyncio.Event()
    in_flight = peak = 0

    async def layout(blob):
        nonlocal in_flight, peak
        n = blob[0]
        calls.append(n)
        in_flight += 1
        peak = max(peak, in_flight)
        try:
            if n == 1:
                await finished_second.wait()
            if n == 2:
                finished_second.set()
            if n == 5 and calls.count(5) == 1:
                raise TimeoutError
            done.append(n)
            return dict(text=f"Indexed result {n}")
        finally:
            in_flight -= 1

    monkeypatch.setattr(ocr_queue, "recognize", layout)
    await asyncio.wait_for(task.process(task.next(), raw, isolated_memory=False), 5)
    assert peak == 2 and in_flight == 0 and done == [2, 1, 4]
    assert task.error == "ocr_error"
    assert not store.search("::Indexed result")
    with store._transaction() as db:
        row = db.execute("SELECT seen,sent,evidence FROM body_ocr").fetchone()
        assert (row["seen"], row["sent"]) == (4, 3)
        assert [entry["page"] for entry in json.loads(row["evidence"])] == [1, 2, 3, 4]
        db.execute("UPDATE body_ocr SET due=0")
    await task.process(task.next(), raw, isolated_memory=False)
    assert task.error is None and calls == [1, 2, 4, 5, 5]
    for n in (1, 2, 4, 5):
        assert store.search(f"::Indexed result {n}")[0]["excerpt"].endswith(f"{n} 页")
    assert store.bodies.status()["ocr"]["layout_pages"] == 4


@pytest.mark.parametrize("stop", ["timeout", "cancel", "revoke"])
async def test_stop_does_not_skip_earlier_page_or_leak_work(store, monkeypatch, stop):
    raw = await setup(store, monkeypatch)
    task = store.bodies.ocr
    started = asyncio.Event()
    calls, closed = [], []

    async def layout(blob):
        n = blob[0]
        calls.append(n)
        try:
            if n == 1:
                await started.wait()
                if stop == "timeout":
                    raise TimeoutError
                if stop == "revoke":
                    return dict(text="Stale grant")
            else:
                if stop == "revoke":
                    store.pause_grant(revoke=True)
                started.set()
            await asyncio.Event().wait()
        finally:
            closed.append(n)

    monkeypatch.setattr(ocr_queue, "extract", four_rasters)
    monkeypatch.setattr(ocr_queue, "recognize", layout)
    job = asyncio.create_task(task.process(task.next(), raw, isolated_memory=False))
    async with asyncio.timeout(5):
        await started.wait()
        if stop == "cancel":
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        elif stop == "revoke":
            with pytest.raises(ConnectorError):
                await job
        else:
            await job
            assert task.error == "ocr_error"
    assert calls == [1, 2] and sorted(closed) == [1, 2]
    assert not task.active and store.bodies.status()["ocr"]["checked_pages"] == 0
    assert not store.search("::Stale grant")


async def test_adapter():
    def layout(req):
        body = json.loads(req.content)
        assert (
            body["fileType"] == 1 and body["useLayoutDetection"] and not body["useOcrForImageBlock"]
        )
        assert not body["useChartRecognition"] and not body["useSealRecognition"]
        block = dict(
            block_label="table",
            block_content="<table><tr><td>1</td></tr></table>",
            block_bbox=[1, 2, 45, 32],
        )
        res = dict(
            markdown=dict(text="label 123"),
            prunedResult=dict(width=100, height=100, parsing_res_list=[block]),
        )
        return httpx.Response(
            200,
            json=dict(
                errorCode=0,
                result=dict(dataInfo=dict(width=100, height=100), layoutParsingResults=[res]),
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(layout)) as client:
        rep = await _request(
            client, b"bytes", (1,), endpoint="http://test/layout-parsing", private_raster=True
        )
        assert ocr_relay._project(rep[1])["table"]


def test_merge():
    assert ocr_queue.addition("ABC 123\n-5", "ABC123\n+5") == "+5"
    with pytest.raises(ocr_queue.ExtractError):
        ocr_queue.addition("", "[Page 5]\nnot a marker")

"""Exercise the real incremental publisher with 500,000 synthetic metadata rows.

Run with python -m tools.catalogue_scale NEW_PRIVATE_DIRECTORY. No mounts,
original bytes, external services or production credentials are used.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from library.share_index import partitions
from library.share_index.body import BodyQueue, Plan
from library.share_index.catalogue import CatalogueStore
from library.share_index.connector import BodyScope

PROJECTS = 250
FOLDERS = 400
FILES = 5
TOTAL = PROJECTS * FOLDERS * FILES
PLAN = Plan(BodyScope("active", ("delivery",)), incremental=True)
TARGET = "active/P000/delivery/000"


def open_store(path):
    store = CatalogueStore(path, "synthetic")
    store.bodies = BodyQueue(store, PLAN)
    return store


class Tree:
    changed = False
    reads = 0
    files = 0
    finished = False

    async def listing(self, path):
        self.reads += 1
        if path == "":
            return [("active", True, 0, 1)]
        if path == "active":
            return [(f"active/P{i:03}", True, 0, 1) for i in range(PROJECTS)]
        if path.count("/") == 1:
            return [(f"{path}/delivery", True, 0, 1)]
        if path.count("/") == 2:
            return [(f"{path}/{i:03}", True, 0, 1) for i in range(FOLDERS)]
        rows = [(f"{path}/item-{i}.pdf", False, 1024, 1) for i in range(FILES)]
        if self.changed and path == TARGET:
            rows[:2] = [
                (f"{path}/replacement.pdf", False, 123, 2),
                (f"{path}/item-1.pdf", False, 1024, 2),
            ]
        self.files += len(rows)
        return rows

    async def finish(self):
        self.finished = True


async def step(store, tree):
    assert store.begin("tick") and store.phase("tick", "scanning")
    tree.finished = False
    await partitions.refresh_slice(store, tree, "tick", time.monotonic() + 70)
    assert tree.finished


async def measure(path):
    path.mkdir(mode=0o700, parents=False, exist_ok=False)
    store = open_store(path)
    with store._transaction() as db:
        db.execute(
            "INSERT INTO saved_grant VALUES(1,?,'active',?)", (b"synthetic", time.time() + 600)
        )
    tree = Tree()
    start = time.perf_counter()
    durations = []
    while tree.files < TOTAL:
        begin = time.perf_counter()
        await step(store, tree)
        durations.append(time.perf_counter() - begin)
        if len(durations) == 12:
            before = store.status()["refresh"]
            store = open_store(path)
            assert before == store.status()["refresh"]
        if len(durations) > 256:
            raise RuntimeError("no progress")
    elapsed = time.perf_counter() - start
    state = store.status()
    assert state["catalogue"]["files"] == tree.files == TOTAL
    assert state["catalogue"]["folders"] == tree.reads == 2 + 2 * PROJECTS + PROJECTS * FOLDERS
    assert state["refresh"]["unchecked"] == 0 and state["parsing"]["counts"] == {"pending": TOTAL}
    # Make one leaf due; keep parent timestamp and siblings unchanged.
    with store._transaction() as db:
        db.execute("UPDATE directory_clock SET due=0 WHERE path=?", (TARGET,))
        db.execute(
            "UPDATE body_job SET status='no_text',attempts=1 WHERE path IN (?,?,?)",
            tuple(f"{TARGET}/item-{i}.pdf" for i in range(3)),
        )
    old_reads = tree.reads
    tree.changed = True
    begin = time.perf_counter()
    await step(store, tree)
    delta_time = time.perf_counter() - begin
    state = store.status()
    counts = state["catalogue"]
    assert counts["added"] == counts["modified"] == counts["missing"] == 1
    assert tree.reads - old_reads == 1 and counts["files"] == TOTAL
    assert state["parsing"]["counts"] == {"pending": TOTAL - 1, "no_text": 1}
    assert state["parsing"]["pending_edits"] == 2
    _, batch = store.bodies.batch()
    assert {batch[i][0] for i in (0, 2)} == {f"{TARGET}/replacement.pdf", f"{TARGET}/item-1.pdf"}
    assert batch[1][0] not in {batch[0][0], batch[2][0]}
    with store._transaction() as db:
        assert (
            db.execute("SELECT count(*) FROM directory_edges").fetchone()[0]
            == TOTAL + old_reads - 1
        )
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    return dict(
        simulated=True,
        files=TOTAL,
        directories=old_reads,
        slices=len(durations),
        reopened_after=12,
        seconds=round(elapsed, 3),
        max_slice_seconds=round(max(durations), 3),
        bytes=store.path.stat().st_size,
        delta_directories=tree.reads - old_reads,
        delta_seconds=round(delta_time, 3),
        priority_edits=state["parsing"]["pending_edits"],
        changes={k: counts[k] for k in ("added", "modified", "missing")},
        unchanged=counts["files"] - 2,
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("path", type=Path)
    print(json.dumps(asyncio.run(measure(cli.parse_args().path))))

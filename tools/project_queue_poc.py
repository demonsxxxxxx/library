"""Bounded owner-local source_sync experiment. No uploads, models, or network services."""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from library.source_catalog import sync as pipeline
from library.source_catalog.manifest import Inventory, Item, SourceUnavailable
from library.source_catalog.sync import SourceSync, _eligible


def sample(inv, branches, focus):
    """Freeze a general sample, cross-project pairs, changes and a nominated folder."""
    generation, folders = inv.folders()
    if focus not in folders or len(focus.split("/")) < 3 or focus.split("/")[1] not in branches:
        raise ValueError("Missing focus folder in selected branches")
    with inv.connection() as db:
        db.execute("BEGIN")
        changes = dict(db.execute("SELECT path,status FROM changes"))
        rows = db.execute(
            "SELECT path,size,modified FROM items WHERE generation=? AND directory=0 ORDER BY path",
            (generation,),
        )
        counts = Counter()
        candidates = []
        focus_items = []
        for path, size, stamp in rows:
            counts["registered"] += 1
            parts = path.split("/")
            if len(parts) < 3 or parts[1] not in branches:
                continue
            item = Item(path, False, size, int(stamp))
            status = _eligible(item)
            counts["in_branches"] += 1
            counts[status] += 1
            if status != "pending":
                continue
            if any(
                w in path
                for w in ("历史", "备份", "作废", "旧稿", "旧版", "废弃", "样表", "待更新", "模板")
            ):
                counts["held"] += 1
                continue
            counts["eligible"] += 1
            if path.startswith(focus + "/"):
                focus_items.append(item)
            else:
                candidates.append(item)
    inv.require_current(generation)
    if not 1 <= len(focus_items) <= 12:
        raise ValueError("Choose a small, nonempty version fixture")
    counts["project_folders"] = sum("/" not in f for f in folders)
    rng = random.Random(37)
    rng.shuffle(candidates)
    chosen = {x.path: "focus" for x in focus_items}
    ordinary = Counter()
    changed = Counter()
    by_name = defaultdict(dict)
    for item in candidates:
        p = PurePosixPath(item.path)
        status = changes.get(item.path)
        key = (p.parts[1], p.suffix.casefold())
        if status in ("added", "modified"):
            counts["eligible_" + status] += 1
            if changed[status] < 12:
                chosen[item.path] = status
                changed[status] += 1
        elif ordinary[key] < 12:
            chosen[item.path] = "ordinary"
            ordinary[key] += 1
        elif item.size <= 2 * 1024**2:
            by_name[p.name.casefold(), item.size].setdefault(p.parts[0], item)
    pair_counts = Counter()
    pairs = []
    for group in by_name.values():
        if len(group) < 2:
            continue
        left, right = list(group.values())[:2]
        suffix = PurePosixPath(left.path).suffix.casefold()
        if pair_counts[suffix] >= 8:
            continue
        pair_counts[suffix] += 1
        chosen[left.path] = chosen[right.path] = "pairs"
        pairs.append((left.path, right.path))
    return generation, counts, chosen, pairs


class SampleInventory(Inventory):
    """Use a fixed subset of a complete scan. No source files are copied."""

    prefix = "selected/"

    def __init__(self, catalogue, source, state, paths):
        super().__init__(source, state)
        if catalogue.binding != self.binding or catalogue.file == self.file:
            raise SourceUnavailable("Requires a separate same-source catalogue")
        self.catalogue = catalogue
        self.paths = frozenset(paths)

    def origin(self, item):
        path = item.path.removeprefix(self.prefix)
        if not item.path.startswith(self.prefix) or path not in self.paths:
            raise SourceUnavailable("Outside frozen pilot selection")
        return Item(path, False, item.size, item.modified)

    def read(self, item, limit):
        return super().read(self.origin(item), limit)

    def check_item(self, item):
        super().check_item(self.origin(item))

    def refresh(self, *, publish):
        with self.catalogue.connection() as src:
            src.execute("BEGIN")
            row = src.execute("SELECT published FROM binding WHERE pending IS NULL").fetchone()
            if not row or not row[0]:
                raise SourceUnavailable("Missing complete inventory")
            gen = row[0]
            items = []
            for path in sorted(self.paths):
                row = src.execute(
                    "SELECT size,modified FROM items WHERE generation=? AND path=? AND directory=0",
                    (gen, path),
                ).fetchone()
                if row:
                    items.append((self.prefix + path, *row))
        with self.connection() as db:
            generation = self._start(db, False)
            with db:
                db.execute("BEGIN IMMEDIATE")
                self._guard(db, generation)
                db.execute("INSERT INTO items VALUES(?,?,1,0,?)", (generation, "selected", "0"))
                db.executemany(
                    "INSERT INTO items VALUES(?,?,0,?,?)", ((generation, *row) for row in items)
                )
                db.execute("DELETE FROM queue WHERE path=''")
            self.catalogue.require_current(gen)
            return self._publish(db, generation, publish)


def summary(sync, chosen, pairs):
    with sync.inv.connection() as db:
        db.execute("BEGIN")
        sync._current(db)
        records = {
            row[0].removeprefix("selected/"): row[1:]
            for row in db.execute("""
            SELECT c.path,c.status,r.digest,r.id,length(r.body) FROM current_source c
            LEFT JOIN source_revision r ON c.revision=r.id AND c.path=r.path""")
        }
    if not records.keys() <= chosen.keys():
        raise RuntimeError("Unexpected indexed path")
    states = defaultdict(Counter)
    by_format = defaultdict(Counter)
    checked = Counter()
    hashes = defaultdict(set)
    for path, (state, digest, revision, length) in records.items():
        states[chosen[path]][state] += 1
        by_format[PurePosixPath(path).suffix.lower()][state] += 1
        if digest:
            hashes[chosen[path]].add(digest)
        if state == "ready" and not (digest and revision and length):
            raise RuntimeError("Invalid ready revision")
    for left, right in pairs:
        if (
            left not in records
            or right not in records
            or not records[left][1]
            or not records[right][1]
        ):
            checked["missing"] += 1
        elif records[left][1] != records[right][1]:
            checked["different"] += 1
        elif records[left][2] == records[right][2]:
            raise RuntimeError("Cross-project revision identity reused")
        else:
            checked["identical"] += 1
            if records[left][0] == records[right][0] == "ready":
                checked["both_ready"] += 1
    return dict(
        paths=len(records),
        projects=len({p.split("/")[0] for p in records}),
        states=dict(states),
        by_format=dict(by_format),
        pairs=checked,
        distinct_by_group={k: len(v) for k, v in hashes.items()},
        unique_digests=len(set().union(*hashes.values())),
        revisions=sum(bool(r[2]) for r in records.values()),
    )


async def queue_round(sync, chosen, pairs):
    from library.db.models import Task
    from library.db.session import session_scope
    from library.tasks.runner import TaskRunner
    from library.tasks.enqueue import enqueue
    from library.tasks.kinds import KIND_SOURCE_DERIVE, KIND_SOURCE_REFRESH
    from library.tasks.handlers import source_sync as handlers

    worker = TaskRunner()
    async with session_scope() as db:
        await enqueue(db, kind=KIND_SOURCE_REFRESH, dedup_key=KIND_SOURCE_REFRESH, max_attempts=1)
        await db.commit()
    calls = Counter()
    seconds = Counter()
    tasks = []
    parse = pipeline.extract
    read = sync.inv.read

    async def timed_parse(path, data, **kwargs):
        start = time.perf_counter()
        calls["parsed"] += 1
        calls["parse_" + chosen[path.removeprefix("selected/")]] += 1
        try:
            return await parse(path, data, **kwargs)
        finally:
            seconds["extract"] += time.perf_counter() - start

    def timed_read(item, limit):
        start = time.perf_counter()
        try:
            data = read(item, limit)
            calls["read"] += 1
            calls["bytes"] += len(data)
            return data
        finally:
            seconds["source"] += time.perf_counter() - start

    start = time.perf_counter()
    # The only substitution is the input manifest, not claim/dispatch, parser, storage or hashes.
    with (
        patch.object(handlers.SourceSync, "configured", return_value=sync),
        patch.object(pipeline, "extract", timed_parse),
        patch.object(sync.inv, "read", timed_read),
    ):
        while ids := await worker._claim_batch(1):
            if len(tasks) > 1:
                raise RuntimeError("Unexpected task count")
            await worker._process(ids[0])
            async with session_scope() as db:
                task = await db.get(Task, ids[0])
                if task.status != "done" or task.payload:
                    raise RuntimeError("Failed isolated task: " + task.kind)
                tasks.append(task.kind)
    seconds["worker"] = time.perf_counter() - start
    if tasks not in ([KIND_SOURCE_REFRESH], [KIND_SOURCE_REFRESH, KIND_SOURCE_DERIVE]):
        raise RuntimeError("Unexpected task kinds")
    status = sync.status()
    if not status["current"] or status["counts"].get("pending"):
        raise RuntimeError("Unfinished queue")
    return dict(
        tasks=tasks,
        calls=dict(calls),
        seconds={k: round(v, 3) for k, v in seconds.items()},
        status=status,
        results=summary(sync, chosen, pairs),
    )


async def exercise(root, catalogue, work, branches, focus):
    """Use a new, dedicated queue. Re-enumerate the real source between passes."""
    if not root.is_absolute() or not work.is_absolute() or not catalogue.is_absolute():
        raise ValueError("Absolute paths required")
    source = root.resolve(strict=True)
    target = work.resolve()
    if (
        target.is_relative_to(source)
        or source.is_relative_to(target)
        or target.exists()
        or (os.name == "nt" and target.drive.startswith("\\\\"))
    ):
        raise ValueError("Choose a new local run directory outside the source")
    if not (catalogue / "source-catalogue.sqlite3").is_file():
        raise ValueError("A published local inventory is required")
    inv = Inventory(root, catalogue)
    with inv.connection() as db:
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_state'"
        ).fetchone():
            raise ValueError("Use a standalone manual scan, not a worker catalogue")
    generation, counts, chosen, pairs = sample(inv, branches, focus)
    if not chosen or not pairs or len(set(branches)) != 2 or len(chosen) > 116:
        raise ValueError("Require two branches and at least one cross-project pair")
    target.mkdir(mode=0o700)
    os.environ.update(
        LIBRARY_HOME=str(target),
        DB_BACKEND="sqlite",
        SOURCE_SYNC_ENABLED="true",
        SOURCE_SYNC_ROOT=str(root),
        SOURCE_SYNC_SCOPE="selected",
        WORKER_SCHEDULER_ENABLED="false",
        LLM_DEFAULT_API_KEY="",
    )
    from library.config import get_settings
    from library.db.engine import dispose_engine, get_engine
    from library.db.models import Base

    get_settings.cache_clear()
    settings = get_settings()
    if (
        settings.db_backend != "sqlite"
        or Path(settings.library_home) != target
        or settings.worker_scheduler_enabled
    ):
        raise RuntimeError("Not a private queue")
    await dispose_engine()
    try:
        async with get_engine().begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        subset = SampleInventory(inv, root, target / "sample", chosen)
        sync = SourceSync(subset, "selected")
        inv.require_current(generation)
        print(json.dumps(dict(coverage=counts, selected=Counter(chosen.values()))), flush=True)
        first = await queue_round(sync, chosen, pairs)
        print(json.dumps(dict(first=first)), flush=True)
        t = time.perf_counter()
        second_scan = await asyncio.to_thread(inv.refresh)
        second_scan.pop("generation")
        second_scan["seconds"] = round(time.perf_counter() - t, 3)
        print(json.dumps(dict(second_scan=second_scan)), flush=True)
        second = await queue_round(sync, chosen, pairs)
        print(json.dumps(dict(second=second)), flush=True)
    finally:
        await dispose_engine()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--catalogue", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--branches", nargs=2, required=True)
    parser.add_argument("--focus", required=True)
    args = parser.parse_args()
    asyncio.run(exercise(args.source, args.catalogue, args.work, args.branches, args.focus))

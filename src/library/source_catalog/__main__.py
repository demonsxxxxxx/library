"""Manual inventory and owner-local questions using the current OS identity."""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from time import monotonic

from .manifest import Inventory, SourceUnavailable


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    scan = commands.add_parser("scan")
    scan.add_argument("--resume", action="store_true")
    scan.add_argument("--batches", type=int)
    ask = commands.add_parser("ask")
    ask.add_argument("--versions", action="store_true", help="Show live metadata grouped by draft role")
    ask.add_argument("questions", nargs="+")
    register = commands.add_parser("register", help="List project metadata and draft decisions")
    current = commands.add_parser("current", help="Search only current internal drafts")
    for operation in (register, current):
        operation.add_argument("--project", required=True, help="Exact project directory")
        operation.add_argument("--branch", required=True, action="append", help="Exact business folder")
        operation.add_argument("--phase", help="Exact delivery phase folder, if known")
    current.add_argument("--title", required=True, help="Title fragment, without a version")
    current.add_argument("--stage", help="Exact stage within a multi-market project")
    current.add_argument("term", help="Literal body text")
    pdf = commands.add_parser("pdf", help="Inspect a registered PDF without OCR or uploading it")
    pdf.add_argument("path", help="Exact relative path from the register")
    commands.add_parser("status", help="Show last source scan and extraction counts")
    commands.add_parser("retry-word-images", help="Check failed v2 DOCX for missing header/footer images")
    find = commands.add_parser("find", help="Find verified source paths by literal body text")
    find.add_argument("--project", help="Exact project directory directly under the worker scope")
    find.add_argument("term")
    args = parser.parse_args()
    try:
        if args.command in {"status", "find", "retry-word-images"}:
            from library.config import get_settings
            from .sync import SourceSync
            settings = get_settings()
            if (not settings.source_sync_enabled or args.source != Path(settings.source_sync_root)
                    or args.state != Path(settings.library_home) / "source-catalogue"
                    or not (args.state / "source-catalogue.sqlite3").is_file()):
                raise SourceUnavailable("No matching worker catalogue")
            sync = SourceSync.configured(settings)
            if args.command == "status":
                print(json.dumps(sync.status()))
            elif args.command == "retry-word-images":
                print(json.dumps(asyncio.run(sync.retry_word_images())))
            else:
                for path in sync.find(args.term, project=args.project):
                    print(args.source / path)
            return 0
        inventory = Inventory(args.source, args.state)
        if args.command == "scan":
            result = inventory.refresh(resume=args.resume, batches=args.batches)
            print(json.dumps(result))
        elif args.command == "register":
            from dataclasses import asdict
            from .register import live_register
            _, records = live_register(inventory, args.project, args.branch, phase=args.phase)
            for row in records.values():
                print(json.dumps(asdict(row), ensure_ascii=False))
        elif args.command == "current":
            from .register import search_current
            result = asyncio.run(search_current(inventory, args.project, args.branch, args.title, args.term,
                                                stage=args.stage, phase=args.phase))
            print(json.dumps(result, ensure_ascii=False))
        elif args.command == "pdf":
            from .register import inspect_pdf
            result = asyncio.run(inspect_pdf(inventory, args.path))
            print(json.dumps(result, ensure_ascii=False))
        else:
            from .forms import SourceSession
            session = SourceSession(inventory)
            for question in args.questions:
                start = monotonic()
                answer = session.ask(question)
                print(f"\n{question}  [{monotonic() - start:.2f}s]\n{answer.message}")
                for item in answer.originals:
                    print(args.source / item)
                if args.versions and answer.register:
                    print("版本登记（当前目录元数据）：", *answer.register, sep="\n")
    except (OSError, ValueError, sqlite3.Error, SourceUnavailable) as err:
        print(f"{type(err).__name__}: 请核对来源、权限和扫描状态。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

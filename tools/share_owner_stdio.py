"""One isolated owner investigation per process, launched by the trusted host.

The host must verify quotes by replaying share_read on this connection before
closing stdin. Each new investigation starts with a fresh process.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import PurePosixPath

from library.mcp_server import run_stdio_server
from library.share_index.connector import valid_path
from tools.share_agent import owner_session


async def _serve(*, native_docx: bool) -> int:
    def allow_docx(path: str, digest: str) -> bool:
        # The session binds this pair to the current grant, plan, published
        # reader and file revision, and rejects digests with OCR records.
        return (
            native_docx
            and valid_path(path)
            and PurePosixPath(path).suffix.lower() == ".docx"
            and isinstance(digest, str)
            and re.fullmatch("[0-9a-f]{64}", digest) is not None
        )

    async with owner_session(allow_docx=allow_docx) as session:
        return await run_stdio_server(stdin=sys.stdin, stdout=sys.stdout, session_tools=session)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--native-docx",
        action="store_true",
        help="Confirm access to native Word text under the current owner body plan. "
        "By default only locations are available.",
    )
    options = parser.parse_args(argv)
    try:
        return asyncio.run(_serve(native_docx=options.native_docx))
    except Exception:
        # Configuration and transport exceptions may include private values.
        print("Private share session unavailable.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

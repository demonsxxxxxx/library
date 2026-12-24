"""Start only the owner router on the gateway's private Unix socket."""
import os
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from library.share_index.memory import protect_process, require_protected_process


def main() -> None:
    os.umask(0o077)
    protect_process()
    require_protected_process()
    memory = Path('/sys/fs/cgroup/memory')
    limit = int((memory / 'memory.limit_in_bytes').read_text())
    if limit != 3072 * 1024**2 or int((memory / 'memory.memsw.limit_in_bytes').read_text()) != limit:
        raise SystemExit('Share Index requires its 3 GiB cgroup with no swap')

    token = Path('/secrets/api-token').read_text().strip()
    if not token:
        raise SystemExit('Missing owner API token')
    os.environ['LIBRARY_API_TOKEN'] = token
    from library.api.routes_share_index import router

    # The router owns the store lease, scheduler and shutdown hook.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(router, prefix='/v1')
    uvicorn.run(app, uds='/web/index.sock', workers=1, proxy_headers=False, access_log=False)


if __name__ == '__main__':
    main()

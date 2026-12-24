# Build from a clean archive of the same commit as REVISION. See README.md.
ARG LIBRARY_RUNTIME
ARG BROKER_RUNTIME
ARG WEB_RUNTIME

FROM $LIBRARY_RUNTIME AS app
ARG REVISION
LABEL org.opencontainers.image.revision="$REVISION"
WORKDIR /opt/release
ENV PYTHONPATH=/opt/release/src PYTHONDONTWRITEBYTECODE=1 BUILD_SHA="$REVISION"
COPY src/library ./src/library
COPY tools ./tools
COPY alembic ./alembic
COPY alembic.ini ./
COPY scripts/deploy/private/serve_share_index.py ./
USER 1001:1001
RUN python -B -c 'import library; assert library.__file__ == "/opt/release/src/library/__init__.py"'
RUN test -x /opt/docreader-venv/bin/python

FROM $BROKER_RUNTIME AS broker
ARG REVISION
LABEL org.opencontainers.image.revision="$REVISION"
WORKDIR /opt/release
ENV PYTHONPATH=/opt/release/src PYTHONDONTWRITEBYTECODE=1
COPY src/library/__init__.py ./src/library/
COPY src/library/share_index/__init__.py src/library/share_index/connector.py src/library/share_index/memory.py ./src/library/share_index/
COPY scripts/share_index_broker.py ./scripts/
COPY scripts/deploy/private/accept_broker.py ./
USER 0:0
RUN python -B scripts/share_index_broker.py --help >/dev/null && test -x /usr/bin/umount
ENTRYPOINT ["python", "-B", "/opt/release/accept_broker.py"]

FROM $WEB_RUNTIME AS gateway
ARG REVISION
LABEL org.opencontainers.image.revision="$REVISION"
COPY frontend/dist/ /srv/library/
COPY scripts/deploy/private/nginx.conf /etc/library/nginx.conf
USER 1001:1001
ENTRYPOINT ["/usr/sbin/nginx", "-c", "/etc/library/nginx.conf", "-g", "daemon off;"]

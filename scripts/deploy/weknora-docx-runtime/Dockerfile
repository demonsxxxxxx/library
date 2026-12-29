# Build against a local Library image that already contains /opt/docreader-venv.
ARG LIBRARY_BASE_IMAGE=local/library:8091-weknora-figure-r2
FROM ${LIBRARY_BASE_IMAGE}
USER 0
COPY requirements.txt wheels/*.whl /opt/docreader-wheelhouse/
RUN set -eu; cd /opt/docreader-wheelhouse; \
    grep -E '^(pypdf|python-docx)==' requirements.txt > shared.txt; \
    python -I -B -m pip --isolated --disable-pip-version-check install --no-cache-dir --no-index --no-deps --require-hashes --find-links . -r shared.txt; \
    /opt/docreader-venv/bin/python -I -B -m pip --isolated --disable-pip-version-check install --no-cache-dir --no-index --no-deps --require-hashes --find-links . -r requirements.txt
USER 1001:1001
RUN set -eu; for py in python /opt/docreader-venv/bin/python; do \
    "$py" -I -B -c 'import pypdf, docx; from docx.table import _Row; assert (pypdf.__version__, docx.__version__) == ("6.14.2", "1.2.0") and hasattr(_Row, "grid_cols_before")'; \
    done
RUN /opt/docreader-venv/bin/python -I -B -c 'import mammoth, cobble; from importlib.metadata import version; assert version("mammoth") == "1.11.0" and version("cobble") == "0.1.4"'

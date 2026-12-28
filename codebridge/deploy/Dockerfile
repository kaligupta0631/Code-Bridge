# The two CodeBridge images (docs/deploy.md). Build context: the codebridge/ folder. Works on amd64 and arm64.
#   web     the pages; no Docker access, no internet
#   worker  runs jobs: the pipeline, our fine-tuned model, the scanners and the Docker client
FROM python:3.12-slim-bookworm AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp CODEBRIDGE_SERVER=1
RUN useradd --uid 10001 --no-create-home --home-dir /tmp codebridge
WORKDIR /app
COPY deploy/requirements-server.txt .
RUN pip install --no-cache-dir -r requirements-server.txt
COPY codebridge ./codebridge

FROM base AS web
COPY app.py server_app.py ./
# Errors and traces stay in the server's log. The address is set in compose.yaml.
ENV STREAMLIT_SERVER_HEADLESS=true STREAMLIT_SERVER_PORT=8501 STREAMLIT_SERVER_FILE_WATCHER_TYPE=none \
    STREAMLIT_CLIENT_SHOW_ERROR_DETAILS=none STREAMLIT_CLIENT_TOOLBAR_MODE=viewer \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false
USER 10001
EXPOSE 8501
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s CMD \
    ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/healthz', timeout=4)"]
CMD ["streamlit", "run", "server_app.py"]

FROM docker:29-cli AS docker-cli

FROM base AS worker
ARG TARGETARCH
# Our own model runs on the CPU. WITH_MODEL=0 builds a smaller image that uses the rules only.
ARG WITH_MODEL=1
RUN if [ "$WITH_MODEL" = 1 ]; then \
        pip install --no-cache-dir torch==2.9.1 --index-url https://download.pytorch.org/whl/cpu \
        && pip install --no-cache-dir transformers==4.57.6; fi
# The scanners. Without them the pipeline uses its built-in checks (WITH_SCANNERS=0).
ARG WITH_SCANNERS=1
ADD https://github.com/google/osv-scanner/releases/download/v2.7.1/osv-scanner_linux_${TARGETARCH} /opt/osv-scanner
RUN case "$TARGETARCH" in \
        amd64) SUM=fb7dab19a8bd9bbe5c3189f09d4b7ee1820c9553a23bac202648a56efd2f6ee8 ;; \
        arm64) SUM=983d22fbad9724514e3fcc6acc83b5fa64c5ffa6b0d9f510028f22c1b223ff81 ;; \
        *) echo "unsupported CPU: $TARGETARCH" >&2; exit 1 ;; esac \
 && echo "$SUM  /opt/osv-scanner" | sha256sum -c - && chmod 755 /opt/osv-scanner
RUN if [ "$WITH_SCANNERS" = 1 ]; then \
        python -m venv /opt/semgrep && /opt/semgrep/bin/pip install --no-cache-dir semgrep==1.189.0; \
    else rm /opt/osv-scanner; fi
ENV OSV_SCANNER=/opt/osv-scanner SEMGREP=/opt/semgrep/bin/semgrep
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
USER 10001
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s CMD ["python", "-m", "codebridge.server.worker", "--health"]
CMD ["python", "-m", "codebridge.server.worker"]

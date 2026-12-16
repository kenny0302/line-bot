FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    FASTEMBED_CACHE_PATH=/opt/models \
    MEM0_TELEMETRY=false \
    DATA_DIR=/app/data \
    CONTENT_DIR=/app/content \
    PORT=8080 \
    PATH=/app/.venv/bin:$PATH

WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev
COPY content ./content

# embedding 模型（dense + mem0 混合搜尋用的 bm25）打包進 image，VM 啟動不必再下載；
# 要和 memory/zh_index.py 的 EMBED_MODEL 相同
ARG EMBED_MODEL=BAAI/bge-small-zh-v1.5
RUN .venv/bin/python -c "from fastembed import TextEmbedding, SparseTextEmbedding; TextEmbedding('${EMBED_MODEL}'); SparseTextEmbedding('Qdrant/bm25')" \
    && chmod -R a+rX /opt/models

RUN useradd --create-home --uid 10001 app && mkdir -p /app/data && chown app /app/data
USER app
VOLUME /app/data
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"

# 單一 process：qdrant 本機模式與 SQLite 鎖都在程序內
CMD ["/app/.venv/bin/line-bot"]

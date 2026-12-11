FROM python:3.12-slim
WORKDIR /workspace
ENV UV_PYTHON_DOWNLOADS=never \
    PATH="/workspace/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

ARG ETHNOMED_EXTRAS=""
COPY pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv==0.13.13 \
    && set -- \
    && for extra in $ETHNOMED_EXTRAS; do set -- "$@" --extra "$extra"; done \
    && uv sync --locked --no-dev --no-install-project "$@"

RUN groupadd --system ethnomed \
    && useradd --system --gid ethnomed --home-dir /workspace ethnomed \
    && install -d -o ethnomed -g ethnomed /workspace/data /workspace/runtime
COPY app ./app
COPY web ./web
COPY scripts ./scripts

USER ethnomed
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/api/ready', timeout=3).close()"]
ENTRYPOINT ["python", "scripts/container_entrypoint.py"]
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

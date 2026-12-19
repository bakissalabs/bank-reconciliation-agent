FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_DEV=1
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-install-project
COPY src ./src
COPY data ./data
RUN uv sync --locked
USER nobody
EXPOSE 8000
CMD ["/app/.venv/bin/uvicorn", "reconciliation.api:app", "--host", "0.0.0.0", "--port", "8000"]

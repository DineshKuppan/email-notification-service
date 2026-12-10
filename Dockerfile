# One image for every role: API (default CMD), worker and migrations (see docker-compose.yml).

FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
# uv turns the lockfile into exact pins + hashes (offline); pip does the downloading. uv's own
# HTTP client cannot resolve DNS inside some build sandboxes (seen with Colima), pip can, and
# --require-hashes keeps the install exactly what uv.lock says.
RUN uv export --frozen --no-dev --no-emit-project --quiet -o requirements.txt \
    && python -m venv /app/.venv \
    && /app/.venv/bin/pip install --no-cache-dir --require-hashes -r requirements.txt
COPY src ./src
RUN /app/.venv/bin/pip install --no-cache-dir --no-deps .

FROM python:3.13-slim AS runtime
RUN useradd --create-home --uid 10001 app \
    && mkdir -p /app/data && chown app:app /app/data
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    LOG_FORMAT=json
USER app
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]
CMD ["uvicorn", "email_service.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

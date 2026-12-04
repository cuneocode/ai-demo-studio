# Build from the repository root. Images and Python environments stay outside Git.
FROM ghcr.io/astral-sh/uv:0.11.23 AS uv
FROM python:3.12.12-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
RUN useradd --uid 10001 --create-home studio && mkdir -p /opt/venv && chown studio:studio /opt/venv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_LINK_MODE=copy UV_NO_CACHE=1 \
    UV_CONCURRENT_INSTALLS=2 UV_CONCURRENT_DOWNLOADS=4 UV_CONCURRENT_BUILDS=1 \
    PATH=/opt/venv/bin:$PATH UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app/demos/maintenance-assistant/backend
COPY --chown=10001:10001 demos/maintenance-assistant/backend/pyproject.toml demos/maintenance-assistant/backend/uv.lock ./
RUN mkdir -p .cache && chown studio:studio . .cache
USER studio
RUN --mount=type=secret,id=studio_ca,uid=10001,gid=10001,required=false \
    if [ -f /run/secrets/studio_ca ]; then export SSL_CERT_FILE=/run/secrets/studio_ca; fi; \
    uv sync --frozen --no-dev --no-install-project
COPY --chown=10001:10001 demos/maintenance-assistant/backend/ ./
COPY --chown=10001:10001 demos/maintenance-assistant/fixtures/guidance.json /app/demos/maintenance-assistant/fixtures/guidance.json
COPY --chown=10001:10001 services/assistants/ /app/services/assistants/
COPY --chown=10001:10001 services/common/ /app/services/common/
COPY --chown=10001:10001 services/llm/studio_models.py /app/services/llm/studio_models.py
COPY --chown=10001:10001 config/studio-models.default.json /app/config/studio-models.default.json
ENV STUDIO_CONTAINER=1 STUDIO_MODELS_FILE=/run/studio/models/models.json \
    SSL_CERT_FILE=/run/studio/ca.pem REQUESTS_CA_BUNDLE=/run/studio/ca.pem
EXPOSE 8000
STOPSIGNAL SIGTERM
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "15"]

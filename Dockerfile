# Oddly in a container. Data, config overrides and reports live in /work (mount a volume):
#   docker run --rm --user "$(id -u):$(id -g)" -v "$PWD/oddly-work:/work" ghcr.io/skraptt/oddly live --days 3
#   docker run --rm --user "$(id -u):$(id -g)" -p 8000:8000 -v "$PWD/oddly-work:/work" \
#     ghcr.io/skraptt/oddly serve --host 0.0.0.0
# BASE: any python:3.12-slim image, e.g. from a registry mirror when Docker Hub rate-limits.
ARG BASE=python:3.12-slim
FROM ${BASE} AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md LICENSE ./
COPY config config
COPY src src
RUN uv sync --frozen --no-dev --no-editable

FROM ${BASE}
LABEL org.opencontainers.image.source="https://github.com/skraptt/oddly" \
      org.opencontainers.image.description="Explainable, rule-based anomaly detection on public Polymarket trading data" \
      org.opencontainers.image.licenses="MIT"
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1
RUN useradd --create-home --uid 1000 oddly && mkdir /work && chown oddly:oddly /work
USER oddly
WORKDIR /work
VOLUME /work
EXPOSE 8000
ENTRYPOINT ["oddly"]
CMD ["--help"]

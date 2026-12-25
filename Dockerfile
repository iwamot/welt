FROM dhi.io/python:3.15.3-debian13-dev@sha256:83d89f3d6cb217f2d5183c8a759cc7d28248a7433379ff9be9b4891394cc53bf AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:e6eaeee1574d90b4c24ea9f62446e8f5a3716afc97583ae25e6aac9c4c262756 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:393c812988d0d42812baba8228df37c2b71527039eabe41487e5b6bee83bd624 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

FROM dhi.io/python:3.15.3-debian13-dev@sha256:7bafdc62bcc24214257f955129a7b866b84d4416d7c2bb16665b642a58bf5ace AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:09e628a94fdb4c287b4e3cb0f4a61ceff2de348a1dfa37ecca2baa03bca6188c /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:393c812988d0d42812baba8228df37c2b71527039eabe41487e5b6bee83bd624 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

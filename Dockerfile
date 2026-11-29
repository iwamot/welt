FROM dhi.io/python:3.15.2-debian13-dev@sha256:e70f3e027e621fab2f827c0a30aff837c4d620759535811c3048628ccd03e687 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.10-debian13-dev@sha256:2086e09c885c7dafb1f7dd98df25383b46dbd9cdda90a8b32ecd9cf0410e1056 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.2-debian13@sha256:a8e92d93087555d33a5f1e57f80a3e05d8e24d25ba5a045e36174c4c68a19c25 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

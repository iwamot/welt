FROM dhi.io/python:3.15.3-debian13-dev@sha256:db7b4fbe65d963e2c54700f8f9dcef5ddd96d82bfc12c55314f5b415d6c152c0 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:a4002f6ec03e0290c2b00285a5b67a7825042acd31d7d70625032d7acedcabe3 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:a16afd4de484fae29fbe9aa4f36631fcde437375cc893d29d9d6276a011634fe AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

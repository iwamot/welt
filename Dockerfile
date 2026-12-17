FROM dhi.io/python:3.15.3-debian13-dev@sha256:50a78eb4168744687a8850f1ed0d721fd3e7ca61fe803a1bfab846b5055e6f2f AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:a4002f6ec03e0290c2b00285a5b67a7825042acd31d7d70625032d7acedcabe3 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:8e0c35bbf82b14d88065b8d5e3483a0a0e99bfaf399e04e43880e92d665f773b AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

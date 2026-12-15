FROM dhi.io/python:3.15.3-debian13-dev@sha256:b190acde125281ce383e833fe3059db7fcb1be8b1e882bfb1ac225d91751f9e3 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:5c968ed9f6f4b58fc5798ef98cbf3af444b6d48aaa2c09d074a787fd301138cc /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:983dfb9e06828b0148aa37e5bd239b39ddeb181f4708661c7c6a8c9161891f12 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

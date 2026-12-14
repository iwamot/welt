FROM dhi.io/python:3.15.3-debian13-dev@sha256:1f80ebf0dc5613f81fd6eb22c30521055ff8d446f362eb743777054d36da1a28 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:7b6b37dbf9743ba0d27e4200e68d1e789ba4a42fb82a994f0e3009aed0192e7d /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:47987f0722d43e4e3f750af4a3f4d1bd7f8354405d0429f1eb65f24331dd68ca AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

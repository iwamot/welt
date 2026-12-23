FROM dhi.io/python:3.15.3-debian13-dev@sha256:e18493bc981a8e6568ed645fe6613f4edb6ac695b2e51e6b37631721d6ea95d8 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:95896c1ca03d224465f5ebbabf582b3f426e9cc070dead4b4a11f04399356f5e /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:360b5dc8dd067307ccf90d0f7c3c5e33b511cedc217702fdbd3c5358b51bacc4 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

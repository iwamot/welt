FROM dhi.io/python:3.15.3-debian13-dev@sha256:c0c1dc5b757e6f68a6df60dd0da2d74b2dd295e21621ab075a6f413fa61febcd AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:2cf93c15d82d4995ef5afadf1c25fdb321d23f9bafdf023c8cb7a21717e51dc8 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:af0b72322de119398e4669a555094d7a41ff3e2a362cc7f4a61135ee881e4d3d AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

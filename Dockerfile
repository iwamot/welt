FROM dhi.io/python:3.15.3-debian13-dev@sha256:83d89f3d6cb217f2d5183c8a759cc7d28248a7433379ff9be9b4891394cc53bf AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:95896c1ca03d224465f5ebbabf582b3f426e9cc070dead4b4a11f04399356f5e /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:af0b72322de119398e4669a555094d7a41ff3e2a362cc7f4a61135ee881e4d3d AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

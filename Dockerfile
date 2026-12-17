FROM dhi.io/python:3.15.3-debian13-dev@sha256:db7b4fbe65d963e2c54700f8f9dcef5ddd96d82bfc12c55314f5b415d6c152c0 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:1f791f62c3a5db7414f91b7589292578e3765fa6028ad04534dce2d2f429a6e6 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:8e0c35bbf82b14d88065b8d5e3483a0a0e99bfaf399e04e43880e92d665f773b AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

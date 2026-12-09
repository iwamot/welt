FROM dhi.io/python:3.15.2-debian13-dev@sha256:c4d84501e4a49ce54b2175597de6b5a79974fe4718f254587af336b5d3e96ba8 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:4ea762ec6c5909229f99620cd0115f986090b6195e1dc86c39096bd8c4ad986f /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.2-debian13@sha256:404f224b8cd786c97582f346b37ad4ad4db88adf50854a2806f491a5b9e5d23f AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

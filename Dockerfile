FROM dhi.io/python:3.15.3-debian13-dev@sha256:40b5194d765b7b66a1cd67ba4e5cae5809fe93f79a0f20a7af30a0d3e6bf377c AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:9296eeef1efc263cacff2aa14dee691901d089c3deb4914f91464ebaa384b773 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:cc989e300600ba9c13b0f218b7caf0df422fff887fbc050071f392abfed90dbb AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

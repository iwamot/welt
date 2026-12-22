FROM dhi.io/python:3.15.3-debian13-dev@sha256:032b741494bcef84f6544f49d9fdbed49c98d7240cd2cd24c92b9b75891a7a9e AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:2eda25118b6f727f57921c9fbb641e1b5195fefccb81d0a5268b2c226e0d8c4c /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:cc989e300600ba9c13b0f218b7caf0df422fff887fbc050071f392abfed90dbb AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

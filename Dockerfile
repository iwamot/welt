FROM dhi.io/python:3.15.2-debian13-dev@sha256:f1e7def2527bba3205749c11b13b401c5ec2e0bd3ef91f71be380c0e64a95ae0 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.12-debian13-dev@sha256:9e9406e72959c819221b60fe3ecec393bf32b70b1b722bf74aea9f97229e0260 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.2-debian13@sha256:e8b42dfa624fca10140536ae2244c711c772f8fd03ee2f860bfb482299a05f1d AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

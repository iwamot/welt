FROM dhi.io/python:3.15.3-debian13-dev@sha256:a67a78d6d5092599ef74f5aae60754a7478e1934eb78864ba2f957eb66071dca AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:7b6b37dbf9743ba0d27e4200e68d1e789ba4a42fb82a994f0e3009aed0192e7d /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:c63a19f1ccf0160f18ffaeec7ad70ccf95f6489e21dca02541d0e13173a6cbd8 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

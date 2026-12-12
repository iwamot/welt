FROM dhi.io/python:3.15.3-debian13-dev@sha256:a67a78d6d5092599ef74f5aae60754a7478e1934eb78864ba2f957eb66071dca AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:86afcca4b09f18e9b051cf8e6cfb3bc7719b818f7b45faefedd6b0b1df5859aa /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:c63a19f1ccf0160f18ffaeec7ad70ccf95f6489e21dca02541d0e13173a6cbd8 AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

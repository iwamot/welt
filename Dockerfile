FROM dhi.io/python:3.15.3-debian13-dev@sha256:5dac1c7168d9ccc060e764ebed33d5337135701c7d6bad5e58674ee149aa6041 AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:86afcca4b09f18e9b051cf8e6cfb3bc7719b818f7b45faefedd6b0b1df5859aa /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:47987f0722d43e4e3f750af4a3f4d1bd7f8354405d0429f1eb65f24331dd68ca AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

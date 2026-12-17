FROM dhi.io/python:3.15.3-debian13-dev@sha256:50a78eb4168744687a8850f1ed0d721fd3e7ca61fe803a1bfab846b5055e6f2f AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.13.13-debian13-dev@sha256:1f791f62c3a5db7414f91b7589292578e3765fa6028ad04534dce2d2f429a6e6 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:a16afd4de484fae29fbe9aa4f36631fcde437375cc893d29d9d6276a011634fe AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

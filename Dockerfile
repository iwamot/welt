FROM dhi.io/python:3.15.3-debian13-dev@sha256:032b741494bcef84f6544f49d9fdbed49c98d7240cd2cd24c92b9b75891a7a9e AS builder
WORKDIR /build/
COPY --from=dhi.io/uv:0.14.0-debian13-dev@sha256:885c342aab1551a05ea16e734783ae429bca0ccb8febe95017c2aef15aa292b8 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /build/
RUN uv sync --frozen --no-dev

FROM dhi.io/python:3.15.3-debian13@sha256:e773cd54c69b04352536ab3f680b664a6976d396eb72f3950982124a4421399a AS app
WORKDIR /app/
COPY --from=builder /build/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py /app/
COPY app/ /app/app/
ENTRYPOINT [ "python", "main.py" ]

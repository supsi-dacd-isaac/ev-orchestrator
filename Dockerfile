FROM python:3.11-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /bin/uv

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-python-downloads --no-cache
ENV PATH="/app/.venv/bin:$PATH"

COPY app ./app
COPY models ./models

RUN mkdir -p /app/app/services/ev_forecast/artifacts

ENV FORECASTERS_ARTIFACTS_DIR=/app/app/services/ev_forecast/artifacts

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

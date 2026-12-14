FROM python:3.11-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /bin/uv

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock .python-version ./
ARG INSTALL_TIMESTRAL=false
RUN if [ "$INSTALL_TIMESTRAL" = true ]; then uv sync --locked --extra timestral --no-dev --no-python-downloads --no-cache; \
    else uv sync --locked --no-dev --no-python-downloads --no-cache; fi
ENV PATH="/app/.venv/bin:$PATH"

COPY app ./app
COPY models ./models
COPY scripts/prepare_ev_timestral.py scripts/import_ev_school_calendar.py ./scripts/

RUN mkdir -p /app/app/services/ev_forecast/artifacts

ENV FORECASTERS_ARTIFACTS_DIR=/app/app/services/ev_forecast/artifacts

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

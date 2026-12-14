"""Verify the timeout passed to HTTPX, including startup from a deployment .env."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

from app import config


@pytest.mark.parametrize("raw", ["", "abc", "0", "-1", "nan", "inf", "-inf"])
def test_rejects_invalid_forecast_timeout(monkeypatch, raw):
    monkeypatch.setenv("REST_TIMEOUT_SECONDS", raw)
    with pytest.raises(ValueError, match="REST_TIMEOUT_SECONDS"):
        config._rest_timeout_seconds()


@pytest.mark.parametrize(
    "in_file,in_env,expected",
    [(None, None, 120), ("96.5", None, 96.5), ("97", "135", 135)],
)
def test_forecast_timeout_reaches_httpx(tmp_path, in_file, in_env, expected):
    # Import once per process just as the API does. Isolate any local .env.
    env = os.environ.copy()
    env.pop("REST_TIMEOUT_SECONDS", None)
    if in_file:
        (tmp_path / ".env").write_text(f"REST_TIMEOUT_SECONDS={in_file}\n")
    if in_env:
        env["REST_TIMEOUT_SECONDS"] = in_env
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    result = subprocess.run(
        [sys.executable, "-c", """
from unittest.mock import patch
from dotenv import load_dotenv
with patch("dotenv.load_dotenv", side_effect=lambda path: load_dotenv(".env")):
    from app.services.orchestrator.signals import rest_client

with patch.object(rest_client, "_validate_url"), patch.object(rest_client.httpx, "Client") as client:
    rest_client.post_json(base_url="https://example.org", path="/test", body={}, token=None)
    print(client.call_args.kwargs["timeout"])
"""],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=True,
    )
    assert float(result.stdout) == expected

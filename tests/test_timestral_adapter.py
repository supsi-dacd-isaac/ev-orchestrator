import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.services.ev_forecast import timestral_adapter as adapter


LEVELS = (0.01, *(i / 100 for i in range(5, 100, 5)), 0.99)


class StubTensor:
    def __init__(self, values):
        self.values = values

    def cpu(self):
        return self

    def numpy(self):
        return self.values


@pytest.fixture
def model(monkeypatch):
    class StubForecaster:
        loads = []
        calls = []
        levels = LEVELS
        values = np.tile(np.linspace(-3, 8, 21), (1, 1, 96, 1))

        @classmethod
        def from_pretrained(cls, path, **kwargs):
            cls.loads.append((path, kwargs))
            assert kwargs == {"device": "cpu", "local_files_only": True}
            return cls()

        def forecast(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(quantiles=StubTensor(self.values), quantile_levels=self.levels)

    monkeypatch.setitem(sys.modules, "timestral", SimpleNamespace(TimestralForecaster=StubForecaster))
    adapter._load_model.cache_clear()
    yield StubForecaster
    adapter._load_model.cache_clear()


@pytest.fixture
def weights(tmp_path):
    directory = tmp_path / "123"
    directory.mkdir()
    (directory / "config.json").touch()
    (directory / "model.safetensors").touch()
    return directory


@pytest.fixture
def input_grid():
    grid = pd.date_range("2026-10-25 00:45", periods=102, freq="15min", tz="Europe/Zurich")
    history = pd.Series(np.arange(6), index=grid[:6])
    return history, grid[6:]


def test_forecast_bounds_point_and_cpu_cache(model, weights, input_grid):
    history, future = input_grid
    result = adapter.forecast_timestral(history, future, weights_dir=weights, capacity=6)
    assert result.time.tolist() == list(future)
    np.testing.assert_array_equal(result.presence, model.values[0, 0, :, LEVELS.index(0.5)].clip(0, 6))
    assert result.columns.tolist() == ["time", "presence", *(f"presence_q{level}" for level in LEVELS)]
    np.testing.assert_array_equal(result.iloc[:, 2:].to_numpy(), model.values[0, 0].clip(0, 6))
    assert model.calls[0]["known_covariates"] is None
    assert model.calls[0]["prediction_length"] == 96
    np.testing.assert_array_equal(model.calls[0]["context"], history.to_numpy()[None])

    empty_site = adapter.forecast_timestral(history, future, weights_dir=weights, capacity=0)
    assert (empty_site.iloc[:, 1:] == 0).all().all()
    assert model.loads == [(weights.resolve(), {"device": "cpu", "local_files_only": True})]


def test_forecast_calendar_uses_history_through_issue_and_all_future(model, weights, input_grid):
    history, future = input_grid
    calendar = pd.DataFrame(
        {"slot": np.arange(102), "weekend": True}, index=history.index.append(future).tz_convert("UTC"),
    )
    result = adapter.forecast_timestral(
        history, future.tz_convert("UTC"), weights_dir=weights, capacity=10, calendar_features=calendar,
    )
    features = model.calls[0]["known_covariates"]
    assert features.shape == (1, 2, 102)
    np.testing.assert_array_equal(features[0], calendar.to_numpy(dtype=np.float32).T)
    assert result.time.tolist() == list(future.tz_convert("UTC"))


def test_rejects_missing_and_misaligned_input_before_loading(model, weights, input_grid):
    history, future = input_grid
    calendar = pd.DataFrame({"slot": np.arange(102, dtype=float)}, index=history.index.append(future))
    with pytest.raises(ValueError, match="calendar features must align"):
        adapter.forecast_timestral(history, future, weights_dir=weights, capacity=10, calendar_features=calendar.iloc[1:])
    with pytest.raises(ValueError, match="calendar features must align"):
        adapter.forecast_timestral(history, future, weights_dir=weights, capacity=10, calendar_features=calendar.iloc[::-1])
    calendar.iloc[-1, 0] = np.nan
    with pytest.raises(ValueError, match="Calendar features must contain finite"):
        adapter.forecast_timestral(history, future, weights_dir=weights, capacity=10, calendar_features=calendar)
    with pytest.raises(ValueError, match="start one step after history"):
        adapter.forecast_timestral(history, future + pd.Timedelta("15min"), weights_dir=weights, capacity=10)
    with pytest.raises(ValueError, match="continuous 15-minute grid"):
        adapter.forecast_timestral(history.drop(history.index[2]), future, weights_dir=weights, capacity=10)
    with pytest.raises(ValueError, match="timezone-aware timestamp index"):
        adapter.forecast_timestral(history.tz_localize(None), future, weights_dir=weights, capacity=10)
    history = history.astype("Int64")
    history.iloc[0] = pd.NA
    with pytest.raises(ValueError, match="history must contain finite"):
        adapter.forecast_timestral(history, future, weights_dir=weights, capacity=10)
    assert not model.loads


def test_rejects_nonfinite_crossed_or_unexpected_quantiles(model, weights, input_grid):
    history, future = input_grid
    original = model.values.copy()
    model.values[0, 0, 0, 0] = np.inf
    with pytest.raises(ValueError, match="nonfinite"):
        adapter.forecast_timestral(history, future, weights_dir=weights, capacity=10)
    model.values[0, 0, 0, 0] = 10
    with pytest.raises(ValueError, match="crossing"):
        adapter.forecast_timestral(history, future, weights_dir=weights, capacity=10)
    model.values = original
    model.levels = LEVELS[:-1]
    with pytest.raises(ValueError, match="unexpected horizon or quantile layout"):
        adapter.forecast_timestral(history, future, weights_dir=weights, capacity=10)


def test_weights_directory_is_explicit(monkeypatch, tmp_path):
    monkeypatch.delenv("EV_TIMESTRAL_WEIGHTS_DIR", raising=False)
    with pytest.raises(RuntimeError, match="EV_TIMESTRAL_WEIGHTS_DIR"):
        adapter.get_timestral_weights_dir(123)
    monkeypatch.setenv("EV_TIMESTRAL_WEIGHTS_DIR", str(tmp_path))
    assert adapter.get_timestral_weights_dir(209) == tmp_path.resolve() / "209"
    with pytest.raises(ValueError, match="123 or 209"):
        adapter.get_timestral_weights_dir(1)


def test_missing_weights_fail_without_attempting_load(model, tmp_path, input_grid):
    history, future = input_grid
    (tmp_path / "config.json").touch()
    with pytest.raises(FileNotFoundError, match="model.safetensors"):
        adapter.forecast_timestral(history, future, weights_dir=tmp_path, capacity=10)
    assert not model.loads


def test_missing_optional_runtime(monkeypatch, weights, input_grid):
    history, future = input_grid
    monkeypatch.setitem(sys.modules, "timestral", None)
    with pytest.raises(RuntimeError, match="optional Timestral runtime"):
        adapter.forecast_timestral(history, future, weights_dir=weights, capacity=10)

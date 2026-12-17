import logging
from copy import copy

import numpy as np
import pandas as pd
from typing import Dict, Any, Optional, List
import uuid
from datetime import datetime
import lightgbm as lgb
from .input_modes import statistics_minutes
from .intervals import interval_values

from app.services.ev_forecast.ev_utilities import (
    RECENCY_HALF_LIFE,
    station_capacities_by_sweepline,
    build_station_connection_dists,
    generate_ev_timeseries,
)

logger = logging.getLogger(__name__)



class ForecasterSim:
    """
    EV charging presence & energy simulator driven by local daily arrival profiles.

    - State: self.state[station][ev_id] = {"remaining_time": float, "remaining_energy": float}
    - Sample station profiles by weekday and reject arrivals that exceed capacity.
    - Duration and energy are sampled as correlated pairs from individual session records.
    - simulate(): constant power charging; disconnect only when BOTH energy <= 0 and time <= 0.
    - update(): reconcile to observed counts by smart removals or sampled additions.
    """

    def __init__(
        self,
        df: pd.DataFrame,
        rng: Optional[np.random.Generator] = None,
        timezone: str = "Europe/Zurich",
        calendar=None,
        statistics_resolution_minutes: int = 15,
    ) -> None:
        self.timezone = timezone
        self.statistics_resolution_minutes = statistics_minutes(statistics_resolution_minutes)
        self.station_capacities = {str(k): v for k, v in station_capacities_by_sweepline(df).items()}
        self.connection_dists = build_station_connection_dists(
            df, tz=timezone, statistics_resolution_minutes=self.statistics_resolution_minutes,
        )
        self.session_dists = self._build_session_dists(df, tz=timezone)
        self.calendar = calendar
        self.calendar_profiles = self._build_calendar_profiles(df, calendar) if calendar is not None else {}

        self.rng = rng if rng is not None else np.random.default_rng()
        self.reset()

    def _build_session_dists(self, df: pd.DataFrame, tz: str) -> dict:
        """Pool actual (duration, kWh) pairs without destroying their correlation."""
        starts = pd.to_datetime(df.start_time, utc=True, errors="coerce").dt.tz_convert(tz)
        pools = {}
        for station, start, duration, energy in zip(
            df.station_id, starts, df.duration_connection, df["energy (kWh)"],
        ):
            if pd.isna(start) or pd.isna(duration) or pd.isna(energy):
                continue
            if not (np.isfinite(duration) and np.isfinite(energy) and duration > 0 and energy >= 0):
                continue
            for key in self._pool_keys(str(station), start):
                pools.setdefault(key, []).append((duration, energy))
        return {key: np.asarray(values, dtype=float) for key, values in pools.items()}

    def _pool_keys(self, station: str, when: pd.Timestamp):
        kind = "weekend" if when.dayofweek >= 5 else "weekday"
        slot = (when.hour * 60 + when.minute) // self.statistics_resolution_minutes
        yield station, when.dayofweek, slot
        yield station, kind, slot
        if self.statistics_resolution_minutes < 60:
            yield station, kind, "hour", when.hour
        yield from ((station, kind), (station,), (None, kind), (None,))

    def _sample_session_pair(self, station: str, when: pd.Timestamp) -> np.ndarray:
        for key in self._pool_keys(station, when):
            pool = self.session_dists.get(key)
            if pool is not None and (len(pool) >= 4 or len(key) <= 2):
                return pool[self.rng.integers(len(pool))]
        raise ValueError(f"No usable duration/energy pairs for station={station}")

    def _build_calendar_profiles(self, df: pd.DataFrame, calendar) -> dict:
        """Fit dated profiles, including silent days in the observed interval."""
        starts = pd.to_datetime(df['start_time'], utc=True, errors='coerce').dt.tz_convert(self.timezone)
        ends = pd.to_datetime(df['end_time_connection'], utc=True, errors='coerce').dt.tz_convert(self.timezone)
        if not starts.notna().any():
            return {}
        local_starts = starts.dt.tz_localize(None)
        width = self.statistics_resolution_minutes
        final_instant = ends.max() - pd.Timedelta(nanoseconds=1)
        last = max(local_starts.max(), final_instant.tz_localize(None)).normalize()
        events = pd.DataFrame({
            'station': df['station_id'],
            'day': local_starts.dt.normalize(),
            'slot': (local_starts.dt.hour * 60 + local_starts.dt.minute) // width,
        }).dropna()
        day_range = pd.date_range(events.day.min(), last, freq='D')
        noon = (day_range + pd.Timedelta(hours=12)).tz_localize(self.timezone)
        flags = calendar.features(noon).reset_index(drop=True)
        weekdays = day_range.dayofweek.to_numpy()
        summer = np.array([bool(t.dst()) for t in noon])
        weights = np.exp2(-np.asarray((last - day_range) / RECENCY_HALF_LIFE))

        profiles = {}
        for station, group in events.groupby('station'):
            if str(station) not in self.station_capacities:
                continue
            dates = slice(day_range.get_loc(group.day.min()), None)
            counts = group.groupby(['day', 'slot']).size().unstack(fill_value=0)
            daily = counts.reindex(index=day_range[dates], columns=range(1440 // width), fill_value=0)
            profiles[str(station)] = (daily.to_numpy(dtype=np.int32), weekdays[dates], summer[dates],
                                      weights[dates], flags.iloc[dates])
        return profiles

    def _sample_arrival_profile(self, station, weekday, summer, signals):
        if signals is not None:
            fitted = getattr(self, 'calendar_profiles', {}).get(station)
            if fitted is not None:
                profiles, weekdays, summer_days, weights, flags = fitted
                open_days = (flags['site_closed'] == 0) | (flags['site_open'] == 1)
                same_public = (flags['public_holiday'] == signals['public_holiday']).to_numpy(dtype=bool)
                school = signals['school_holiday']
                same_school = np.ones(len(flags), dtype=bool) if pd.isna(school) else (
                    flags['school_holiday'] == school
                ).to_numpy(dtype=bool)
                same_open = (flags['site_open'] == signals['site_open']).to_numpy(dtype=bool)
                same_kind = (weekdays >= 5) == (weekday >= 5)
                comparable = open_days.to_numpy(dtype=bool) & same_kind
                pools = [same_public & same_school & same_open, same_public & same_school,
                         same_public, np.ones(len(flags), dtype=bool)]
                for similar in pools:
                    candidates = similar & comparable
                    if not candidates.any():
                        continue
                    same_weekday = candidates & (weekdays == weekday)
                    if same_weekday.sum() >= 8:
                        candidates = same_weekday
                    same_clock = candidates & (summer_days == summer)
                    if same_clock.sum() >= 8:
                        candidates = same_clock
                    indices = np.flatnonzero(candidates)
                    probabilities = weights[indices]
                    sample = self.rng.choice(indices, p=probabilities / probabilities.sum())
                    return profiles[sample]
                return np.zeros(1440 // self.statistics_resolution_minutes, dtype=np.int32)
        pool, cdf = self.connection_dists[station][weekday, summer]
        return pool[cdf.searchsorted(self.rng.random(), side='right')]

    def _quarter_profile(self, counts, day):
        """Allocate each arrival once, before slicing the day into simulation steps."""
        per_bin = self.statistics_resolution_minutes // 15
        if per_bin == 1:
            return counts
        quarters = np.zeros(96, dtype=np.int32)
        clock_change = day.utcoffset() != (day - pd.Timedelta(hours=12)).utcoffset()
        for slot in np.flatnonzero(counts):
            start = slot * per_bin
            candidates = np.arange(start, start + per_bin)
            # On a spring-forward day, an hour of a two-hour bin can be missing.
            if clock_change:
                wall = pd.Timestamp(day.date()) + pd.to_timedelta(candidates * 15, unit="min")
                valid = wall.tz_localize(self.timezone, nonexistent="NaT", ambiguous=True).notna()
                candidates = candidates[valid]
                if not len(candidates):
                    continue
            chosen = self.rng.choice(candidates, size=int(counts[slot]))
            np.add.at(quarters, chosen, 1)
        return quarters

    def _arrivals(self, when: pd.Timestamp, dt_hours: float, profiles: dict, calendar=None) -> dict[str, int]:
        """Draw one day per station and reuse it throughout this forecast."""
        if dt_hours <= 0:
            raise ValueError("dt_hours must be positive")
        if calendar is None:
            calendar = getattr(self, 'calendar', None)
        arrivals = dict.fromkeys(self.station_capacities, 0)
        stop = when + pd.Timedelta(hours=dt_hours)
        quarter = pd.Timedelta(minutes=15)
        while when < stop:
            slot = when.hour * 4 + when.minute // 15
            next_slot = when + quarter - pd.Timedelta(
                minutes=when.minute % 15, seconds=when.second, microseconds=when.microsecond,
                nanoseconds=when.nanosecond,
            )
            fraction = (min(stop, next_slot) - when) / quarter
            # The allocated profile has one bin per wall-clock quarter. The two
            # occurrences of an autumn clock change share that single bin.
            if when.fold:
                when = next_slot
                continue
            day = when.date()
            missing = [station for station in arrivals if (station, day) not in profiles]
            if missing:
                noon = pd.Timestamp(day).replace(hour=12).tz_localize(self.timezone)
                signals = None if calendar is None else calendar.features(pd.DatetimeIndex([noon])).iloc[0]
                closed = signals is not None and signals['site_closed'] and not signals['site_open']
                for station in missing:
                    counts = None if closed else self._sample_arrival_profile(
                        station, when.dayofweek, bool(noon.dst()), signals,
                    )
                    profiles[station, day] = None if closed else self._quarter_profile(counts, noon)
            for station in arrivals:
                profile = profiles[station, day]
                count = int(profile[slot]) if profile is not None else 0
                if count and fraction == 1:
                    arrivals[station] += count
                elif count:
                    # Reuse the same event times when adjacent steps split a quarter.
                    key = (station, day, slot)
                    if key not in profiles:
                        profiles[key] = self.rng.random(count)
                    times = profiles[key]
                    start = 1 - (next_slot - when) / quarter
                    end = 1 - (next_slot - min(stop, next_slot)) / quarter
                    arrivals[station] += int(np.count_nonzero((start <= times) & (times < end)))
            when = next_slot
        return arrivals

    def _gen_ev_id(self) -> str:
        return f"ev-{uuid.uuid4().hex[:12]}"

    def _available_slots(self, station: str) -> int:
        return max(self.station_capacities[station] - len(self.state[station]), 0)

    # ---------- public API ----------
    def reset(self) -> None:
        self.state: Dict[str, Dict[str, Dict[str, float]]] = {
            s: {} for s in self.station_capacities
        }

    def _local_time(self, timestamp: pd.Timestamp) -> pd.Timestamp:
        return timestamp.tz_convert(self.timezone) if timestamp.tzinfo is not None else timestamp

    def sample_new_evs(
        self,
        time_index: pd.Timestamp,
        dt_hours: float = 1.0,
        new_evs: dict[str, int] | None = None,
        p_max_kw: float = 11.0,
        max_resamples: int = 20,
        respect_capacity: bool = True,
        profiles: dict | None = None,
        calendar=None,
    ) -> dict[str, list[str]]:
        local = self._local_time(time_index)
        admitted: dict[str, list[str]] = {s: [] for s in self.station_capacities}

        if new_evs is None:
            arrivals = self._arrivals(local, dt_hours, profiles if profiles is not None else {}, calendar)
        else:
            arrivals = {
                s: int(max(v, 0))
                for s, v in new_evs.items()
                if s in self.station_capacities
            }

        for s, n in arrivals.items():
            if n <= 0:
                continue
            if respect_capacity:
                admit_target = min(n, self._available_slots(s))
            else:
                admit_target = n
            if admit_target <= 0:
                continue

            k = 0
            resample_failures = 0
            while k < admit_target:
                ok = False
                attempts = 0
                while attempts < max_resamples and not ok:
                    pair = self._sample_session_pair(s, local)
                    T, E = float(pair[0]), float(pair[1])
                    ok = (E >= 0) and (T > 0) and (E <= p_max_kw * T)
                    attempts += (not ok)
                if not ok:
                    resample_failures += 1
                    break
                ev_id = self._gen_ev_id()
                self.state[s][ev_id] = {
                    "remaining_time": T,
                    "remaining_energy": E,
                }
                admitted[s].append(ev_id)
                k += 1

            if resample_failures > 0:
                logger.warning(
                    "station %s, hour %d: resample limit (%d) exhausted for "
                    "%d of %d EVs — check p_max_kw (%.1f) vs data",
                    s, local.hour, max_resamples, admit_target - k, admit_target, p_max_kw,
                )

        return admitted

    def simulate(
        self,
        time_index: pd.Timestamp,
        dt_hours: float = 1.0,
        power_kw: float = 11.0,
    ) -> Dict[str, List[str]]:
        """Advance by *dt_hours* with constant power per EV.
        Disconnect EVs only when (remaining_energy <= 0) AND (remaining_time <= 0).
        Returns {station: [disconnected_ev_ids]}.
        """
        disconnected: Dict[str, List[str]] = {s: [] for s in self.state}
        dE = power_kw * dt_hours

        for s, evs in self.state.items():
            to_remove = []
            for ev_id, info in evs.items():
                if info["remaining_energy"] > 0:
                    info["remaining_energy"] = float(max(info["remaining_energy"] - dE, 0.0))
                info["remaining_time"] = float(info["remaining_time"] - dt_hours)
                if info["remaining_energy"] <= 0.0 and info["remaining_time"] <= 0.0:
                    to_remove.append(ev_id)
            for ev_id in to_remove:
                disconnected[s].append(ev_id)
                del evs[ev_id]
        return disconnected

    def update(
        self,
        time_index: pd.Timestamp,
        observed_stations_evs: Dict[str, int],
    ) -> Dict[str, Any]:
        """Reconcile to observed counts.

        Removal prefers EVs closest to departure (smallest remaining_time).
        Addition bypasses capacity limits since observed counts are ground truth.
        """
        removed: Dict[str, list] = {s: [] for s in self.station_capacities}
        added: Dict[str, list] = {s: [] for s in self.station_capacities}

        for s, obs in observed_stations_evs.items():
            if s not in self.state:
                # Station not seen during training (no completed sessions for this
                # charger yet). Initialize it so its connected EVs are tracked.
                self.state[s] = {}
            cur_ids = list(self.state[s].keys())
            diff = len(cur_ids) - int(obs)
            if diff > 0:
                sorted_ids = sorted(
                    cur_ids,
                    key=lambda eid: self.state[s][eid]["remaining_time"],
                )
                to_remove = sorted_ids[:diff]
                for ev_id in to_remove:
                    del self.state[s][ev_id]
                removed.setdefault(s, []).extend(to_remove)

        need: dict[str, int] = {}
        for s, obs in observed_stations_evs.items():
            cur = len(self.state[s])  # state[s] is guaranteed to exist after loop above
            if obs > cur:
                need[s] = int(obs - cur)

        # Split: known stations go through sample_new_evs (uses connection_dists);
        # unknown stations (no training data) get EVs injected directly from the
        # global session pool so capacity/distribution limits don't silently block them.
        known_need = {s: n for s, n in need.items() if s in self.station_capacities}
        unknown_need = {s: n for s, n in need.items() if s not in self.station_capacities}

        if known_need:
            admitted = self.sample_new_evs(
                time_index=time_index,
                new_evs=known_need,
                respect_capacity=False,
            )
            for s, ids in admitted.items():
                added[s].extend(ids)

        # Force-inject any EVs that sample_new_evs failed to admit (resample limit exhausted).
        # Ground-truth observed counts must be honoured regardless of distribution validity.
        # Use a fixed physics-safe pair (T=8h, E=30kWh) so the EV survives multiple
        # simulation steps without violating the charging-power constraint.
        for s, n in known_need.items():
            shortfall = n - len(added.get(s, []))
            if shortfall > 0:
                for _ in range(shortfall):
                    ev_id = self._gen_ev_id()
                    self.state[s][ev_id] = {"remaining_time": 8.0, "remaining_energy": 30.0}
                    added.setdefault(s, []).append(ev_id)

        if unknown_need:
            local = self._local_time(time_index)
            for s, n in unknown_need.items():
                for _ in range(n):
                    try:
                        pair = self._sample_session_pair(s, local)
                        T, E = float(pair[0]), float(pair[1])
                    except Exception:
                        T, E = 2.0, 10.0  # conservative fallback
                    ev_id = self._gen_ev_id()
                    self.state[s][ev_id] = {
                        "remaining_time": T,
                        "remaining_energy": E,
                    }
                    added.setdefault(s, []).append(ev_id)

        final_counts = {s: len(self.state[s]) for s in self.state}
        return {"removed": removed, "added": added, "final_counts": final_counts}

    def _sample_observed_residual(self, station, when, age, power_kw, projection=None) -> tuple[float, float]:
        # Age includes the projected gap. Replace the nominal consumption for
        # that gap with measured-power persistence, without counting it twice.
        spent = power_kw * age
        if projection is not None:
            hours, kwh = projection
            spent = power_kw * max(age - hours, 0) + kwh
        started_at = self._local_time(when - pd.Timedelta(hours=age))
        for key in self._pool_keys(station, started_at):
            pool = self.session_dists.get(key)
            if pool is None:
                continue
            durations, energies = pool.T
            survivors = pool[(durations > age) & (energies <= power_kw * durations)]
            if len(survivors) >= 4 or (len(key) <= 2 and len(survivors)):
                duration, energy = survivors[self.rng.integers(len(survivors))]
                return float(duration - age), float(max(energy - spent, 0.0))

        # The active session can outlive the completed durations in training.
        # Use the observed tail spread for its residual stay and zero energy:
        # the feasible completed pairs would have finished charging by this age.
        pool = self.session_dists.get((None,), np.empty((0, 2)))
        durations, energies = pool.T
        feasible = durations[energies <= power_kw * durations]
        if len(feasible):
            tail_start = np.quantile(feasible, 0.8)
            tail = feasible[feasible >= tail_start]
            return float(max(tail[self.rng.integers(len(tail))] - tail_start, 0.25)), 0.0

        duration, energy = (8.0, 30.0) if station in self.station_capacities else (2.0, 10.0)
        return max(duration - age, 0.25), max(min(energy, power_kw * duration) - spent, 0.0)

    def _initialize_observed_ages(self, when, counts, ages, power_kw, projected_energy=None) -> None:
        if counts is None:
            counts = {station: len(values) for station, values in ages.items()}
        for station, count in counts.items():
            connected = self.state.setdefault(station, {})
            station_ages = ages.get(station, [])
            for i in range(count):
                age = station_ages[i] if i < len(station_ages) else None
                if age is None or not np.isfinite(age) or age < 0:
                    age = 0.0
                gap = projected_energy[station][i] if projected_energy else None
                duration, energy = self._sample_observed_residual(station, when, age, power_kw, gap)
                connected[self._gen_ev_id()] = {"remaining_time": duration, "remaining_energy": energy}

    def _warm_up(self, start, dt_hours, power_kw, profiles, calendar) -> None:
        pool = self.session_dists.get((None,), np.empty((0, 2)))
        durations, energies = pool.T
        feasible = durations[energies <= power_kw * durations]
        if not len(feasible):
            return
        # Use elapsed time across local midnight and clock changes. Warm-up
        # runs as far back as a sampled session could still be connected.
        warm_up_step = min(dt_hours, 0.25)
        warm_up_steps = int(np.ceil(feasible.max() / warm_up_step))
        for remaining in range(warm_up_steps, 0, -1):
            when = start - pd.Timedelta(hours=remaining * warm_up_step)
            self.sample_new_evs(time_index=when, dt_hours=warm_up_step, p_max_kw=power_kw,
                                profiles=profiles, calendar=calendar)
            self.simulate(time_index=when, dt_hours=warm_up_step, power_kw=power_kw)

    def predict(
        self,
        steps: int = 500,
        dt_hours: float = 1.0,
        power_kw: float = 11.0,
        start_time: pd.Timestamp = pd.Timestamp(datetime(2025, 1, 1)),
        observed_counts: Optional[Dict[str, int]] = None,
        observed_ages: dict[str, list[float]] | None = None,
        input_mode: str = "live",
        calendar=None,
        projected_energy: dict[str, list[tuple[float, float] | None]] | None = None,
    ) -> pd.DataFrame:
        """Run a forward simulation and return presence / energy time series.

        Live forecasts seed connected EVs from station counts and, if supplied,
        elapsed connection hours. Calendar-only forecasts seed occupancy by
        simulating the preceding hours from the fitted distributions.
        """
        if input_mode not in {"live", "calendar_only"}:
            raise ValueError(f"Unknown simulator input mode: {input_mode}")
        if not np.isfinite(dt_hours) or dt_hours <= 0:
            raise ValueError("dt_hours must be positive and finite")
        if not np.isfinite(power_kw) or power_kw < 0:
            raise ValueError("power_kw must be nonnegative and finite")
        start_time = pd.Timestamp(start_time)
        naive_calendar_start = input_mode == "calendar_only" and start_time.tzinfo is None
        if naive_calendar_start:
            start_time = start_time.tz_localize(self.timezone)

        saved_state = self.snapshot()
        self.reset()
        presence = []
        energy_delivered = []
        times = []
        profiles = {}
        try:
            if input_mode == "calendar_only":
                self._warm_up(start_time, dt_hours, power_kw, profiles, calendar)
            elif observed_ages is not None:
                self._initialize_observed_ages(start_time, observed_counts, observed_ages, power_kw, projected_energy)
            elif observed_counts is not None:
                self.update(time_index=start_time, observed_stations_evs=observed_counts)
                for station, gaps in (projected_energy or {}).items():
                    for ev, gap in zip(self.state[station].values(), gaps):
                        if gap is not None:
                            ev["remaining_energy"] = max(0.0, ev["remaining_energy"] - gap[1])

            step = pd.Timedelta(hours=dt_hours)
            for k in range(steps):
                t = start_time + k * step
                end = t + step
                vehicle_hours, energy = 0.0, 0.0
                # Preserve the arrival grid even for hourly outputs. Integrate
                # the occupied fraction and charge BEFORE decrementing state.
                while t < end:
                    delta = min(end - t, pd.Timedelta(minutes=15))
                    hours = delta / pd.Timedelta(hours=1)
                    self.sample_new_evs(time_index=t, dt_hours=hours, p_max_kw=power_kw,
                                        profiles=profiles, calendar=calendar)
                    for station in self.state.values():
                        for ev in station.values():
                            connected = min(hours, max(0.0, ev["remaining_time"]))
                            vehicle_hours += connected
                            energy += min(ev["remaining_energy"], power_kw * connected)
                    self.simulate(time_index=t, dt_hours=hours, power_kw=power_kw)
                    t += delta
                presence.append(vehicle_hours / dt_hours)
                energy_delivered.append(energy)
                times.append(end.tz_localize(None) if naive_calendar_start else end)
        finally:
            self.state = saved_state

        return pd.DataFrame(
            {
                "connected_evs": presence,
                "energy_delivered_kwh": energy_delivered,
                "cumulative_energy_kwh": np.cumsum(energy_delivered),
            },
            index=pd.DatetimeIndex(times, name="time"),
        )

    # convenience
    def counts(self) -> Dict[str, int]:
        return {s: len(self.state[s]) for s in self.station_capacities}

    def snapshot(self) -> Dict[str, Dict[str, Dict[str, float]]]:
        return {
            s: {e: dict(info) for e, info in evs.items()}
            for s, evs in self.state.items()
        }


class InsufficientHistoryError(ValueError):
    """No complete training or calibration window for the requested horizon."""


class ForecasterReg:
    """Two shared LightGBM models for all leads, one per physical quantity.

    Feature rows describe the information available at an issue time. At fit
    and predict time each row is paired with the lead and target calendar.
    """

    # A full Cartesian product of two years at 15 min and 96 leads would
    # require >5 GiB just for one copy of the lag matrix in float32.
    # Plain live artifacts from before input modes retain their original behavior.
    input_mode = "live"
    calendar = None
    use_connection_ages = False
    MAX_TRAIN_PAIRS = 320_000
    PREDICT_BATCH_SIZE = 16_384

    def __init__(
        self,
        df: pd.DataFrame,
        freq: str = "15min",
        horizon: Optional[int] = None,
        lags: Optional[list] = None,
        timezone: str = "UTC",
        lgb_params: Optional[Dict[str, Any]] = None,
        *, input_mode="live", calendar=None, use_connection_ages=False, statistics_resolution_minutes=15,
    ) -> None:
        self.df = df
        self.statistics_resolution_minutes = statistics_minutes(statistics_resolution_minutes)
        self.input_mode = input_mode
        self.calendar = calendar
        self.use_connection_ages = use_connection_ages
        if input_mode not in ("live", "calendar_only"):
            raise ValueError("Unsupported regression input mode")
        self.freq = freq
        self.timezone = timezone
        self.delta = pd.Timedelta(freq)
        if self.delta <= pd.Timedelta(0):
            raise ValueError("freq must be positive")
        self.horizon = horizon if horizon is not None else int(pd.Timedelta("24h") / self.delta)
        if self.horizon < 1:
            raise ValueError("horizon must be positive")
        self.lags = lags if lags is not None else self.horizon
        per_hour = max(int(pd.Timedelta("1h") / self.delta), 1)
        configured = range(1, self.lags + 1) if isinstance(self.lags, int) else self.lags
        self.lag_steps = sorted(set(configured) | set(range(1, min(4 * per_hour, 17) + 1)))
        if self.lag_steps[0] < 1:
            raise ValueError("lags must be positive")
        self.windows = [w for w in (per_hour, 4 * per_hour, 24 * per_hour) if w >= 2]
        self.lag_window = max(self.lag_steps[-1], *self.windows)
        # Twenty previous weekdays span up to four weeks, plus the DST boundary.
        self.history_steps = max(self.lag_window, int(np.ceil(pd.Timedelta(days=30) / self.delta)))
        self.lgb_params = lgb_params or {}
        self.feature_cols: list[str] = []
        self.model_presence: lgb.LGBMRegressor | None = None
        self.model_energy: lgb.LGBMRegressor | None = None

    def _signals(self, source, as_of):
        """Mean occupancy, live counts and energy reported by completed sessions.

        A connection is present on [start, end). Neither its final energy nor
        its future departure is available while the connection is open.
        """
        starts = pd.to_datetime(source["start_time"], utc=True)
        ends = pd.to_datetime(source["end_time_connection"], utc=True)
        valid = starts.notna() & (ends.isna() | (ends > starts))
        starts, ends = starts[valid], ends[valid]
        if as_of is None:
            if not ends.notna().any():
                raise InsufficientHistoryError("No completed sessions for training")
            first, last = starts.min().floor(self.freq), ends.max().ceil(self.freq)
        else:
            last = pd.to_datetime(as_of, utc=True).floor(self.freq)
            first = last - self.history_steps * self.delta

        grid = pd.date_range(first, last, freq=self.delta)
        ended = ends.notna() & (ends <= last)
        done = ends[ended].sort_values()
        n_starts = starts.sort_values().searchsorted(grid, side="right")
        n_ends = done.searchsorted(grid, side="right")
        # Completed kWh is a causal feature. The energy *target* still uses
        # interval consumption, which is known retrospectively at training.
        energy = source.loc[done.index, "energy (kWh)"].fillna(0).to_numpy(dtype=float)
        before = done.searchsorted(first - self.delta, side="right")
        cumulative = np.r_[0.0, energy.cumsum()][np.r_[before, n_ends]]
        time = grid.tz_convert(self.timezone)
        return pd.DataFrame({
            "presence": interval_values(starts, ends, grid, self.delta),
            "instant": n_starts - n_ends,
            "energy": np.diff(cumulative),
        }, index=time)

    def format(self, df=None, *, inference=False, as_of=None, with_history=False):
        """Build origin features and, for training only, the next H targets.

        Supplying as_of creates a fixed lookback ending on the UTC grid even
        after long idle periods. Set with_history=True and pass the fourth
        result to predict(history=...) when using fresh observations.
        """
        if as_of is not None and not inference:
            raise ValueError("as_of is only valid at inference")
        if self.input_mode == "calendar_only" and inference:
            if as_of is None:
                raise ValueError("calendar_only inference requires an issue time")
            idx = pd.DatetimeIndex([pd.Timestamp(as_of).tz_convert("UTC").floor(self.freq)]).tz_convert(self.timezone)
            X = pd.DataFrame({"hour": idx.hour + idx.minute / 60, "dayofweek": idx.dayofweek, "month": idx.month}, index=idx)
            # No emission-time sessions, lags, or observed occupancy.
            return X, pd.DataFrame(), pd.DataFrame(), *((self.frozen_history,) if with_history else ())
        source = (self.df if df is None else df).reset_index(drop=True)
        ts = self._signals(source, as_of)
        history = (ts.presence,) if with_history else ()
        if as_of is not None:
            # Only the short-term features need an explicit matrix of lags.
            ts = ts.tail(self.lag_window + 1)
        idx = ts.index
        cols = {
            "hour": idx.hour + idx.minute / 60,
            "dayofweek": idx.dayofweek,
            "month": idx.month,
            "presence_now": ts.instant,
            "energy_completed": ts.energy,
        }
        if self.input_mode == "calendar_only":
            cols = {k: cols[k] for k in ("hour", "dayofweek", "month")}
        elif self.use_connection_ages:
            from .input_modes import age_counts
            cols.update(age_counts(source.start_time, source.end_time_connection, idx))
        for name in (() if self.input_mode == "calendar_only" else ("presence", "energy")):
            series = ts[name]
            for lag in self.lag_steps:
                cols[f"{name}_lag_{lag}"] = series.shift(lag)
            for window in self.windows:
                rolling = series.shift(1).rolling(window)
                cols[f"{name}_rmean_{window}"] = rolling.mean()
                cols[f"{name}_rstd_{window}"] = rolling.std()
        X = pd.DataFrame(cols, index=idx).dropna()
        if inference:
            return X, pd.DataFrame(), pd.DataFrame(), *history

        realized = generate_ev_timeseries(source, freq=self.freq, timezone=self.timezone)
        X = X.iloc[:-self.horizon]

        def targets(series):
            return pd.DataFrame({
                f"t+{lead}": series.shift(-lead).reindex(X.index)
                for lead in range(1, self.horizon + 1)
            }, index=X.index)

        return X, targets(ts.presence), targets(realized.energy_consumed), *history

    def _pairs(self, n):
        """Keep every origin and spread leads across the entire horizon."""
        count = min(self.horizon, max(1, self.MAX_TRAIN_PAIRS // n))
        origins = np.repeat(np.arange(n), count)
        if count == self.horizon:
            return origins, np.tile(np.arange(1, self.horizon + 1), n)
        # Stratified systematic sample with reproducible random phase per
        # origin, independent of time of day and day of week.
        phase = np.random.default_rng(0).random(n)
        leads = (phase[:, None] + np.arange(count)) * (self.horizon / count)
        return origins, leads.astype(int).ravel() + 1

    @staticmethod
    def _calendar_features(issue, target, history, statistics_resolution_minutes=15):
        """Same local clock time on previous dates, censored at each issue.

        Skip missing spring slots. On the autumn fold use the first occurrence.
        The absolute-time check also covers 23-hour days and horizons over 24h.
        """
        wall = history.index.tz_localize(None)
        keep = ~wall.duplicated(keep="first")
        wall = wall[keep]
        observed = history.index[keep]
        values = history.to_numpy(dtype=float)[keep]
        width = pd.Timedelta(minutes=statistics_resolution_minutes)
        step = history.index[1] - history.index[0] if len(history) > 1 else width
        aggregate = width > step
        if aggregate:
            # Average within each local day/bin before comparing different days.
            # Keep the last actual observation time to guard against future data.
            grouped = pd.DataFrame({"value": values, "at": observed}).groupby(wall.floor(width))
            bins = grouped.agg({"value": "mean", "at": "max"})
            wall = bins.index
            values = bins.value.to_numpy()
            observed = pd.DatetimeIndex(bins["at"])
        local = target.tz_localize(None).to_numpy(dtype="datetime64[ns]")
        day = local.astype("datetime64[D]")
        clock = local - day
        at = issue.tz_localize(None).to_numpy(dtype="datetime64[ns]")
        if aggregate:
            clock = clock // width.to_timedelta64() * width.to_timedelta64()
        # A partial bin at the issue must not change when training sees its tail.
        end_offset = width.to_timedelta64() if aggregate else np.timedelta64(0, "ns")
        latest = np.minimum(day - 1, (at - clock - end_offset).astype("datetime64[D]"))

        def lookup(dates):
            positions = wall.get_indexer(dates + clock)
            available = (positions >= 0) & (observed.take(positions) <= issue)
            if aggregate:
                available &= dates + clock + end_offset <= at
            return np.where(available, values[positions], np.nan)

        codes, times = target.factorize()
        dst = np.array([bool(t.dst()) for t in times], dtype=np.int8)
        result = {
            "target_dst": dst[codes],
            "presence_day_ago": lookup(day - 1),
            "presence_week_ago": lookup(day - 7),
        }
        # Keep missing history distinct from an observed zero on short series.
        weekdays = np.column_stack([
            lookup(np.busday_offset(latest, -i, roll="backward")) for i in range(20)
        ])
        for n in (5, 20):
            recent = pd.DataFrame(weekdays[:, :n])
            result[f"weekday_mean_{n}"] = recent.mean(axis=1).to_numpy()
            result[f"weekday_median_{n}"] = recent.median(axis=1).to_numpy()
        return result

    def _design(self, X, origins, leads, history=None):
        issue = X.index.take(origins)
        target = issue + leads * self.delta
        if history is None:
            history = self._signals(self.df, None).presence
        values = X.to_numpy(dtype=np.float32, copy=False)[origins]
        long = pd.DataFrame(values, columns=X.columns)
        long["step"] = leads
        long["target_hour"] = target.hour + target.minute / 60
        long["target_dayofweek"] = target.dayofweek
        long["target_weekend"] = (target.dayofweek >= 5).astype(int)
        if self.input_mode == "calendar_only":
            from .input_modes import frozen_profile
            features = {"historical_slot_mean": frozen_profile(
                issue, target, history, self.statistics_resolution_minutes,
            )}
        else:
            features = self._calendar_features(issue, target, history, self.statistics_resolution_minutes)
        if self.calendar is not None:
            distinct = target.unique()
            cal = self.calendar.features(distinct).reindex(target)
            for k in cal:
                values_at_issue = cal[k].to_numpy()
                if self.calendar.available_from is not None and k != "public_holiday":
                    values_at_issue = np.where(issue >= self.calendar.available_from, values_at_issue, np.nan)
                features[k] = values_at_issue
        for name, column in features.items():
            long[name] = column
        return long

    def _fit(self, X, presence, energy, history, params, *, energy_until=None):
        if X.empty:
            raise InsufficientHistoryError("Insufficient history for training")
        # Identical final fits must not depend on which histogram layout won
        # LightGBM's timing probe, or on the order of parallel reductions.
        params = dict(params)
        params.setdefault("deterministic", True)
        if params["deterministic"] and not params.get("force_row_wise"):
            params.setdefault("force_col_wise", True)
        if self.input_mode == "calendar_only":
            self.frozen_history = history.copy()
        self.feature_cols = list(X.columns)
        origins, leads = self._pairs(len(X))
        design = self._design(X, origins, leads, history)
        indices = (origins, leads - 1)
        age = (X.index[-1] - X.index.take(origins)) / RECENCY_HALF_LIFE
        weights = np.exp2(-np.asarray(age))
        weights /= weights.mean()
        self.model_presence = lgb.LGBMRegressor(**params).fit(
            design, presence.to_numpy()[indices], sample_weight=weights,
        )
        energy_targets = energy.to_numpy()[indices]
        if energy_until is not None:
            # A target at t covers [t - delta, t). An open session's final
            # kWh would leak into every overlapping interval, even before issue.
            known = X.index.take(origins) + leads * self.delta <= energy_until
            if not known.any():
                raise InsufficientHistoryError("No known energy labels before calibration")
            design = design.loc[known]
            energy_targets = energy_targets[known]
            weights = weights[known]
            weights /= weights.mean()
        self.model_energy = lgb.LGBMRegressor(**params).fit(
            design, energy_targets, sample_weight=weights,
        )

    def train(self, df=None, lgb_params=None, verbose=-1):
        params = {**self.lgb_params, **(lgb_params or {})}
        params.setdefault("verbosity", verbose)
        self._fit(*self.format(df=df, with_history=True), params)
        return self

    def _predictions(self, X, history=None):
        """Return two origin-by-lead matrices without expanding all dates at once."""
        if self.model_presence is None or self.model_energy is None:
            raise RuntimeError("Call train() before predict().")
        X = X[self.feature_cols]
        if self.input_mode == "calendar_only":
            history = self.frozen_history
        if history is None:
            history = self._signals(self.df, None).presence
        n = len(X) * self.horizon
        p, e = np.empty(n), np.empty(n)
        for start in range(0, n, self.PREDICT_BATCH_SIZE):
            part = slice(start, min(start + self.PREDICT_BATCH_SIZE, n))
            rows, offsets = np.divmod(np.arange(part.start, part.stop), self.horizon)
            design = self._design(X, rows, offsets + 1, history)
            p[part] = self.model_presence.predict(design)
            e[part] = self.model_energy.predict(design)
        return p.reshape(len(X), self.horizon), e.reshape(len(X), self.horizon)

    def predict(self, X: pd.DataFrame, *, history=None) -> pd.DataFrame:
        if isinstance(X, pd.Series):
            X = X.to_frame().T
        p, e = self._predictions(X, history)
        origins = X.index.repeat(self.horizon)
        leads = np.tile(np.arange(1, self.horizon + 1), len(X))
        return pd.DataFrame({
            "origin": origins,
            "time": origins + leads * self.delta,
            "presence": p.ravel(),
            "energy_consumed": e.ravel(),
        })


class ForecasterRegProb(ForecasterReg):
    """Shared regressors with signed residual quantiles per origin hour and lead."""

    DEFAULT_QUANTILES = [0.01, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.99]
    CALIBRATION_FOLDS = 5

    def __init__(
        self, df, freq="15min", horizon=None, lags=None, timezone="UTC",
        lgb_params=None, cal_fraction=0.2, quantiles=None, *, input_mode="live", calendar=None, use_connection_ages=False,
        statistics_resolution_minutes=15,
    ):
        super().__init__(df, freq, horizon, lags, timezone, lgb_params, input_mode=input_mode, calendar=calendar,
                         use_connection_ages=use_connection_ages, statistics_resolution_minutes=statistics_resolution_minutes)
        if not 0 < cal_fraction < 1:
            raise ValueError("cal_fraction must be between 0 and 1")
        self.cal_fraction = cal_fraction
        self.quantiles = self.DEFAULT_QUANTILES.copy() if quantiles is None else list(quantiles)
        self.error_quantiles_presence = None
        self.error_quantiles_energy = None

    def train(self, df=None, lgb_params=None, verbose=-1):
        params = {**self.lgb_params, **(lgb_params or {})}
        params.setdefault("verbosity", verbose)
        source = self.df if df is None else df
        training = self.format(df=source, with_history=True)
        p_quantiles, e_quantiles = self._backtest(source, *training, params)
        self._fit(*training, params)
        self.error_quantiles_presence = p_quantiles
        self.error_quantiles_energy = e_quantiles
        return self

    def _backtest(self, source, X, presence, energy, history, params):
        """Collect out-of-sample errors from consecutive, expanding-window fits."""
        split = max(self.horizon + 1, int(len(X) * (1 - self.cal_fraction)))
        if split >= len(X):
            raise InsufficientHistoryError("Insufficient history for training and calibration")

        starts = pd.to_datetime(source["start_time"], utc=True)
        ends = pd.to_datetime(source["end_time_connection"], utc=True)
        folds = min(self.CALIBRATION_FOLDS, len(X) - split)
        backtest = copy(self)
        residuals = []
        for block in np.array_split(np.arange(split, len(X)), folds):
            # Leave a full horizon between origins so even the last training
            # energy interval ends by the first issue in this block.
            stop = block[0] - self.horizon
            issue = X.index[block[0]]
            active = starts[(starts < issue) & (ends.isna() | (ends > issue))]
            try:
                backtest._fit(
                    X.iloc[:stop], presence.iloc[:stop], energy.iloc[:stop],
                    history.loc[:issue], params, energy_until=None if active.empty else active.min(),
                )
            except InsufficientHistoryError:
                continue
            # Calendar lookups are censored at each issue, including within a block.
            boundary = issue if self.input_mode == "calendar_only" else X.index[block[-1]]
            p, e = backtest._predictions(X.iloc[block], history.loc[:boundary])
            residuals.append((
                block, presence.iloc[block].to_numpy() - p, energy.iloc[block].to_numpy() - e,
            ))

        if not residuals:
            raise InsufficientHistoryError("No calibration block with known training labels")
        indices, p_errors, e_errors = (np.concatenate(parts) for parts in zip(*residuals))
        cal = X.iloc[indices]
        return self._calibrate(cal, p_errors), self._calibrate(cal, e_errors)

    def _calibrate(self, X, errors):
        # Table indexed by local hour, zero-based lead, and quantile.
        hours = X.index.hour.to_numpy()
        fallback = np.quantile(errors, self.quantiles, axis=0).T
        table = np.empty((24, self.horizon, len(self.quantiles)))
        for hour in range(24):
            group = errors[hours == hour]
            table[hour] = np.quantile(group, self.quantiles, axis=0).T if len(group) else fallback
        return table

    def predict_pdf(self, X: pd.DataFrame, *, history=None) -> pd.DataFrame:
        if isinstance(X, pd.Series):
            X = X.to_frame().T
        result = self.predict(X, history=history)
        result["step"] = np.tile(np.arange(1, self.horizon + 1), len(X))
        result["hour"] = result.origin.dt.hour
        indices = (result.hour.to_numpy(), result.step.to_numpy() - 1)
        for target, prefix, calibration in (
            ("presence", "presence", self.error_quantiles_presence),
            ("energy_consumed", "energy", self.error_quantiles_energy),
        ):
            if calibration is None:
                raise RuntimeError("Model not calibrated. Call train() first.")
            bounds = result[target].to_numpy()[:, None] + calibration[indices]
            for j, q in enumerate(self.quantiles):
                result[f"{prefix}_q{q}"] = bounds[:, j]
        return result

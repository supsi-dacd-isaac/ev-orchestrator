"""
EV Utilities - Functions for generating time series from EV charging sessions data.

This module provides utilities to convert EV charging session data (with start_time,
end_time_connection, energy, station_id) into time series of presence and energy consumption.
"""

import pandas as pd
import numpy as np
from typing import Optional, Tuple

def station_capacities_by_sweepline(
    df: pd.DataFrame,
    start_col: str = 'start_time',
    end_col: str = 'end_time_connection',
    freq: Optional[str] = None,
) -> dict:
    """Maximum concurrent connections, using exact [start, end) times by default.

    Optional grid rounding is only for callers requesting binned overlaps.
    Sessions that hand off within a bin do not imply extra physical plugs.
    """
    starts = pd.to_datetime(df[start_col], errors="coerce", utc=True)
    ends = pd.to_datetime(df[end_col], errors="coerce", utc=True)
    valid = starts < ends
    if freq is not None:
        starts, ends = starts.dt.floor(freq), ends.dt.ceil(freq)
    station = df.loc[valid, "station_id"]
    events = pd.concat([
        pd.DataFrame({"station": station, "time": starts[valid], "change": 1}),
        pd.DataFrame({"station": station, "time": ends[valid], "change": -1}),
    ])
    changes = events.groupby(["station", "time"])["change"].sum()
    return changes.groupby(level=0).cumsum().groupby(level=0).max().to_dict()


def generate_ev_timeseries_by_station(
    df: pd.DataFrame,
    freq: str = '1h',
    start_time_col: str = 'start_time',
    end_time_col: str = 'end_time_connection',
    energy_col: str = 'energy (kWh)',
    station_col: str = 'station_id',
    time_range: Optional[Tuple[pd.Timestamp, pd.Timestamp]] = None,
    timezone: str = 'UTC'
) -> pd.DataFrame:
    """
    Generate time series of EV presence and energy consumed, grouped by station.
    
    Returns a DataFrame with MultiIndex columns (station_id, metric) where
    metric is 'presence' or 'energy_consumed'.
    
    Parameters
    ----------
    df : pd.DataFrame
        DataFrame containing charging session data
    freq : str, default '1h'
        Frequency of the output time series
    start_time_col, end_time_col, energy_col, station_col : str
        Column names for the respective fields
    time_range : tuple, optional
        Time range for the output
    timezone : str, default 'UTC'
        Timezone for the output
    
    Returns
    -------
    pd.DataFrame
        Time series with MultiIndex columns (station_id, metric)
    """
    stations = df[station_col].unique()
    
    results = {}
    for station in stations:
        station_df = df[df[station_col] == station]
        ts = generate_ev_timeseries(
            station_df,
            freq=freq,
            start_time_col=start_time_col,
            end_time_col=end_time_col,
            energy_col=energy_col,
            time_range=time_range,
            timezone=timezone
        )
        results[station] = ts
    
    # Combine into MultiIndex DataFrame
    combined = pd.concat(results, axis=1, names=['station_id', 'metric'])
    
    return combined


def generate_ev_timeseries(
    df: pd.DataFrame,
    freq: str = '1h',
    start_time_col: str = 'start_time',
    end_time_col: str = 'end_time_connection',
    energy_col: str = 'energy (kWh)',
    time_range: Optional[Tuple[pd.Timestamp, pd.Timestamp]] = None,
    timezone: str = 'UTC'
) -> pd.DataFrame:
    """
    Generate time series of total EV presence and energy consumed from charging session data.
    
    This function creates a time series DataFrame containing:
    - 'presence': Total number of EVs connected at each time step
    - 'energy_consumed': Energy consumed during each time step (assuming constant charging rates)
    
    All internal calculations are done in UTC to avoid DST issues, then converted
    to the requested timezone at the end.
    
    Parameters
    ----------
    df : pd.DataFrame
        DataFrame containing charging session data
    freq : str, default '1h'
        Frequency of the output time series (e.g., '15min', '30min', '1h')
    start_time_col : str, default 'start_time'
        Name of the column containing session start times
    end_time_col : str, default 'end_time_connection'
        Name of the column containing session end times
    energy_col : str, default 'energy (kWh)'
        Name of the column containing total energy consumed per session
    time_range : tuple of (start, end) timestamps, optional
        If provided, limits the output to this time range.
    timezone : str, default 'UTC'
        Timezone for the output time series
    
    Returns
    -------
    pd.DataFrame
        Time series DataFrame with DatetimeIndex and columns:
        - 'presence': Number of EVs connected at each time step
        - 'energy_consumed': Energy consumed (kWh) during each time step
    """
    sessions = df.copy()
    
    # Convert time columns to UTC (all calculations done in UTC to avoid DST issues)
    sessions[start_time_col] = pd.to_datetime(sessions[start_time_col], utc=True)
    sessions[end_time_col] = pd.to_datetime(sessions[end_time_col], utc=True)
    
    # Handle invalid sessions
    invalid_mask = sessions[end_time_col] <= sessions[start_time_col]
    sessions = sessions[~invalid_mask].copy()
    
    if len(sessions) == 0:
        raise ValueError("No valid sessions after filtering")
    
    # Calculate charging rate
    sessions['duration_hours'] = (
        sessions[end_time_col] - sessions[start_time_col]
    ).dt.total_seconds() / 3600
    sessions['charging_rate_kw'] = sessions[energy_col] / sessions['duration_hours']
    
    # Determine time range (in UTC)
    if time_range is None:
        ts_start = sessions[start_time_col].min().floor(freq)
        ts_end = sessions[end_time_col].max().ceil(freq)
    else:
        # Convert time_range to UTC if needed
        ts_start = pd.Timestamp(time_range[0]).tz_convert('UTC') if pd.Timestamp(time_range[0]).tz is not None else pd.Timestamp(time_range[0], tz='UTC')
        ts_end = pd.Timestamp(time_range[1]).tz_convert('UTC') if pd.Timestamp(time_range[1]).tz is not None else pd.Timestamp(time_range[1], tz='UTC')
    
    # Create time index in UTC (no DST issues)
    time_index_utc = pd.date_range(start=ts_start, end=ts_end, freq=freq, tz='UTC')
    freq_td = pd.Timedelta(freq)
    
    # Initialize output arrays
    presence = np.zeros(len(time_index_utc))
    energy_consumed = np.zeros(len(time_index_utc))
    
    # Convert to numpy for faster processing
    start_times = sessions[start_time_col].values
    end_times = sessions[end_time_col].values
    charging_rates = sessions['charging_rate_kw'].values
    
    # For each time step, calculate presence and energy
    for i, t in enumerate(time_index_utc):
        t_np = t.to_numpy()
        t_next_np = (t + freq_td).to_numpy()
        
        # Find sessions that overlap with this time interval [t, t+freq)
        # A session overlaps if: start < t+freq AND end > t
        active_mask = (start_times < t_next_np) & (end_times > t_np)
        
        # Count presence (number of active sessions)
        presence[i] = active_mask.sum()
        
        # Calculate energy consumed in this interval
        if active_mask.any():
            active_starts = start_times[active_mask]
            active_ends = end_times[active_mask]
            active_rates = charging_rates[active_mask]
            
            # Overlap start = max(session_start, interval_start)
            overlap_starts = np.maximum(active_starts, t_np)
            # Overlap end = min(session_end, interval_end)
            overlap_ends = np.minimum(active_ends, t_next_np)
            
            # Duration of overlap in hours
            overlap_hours = (overlap_ends - overlap_starts).astype('timedelta64[s]').astype(float) / 3600
            overlap_hours = np.maximum(overlap_hours, 0)
            
            # Energy = rate * overlap_duration
            energy_consumed[i] = (active_rates * overlap_hours).sum()
    
    # Create result DataFrame
    result = pd.DataFrame({
        'presence': presence.astype(int),
        'energy_consumed': energy_consumed
    }, index=time_index_utc)
    
    result.index.name = 'time'
    
    # Convert index to requested timezone (safe conversion from UTC)
    if timezone != 'UTC':
        result.index = result.index.tz_convert(timezone)
    
    return result

RECENCY_HALF_LIFE = pd.Timedelta(days=90)


def build_station_connection_dists(
    df: pd.DataFrame, tz: str = "Europe/Zurich", min_days: int = 8,
    statistics_resolution_minutes: int = 15,
) -> dict[str, dict[tuple[int, bool], tuple[np.ndarray, np.ndarray]]]:
    """Historical arrival profiles by station and local weekday.

    Keep silent days from each station's first start to the end of observation.
    A short weekday history borrows days of the same type, never weekdays
    for a weekend. Each row is a whole day so its slots can be sampled jointly.
    Return the profiles and the cumulative probabilities for each day type.
    """
    from .input_modes import statistics_minutes
    width = statistics_minutes(statistics_resolution_minutes)
    starts = pd.to_datetime(df["start_time"], utc=True, errors="coerce").dt.tz_convert(tz)
    ends = pd.to_datetime(df["end_time_connection"], utc=True, errors="coerce").dt.tz_convert(tz)
    local = starts.dt.tz_localize(None)
    if not local.notna().any():
        return {}
    # A session ending at midnight gives no exposure on the following date.
    final_instant = ends.max() - pd.Timedelta(nanoseconds=1)
    last = max(local.max(), final_instant.tz_localize(None)).normalize()
    events = pd.DataFrame({
        "station": df["station_id"], "day": local.dt.normalize(),
        "slot": (local.dt.hour * 60 + local.dt.minute) // width,
    }).dropna()
    result = {}
    for station, group in events.groupby("station"):
        days = pd.date_range(group.day.min(), last, freq="D")
        counts = group.groupby(["day", "slot"]).size().unstack(fill_value=0)
        profiles = counts.reindex(index=days, columns=range(1440 // width), fill_value=0).to_numpy(dtype=np.int32)
        pools = {}
        noon = (days + pd.Timedelta(hours=12)).tz_localize(tz)
        summer = np.array([bool(t.dst()) for t in noon])
        weights = np.exp2(-np.asarray((last - days) / RECENCY_HALF_LIFE))
        for weekday in range(7):
            mask = days.dayofweek == weekday
            if mask.sum() < min_days:
                mask = (days.dayofweek >= 5) == (weekday >= 5)
            for dst in (False, True):
                same_clock = mask & (summer == dst)
                chosen = same_clock if same_clock.sum() >= min_days else mask
                if chosen.any():
                    cdf = weights[chosen].cumsum()
                    pools[weekday, dst] = profiles[chosen], cdf / cdf[-1]
                else:
                    pools[weekday, dst] = np.zeros((1, 1440 // width), dtype=np.int32), np.ones(1)
        result[str(station)] = pools
    return result

if __name__ == '__main__':
    import matplotlib.pyplot as plt
    from pathlib import Path
    
    # Load the dataset - resolve path relative to this script
    script_dir = Path(__file__).parent
    data_path = script_dir / '../../datasets/AIC/capriasca_dataset_matched_occupancy_power.csv'
    data_path = data_path.resolve()
    df = pd.read_csv(str(data_path))

    # Generate time series at 1-hour resolution
    print("\nGenerating time series (1h resolution)...")
    ts_1h = generate_ev_timeseries(
        df,
        freq='1h',
        timezone='Europe/Zurich'
    )

    ts_1h_bs = generate_ev_timeseries_by_station(
        df,
        freq='1h',
        timezone='Europe/Zurich'
    )


    # Generate time series at 15-minute resolution
    print("\nGenerating time series (15min resolution)...")
    ts_15min = generate_ev_timeseries(
        df,
        freq='15min',
        timezone='Europe/Zurich'
    )

    # Create plots
    fig, axes = plt.subplots(3, 1, figsize=(14, 10), sharex=False)
    
    # Plot 1: Presence over full period (1h)
    ax1 = axes[0]
    ax1.plot(ts_1h.index, ts_1h['presence'], color='steelblue', linewidth=0.8)
    ax1.fill_between(ts_1h.index, 0, ts_1h['presence'], alpha=0.3, color='steelblue')
    ax1.set_ylabel('Number of EVs Connected')
    ax1.set_title('EV Presence Over Time (1h resolution)')
    ax1.grid(True, alpha=0.3)
    ax1.set_xlim(ts_1h.index.min(), ts_1h.index.max())
    
    # Plot 2: Energy consumption over full period (1h)
    ax2 = axes[1]
    ax2.plot(ts_1h.index, ts_1h['energy_consumed'], color='darkorange', linewidth=0.8)
    ax2.fill_between(ts_1h.index, 0, ts_1h['energy_consumed'], alpha=0.3, color='darkorange')
    ax2.set_ylabel('Energy Consumed (kWh)')
    ax2.set_title('Energy Consumption Over Time (1h resolution)')
    ax2.grid(True, alpha=0.3)
    ax2.set_xlim(ts_1h.index.min(), ts_1h.index.max())
    
    # Plot 3: Zoomed view of one week (15min resolution)
    ax3 = axes[2]
    # Select one week of data for the zoomed view
    week_start = ts_15min.index.min() + pd.Timedelta(days=7)
    week_end = week_start + pd.Timedelta(days=7)
    ts_week = ts_15min.loc[week_start:week_end]
    
    ax3_twin = ax3.twinx()
    line1, = ax3.plot(ts_week.index, ts_week['presence'], color='steelblue', linewidth=1.2, label='Presence')
    line2, = ax3_twin.plot(ts_week.index, ts_week['energy_consumed'], color='darkorange', linewidth=1.2, label='Energy')
    
    ax3.set_ylabel('Number of EVs Connected', color='steelblue')
    ax3_twin.set_ylabel('Energy Consumed (kWh)', color='darkorange')
    ax3.set_title(f'EV Presence and Energy (15min resolution) - Week of {week_start.strftime("%Y-%m-%d")}')
    ax3.grid(True, alpha=0.3)
    ax3.tick_params(axis='y', labelcolor='steelblue')
    ax3_twin.tick_params(axis='y', labelcolor='darkorange')
    
    # Add legend
    lines = [line1, line2]
    labels = [l.get_label() for l in lines]
    ax3.legend(lines, labels, loc='upper right')
    
    plt.tight_layout()
    output_path = script_dir / 'ev_timeseries_plot.png'
    plt.savefig(str(output_path), dpi=150, bbox_inches='tight')
    print(f"\nPlot saved to '{output_path}'")
    plt.show()
    
    # Additional statistics
    print("\n" + "="*60)
    print("STATISTICS")
    print("="*60)
    print(f"\nTotal energy consumed: {ts_1h['energy_consumed'].sum():.2f} kWh")
    print(f"Max simultaneous EVs: {ts_1h['presence'].max()}")
    print(f"Average EVs connected: {ts_1h['presence'].mean():.2f}")
    print(f"Max hourly energy: {ts_1h['energy_consumed'].max():.2f} kWh")
    print(f"Average hourly energy: {ts_1h['energy_consumed'].mean():.2f} kWh")
    
    # Daily patterns
    ts_1h_local = ts_1h.copy()
    ts_1h_local['hour'] = ts_1h_local.index.hour
    ts_1h_local['dayofweek'] = ts_1h_local.index.dayofweek
    
    print("\n--- Average Presence by Hour of Day ---")
    hourly_avg = ts_1h_local.groupby('hour')['presence'].mean()
    print(hourly_avg.round(2))
    
    print("\n--- Average Presence by Day of Week ---")
    daily_avg = ts_1h_local.groupby('dayofweek')['presence'].mean()
    daily_avg.index = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    print(daily_avg.round(2))



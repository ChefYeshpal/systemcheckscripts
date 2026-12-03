#!/usr/bin/env python3
"""
trends.py - long-term view of the monitor logs (weeks to years).

    python analyze/trends.py                # refresh rollups, print trends, save graphs
    python analyze/trends.py --days 90      # only graph the last 90 days
    python analyze/trends.py --no-plot      # numbers only
    python analyze/trends.py --theme dark   # dark graphs
    python analyze/trends.py --rebuild      # discard the rollups and rebuild from raw logs

What it does
  1. Reads every raw log (.csv and the .csv.gz made by archive.sh) and boils
     it down into three small files in logs/rollup/:
         daily.csv     one row per day   (battery health, temperatures, hours, ...)
         hourly.csv    one row per hour  (CPU usage, temperature, power on battery)
         sessions.csv  one row per discharge session (drain rate, watts, capacity)
     Rows for days whose raw logs are gone are kept, so deleting old raw logs
     never loses the trend.
  2. Prints a long-term summary: where each number is now, where it was in
     your first week of data, how fast it is changing, and rough forecasts.
  3. Saves two graphs to reports/: the trends over time, and weekday-by-hour
     heatmaps of when the laptop is busy.

Needs pandas and matplotlib (see requirements.txt). Analysis only; the
monitoring itself is plain bash.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import report as R  # noqa: E402  (shared log loader, session finder and colours)

ROOT = HERE.parent
MONITORS = ("battery", "cpu", "memory", "disk")
HOT_C = 90.0  # a CPU above this is "running hot"
MID_LOAD = (20.0, 60.0)  # CPU usage band used to compare temperatures like for like
CAPACITY_MIN_DROP = 20.0  # sessions must drain at least this many points to estimate capacity
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# ------------------------------------------------------------------ rollups


def _col(df: pd.DataFrame, name: str) -> pd.Series:
    """A column, or an all-NaN series if this machine doesn't log it."""
    if name in df:
        return df[name]
    return pd.Series(np.nan, index=df.index, dtype=float)


def _intervals(df: pd.DataFrame) -> pd.Series:
    """Hours until the next sample for every row; 0 across logging gaps."""
    dt = df["timestamp"].shift(-1) - df["timestamp"]
    base = dt.median() if len(df) > 2 else pd.NaT
    limit = max(base * 3, pd.Timedelta(minutes=5)) if pd.notna(base) else pd.Timedelta(minutes=5)
    hours = dt.dt.total_seconds() / 3600
    return hours.where(dt <= limit, 0.0).fillna(0.0)


def battery_daily(b: pd.DataFrame) -> pd.DataFrame:
    if b.empty:
        return pd.DataFrame()
    b = b.copy()
    by = b["timestamp"].dt.normalize()
    hours = _intervals(b)
    status = b["status"] if "status" in b else pd.Series("", index=b.index)
    discharging = status == "Discharging"
    ac = _col(b, "ac_online")
    plugged = (ac == 1) if ac.notna().any() else status.isin(["Charging", "Full", "Not charging"])
    watts = _col(b, "power_w")

    out = pd.DataFrame({
        "hours_logged": hours.groupby(by).sum(),
        "hours_on_battery": hours.where(discharging, 0.0).groupby(by).sum(),
        "hours_plugged": hours.where(plugged, 0.0).groupby(by).sum(),
        "batt_avg_w": watts.where(discharging).groupby(by).mean(),
        "batt_max_w": watts.where(discharging).groupby(by).max(),
    })
    # Health is only trustworthy near full charge: the fuel gauge re-estimates
    # capacity wildly when the battery is nearly empty.
    near_full = (_col(b, "percent") >= 90) & _col(b, "health_pct").notna()
    out["health_pct"] = _col(b, "health_pct").where(near_full).groupby(by).median()
    out["full_wh"] = _col(b, "energy_full_wh").where(near_full).groupby(by).median()
    return out


def cpu_daily(c: pd.DataFrame) -> pd.DataFrame:
    if c.empty:
        return pd.DataFrame()
    by = c["timestamp"].dt.normalize()
    temp = _col(c, "temp_c")
    usage = _col(c, "usage_pct")
    hot = (temp >= HOT_C).astype(float).where(temp.notna())

    out = pd.DataFrame({
        "temp_avg": temp.groupby(by).mean(),
        "temp_p95": temp.groupby(by).quantile(0.95),
        "temp_max": temp.groupby(by).max(),
        "hot_pct": hot.groupby(by).mean() * 100,
        "usage_avg": usage.groupby(by).mean(),
        "load_avg": _col(c, "load1").groupby(by).mean(),
        "freq_avg": _col(c, "freq_mhz").groupby(by).mean(),
    })
    # Temperature at a moderate, comparable load: if this creeps up over the
    # weeks while the load stays the same, cooling is getting worse.
    mid = usage.between(*MID_LOAD) & temp.notna()
    count = temp.where(mid).groupby(by).count()
    out["temp_mid_load"] = temp.where(mid).groupby(by).median().where(count >= 10)
    return out


def memory_daily(m: pd.DataFrame) -> pd.DataFrame:
    if m.empty:
        return pd.DataFrame()
    by = m["timestamp"].dt.normalize()
    used = _col(m, "mem_used_pct")
    return pd.DataFrame({
        "mem_used_avg": used.groupby(by).mean(),
        "mem_used_max": used.groupby(by).max(),
        "swap_max_mb": _col(m, "swap_used_mb").groupby(by).max(),
    })


def disk_daily(d: pd.DataFrame) -> pd.DataFrame:
    if d.empty:
        return pd.DataFrame()
    by = d["timestamp"].dt.normalize()
    return pd.DataFrame({
        "disk_used_pct": _col(d, "used_pct").groupby(by).last(),
        "disk_free_gb": _col(d, "avail_gb").groupby(by).min(),
        "disk_read_kbps": _col(d, "read_kbps").groupby(by).mean(),
        "disk_write_kbps": _col(d, "write_kbps").groupby(by).mean(),
    })


def hourly_table(c: pd.DataFrame, b: pd.DataFrame) -> pd.DataFrame:
    parts = []
    if not c.empty:
        key = c["timestamp"].dt.floor("h")
        parts.append(pd.DataFrame({
            "usage_avg": _col(c, "usage_pct").groupby(key).mean(),
            "temp_avg": _col(c, "temp_c").groupby(key).mean(),
        }))
    if not b.empty and "power_w" in b and "status" in b:
        d = b[b["status"] == "Discharging"]
        if not d.empty:
            parts.append(pd.DataFrame({
                "batt_power_w": d["power_w"].groupby(d["timestamp"].dt.floor("h")).mean(),
            }))
    if not parts:
        return pd.DataFrame()
    out = pd.concat(parts, axis=1)
    out.index.name = "hour_start"
    return out


def _energy_wh(g: pd.DataFrame) -> float:
    """Energy drawn during a run of samples: watts integrated over time (NaN if power is missing)."""
    if "power_w" not in g or len(g) < 2:
        return np.nan
    t = g["timestamp"].to_numpy().astype("datetime64[s]").astype(float)
    w = g["power_w"].to_numpy(dtype=float)
    dt_h = np.diff(t) / 3600
    pair = (w[:-1] + w[1:]) / 2
    ok = ~np.isnan(pair) & (dt_h > 0)
    if not ok.any() or dt_h[ok].sum() < 0.8 * dt_h.sum():
        return np.nan
    return float((pair[ok] * dt_h[ok]).sum() * dt_h.sum() / dt_h[ok].sum())


def sessions_table(b: pd.DataFrame, c: pd.DataFrame) -> pd.DataFrame:
    """One row per discharge session of 10+ minutes."""
    if b.empty or "percent" not in b:
        return pd.DataFrame()
    cpu_ts = c["timestamp"].to_numpy() if not c.empty else None
    rows = []
    for g in R.battery_runs(b, "Discharging"):
        if len(g) < 2:
            continue
        start, end = g["timestamp"].iloc[0], g["timestamp"].iloc[-1]
        if end - start < R.MIN_SESSION:
            continue
        p = g["percent"].dropna()
        if len(p) < 2 or p.iloc[0] - p.iloc[-1] <= 0:
            continue
        drop = float(p.iloc[0] - p.iloc[-1])
        hours = (end - start).total_seconds() / 3600

        # Energy actually drawn: watts integrated over time (independent of the
        # gauge's own capacity estimate, so it separates wear from workload).
        wh = _energy_wh(g)

        # Capacity = energy drawn per percent drained. Readings below 5% are the
        # least reliable part of the discharge curve (and a battery can sit at
        # its floor while power keeps adding up), so only the part above 5% counts.
        capacity = np.nan
        core = g[g["percent"] >= 5]
        if len(core) >= 2:
            core_drop = float(core["percent"].iloc[0] - core["percent"].iloc[-1])
            core_wh = _energy_wh(core)
            if core_drop >= CAPACITY_MIN_DROP and not np.isnan(core_wh):
                capacity = core_wh / core_drop * 100

        avg_temp = avg_usage = np.nan
        if cpu_ts is not None:
            lo = np.searchsorted(cpu_ts, np.datetime64(start))
            hi = np.searchsorted(cpu_ts, np.datetime64(end), side="right")
            window = c.iloc[lo:hi]
            if len(window):
                avg_temp = _col(window, "temp_c").mean()
                avg_usage = _col(window, "usage_pct").mean()

        rows.append({
            "start": start,
            "end": end,
            "minutes": round((end - start).total_seconds() / 60),
            "pct_start": p.iloc[0],
            "pct_end": p.iloc[-1],
            "pct_per_hour": drop / hours,
            "avg_w": g["power_w"].mean() if "power_w" in g else np.nan,
            "wh_used": wh,
            "capacity_wh": capacity,
            "avg_temp": avg_temp,
            "avg_usage": avg_usage,
        })
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).set_index("start")


def compute_rollups(data: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    b, c, m, d = (data[k] for k in MONITORS)
    daily = pd.concat([battery_daily(b), cpu_daily(c), memory_daily(m), disk_daily(d)], axis=1)
    if "hours_logged" not in daily or daily["hours_logged"].isna().all():
        # No battery log (desktop): measure coverage from whichever log exists.
        for df in (c, m, d):
            if not df.empty:
                daily["hours_logged"] = _intervals(df).groupby(df["timestamp"].dt.normalize()).sum()
                break
    daily.index.name = "date"
    return {"daily": daily, "hourly": hourly_table(c, b), "sessions": sessions_table(b, c)}


# ------------------------------------------------------ reading / writing


def read_rollup(path: Path, index_name: str) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    try:
        df = pd.read_csv(path, index_col=0, parse_dates=[0])
    except (pd.errors.EmptyDataError, ValueError, OSError):
        return pd.DataFrame()
    df.index.name = index_name
    if "end" in df:
        df["end"] = pd.to_datetime(df["end"], errors="coerce")
    return df


def rounded(df: pd.DataFrame) -> pd.DataFrame:
    """Numbers as stored on disk (3 decimals), so results don't depend on whether
    a row came from a fresh calculation or from an earlier run's file."""
    df = df.copy()
    numeric = df.select_dtypes("number").columns
    df[numeric] = df[numeric].round(3)
    return df


def write_rollup(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    rounded(df).to_csv(tmp)
    os.replace(tmp, path)  # never leave a half-written file behind


def covered_days(data: dict[str, pd.DataFrame]) -> pd.DatetimeIndex:
    """Every calendar day that still has raw log rows."""
    days = [df["timestamp"].dt.normalize().unique() for df in data.values() if not df.empty]
    return pd.DatetimeIndex(np.unique(np.concatenate(days))) if days else pd.DatetimeIndex([])


def merge_rollup(old: pd.DataFrame, new: pd.DataFrame, covered: pd.DatetimeIndex) -> pd.DataFrame:
    """Days that still have raw logs are taken wholesale from `new`; rollup rows for
    days whose raw logs are gone (deleted or archived away) are kept from `old`."""
    if old.empty:
        return new
    keep = old[~old.index.normalize().isin(covered)]
    if keep.empty:
        return new
    return pd.concat([keep, new]).sort_index() if not new.empty else keep.sort_index()


# ---------------------------------------------------------------- analysis


def compare(s: pd.Series, days: int = 7, min_span: int = 14):
    """(median of the most recent `days`, median of the first `days`) of a dated series.

    The second is None until the data spans at least `min_span` days."""
    s = s.dropna()
    if s.empty:
        return None, None
    recent = float(s[s.index > s.index.max() - pd.Timedelta(days=days)].median())
    first = None
    if (s.index.max() - s.index.min()).days >= min_span:
        first = float(s[s.index < s.index.min() + pd.Timedelta(days=days)].median())
    return recent, first


def theil_sen(x, y, max_points: int = 500):
    """Robust straight-line fit: the median of all pairwise slopes.

    One odd reading (a gauge glitch, a one-off hot day) barely moves it."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    ok = ~np.isnan(x) & ~np.isnan(y)
    x, y = x[ok][-max_points:], y[ok][-max_points:]
    if len(x) < 2:
        return None
    i, j = np.triu_indices(len(x), 1)
    dx = x[j] - x[i]
    keep = dx != 0
    if not keep.any():
        return None
    slope = float(np.median((y[j] - y[i])[keep] / dx[keep]))
    return slope, float(np.median(y - slope * x))


def trend(s: pd.Series, min_span: int = 28, min_points: int = 10, last_days: int | None = 365):
    """Straight-line trend of a dated series, or None if there isn't enough data."""
    s = s.dropna()
    if last_days:
        s = s[s.index > s.index.max() - pd.Timedelta(days=last_days)]
    if len(s) < min_points or (s.index.max() - s.index.min()).days < min_span:
        return None
    x = np.asarray((s.index - s.index.min()).days, dtype=float)
    fit = theil_sen(x, s.to_numpy(dtype=float))
    if fit is None:
        return None
    slope, intercept = fit
    return {"slope": slope, "intercept": intercept, "origin": s.index.min(),
            "x_last": float(x[-1]), "last": s.index.max(), "now": intercept + slope * float(x[-1])}


def date_reaching(tr: dict, target: float):
    """When the trend line reaches `target` (falling), or None if not within 10 years."""
    if tr["slope"] >= 0 or tr["now"] <= target:
        return None
    days = (target - tr["now"]) / tr["slope"]
    return tr["last"] + pd.Timedelta(days=days) if days <= 3650 else None


def _num(v, digits: int, unit: str) -> str:
    return "-" if v is None or pd.isna(v) else f"{v:.{digits}f}{unit}"


def row(label: str, recent, first=None, unit: str = "", digits: int = 1, slope30=None,
        slope_unit: str = "", note: str = "") -> None:
    parts = [f"  {label:<27}{_num(recent, digits, unit):>11}"]
    parts.append(f"   first week {_num(first, digits, unit):>9}" if first is not None else " " * 23)
    if slope30 is not None:
        parts.append(f"   {slope30:+.{digits}f}{slope_unit} per 30 days")
    if note:
        parts.append(f"   {note}")
    print("".join(parts).rstrip())


def recent_mean(s: pd.Series, days: int = 7):
    s = s.dropna()
    s = s[s.index > s.index.max() - pd.Timedelta(days=days)] if len(s) else s
    return float(s.mean()) if len(s) else None


def print_summary(daily: pd.DataFrame, sessions: pd.DataFrame, hourly: pd.DataFrame) -> None:
    first_day, last_day = daily.index.min(), daily.index.max()
    span = (last_day - first_day).days + 1
    with_logs = int((daily.get("hours_logged", pd.Series(dtype=float)).fillna(0) > 0).sum()) or len(daily)
    print(f"\n== Long-term trends: {first_day:%d %b %Y} to {last_day:%d %b %Y} "
          f"({span} day{'s' if span != 1 else ''}, logs on {with_logs}) ==")
    print("  'now' is the median of the last 7 days; slopes are straight-line fits.")
    if span < 14:
        print(f"  Only {span} day{'s' if span != 1 else ''} of data so far. Comparisons and forecasts "
              "need 2 to 4 weeks of regular logging; treat these as early readings.")

    def have(col: str) -> bool:
        return col in daily and daily[col].notna().any()

    def slope30(col: str, **kw):
        tr = trend(daily[col], **kw)
        return (tr["slope"] * 30, tr) if tr else (None, None)

    if have("health_pct") or not sessions.empty or have("hours_on_battery"):
        print("\nBattery")
    if have("health_pct"):
        now, first = compare(daily["health_pct"])
        s30, tr = slope30("health_pct")
        notes = []
        if tr:
            for target in (50, 40):
                when = date_reaching(tr, target)
                if when is not None:
                    notes.append(f"{target}% around {when:%b %Y}")
        row("Health (near full charge)", now, first, "%", 1, s30, " pts",
            ("rough: " + ", ".join(notes)) if notes else
            ("no downward trend yet" if tr else "forecast needs 4+ weeks"))
    if not sessions.empty and "capacity_wh" in sessions and sessions["capacity_wh"].notna().any():
        cap = sessions["capacity_wh"]
        now, first = compare(cap, days=14, min_span=21)
        n = int(cap.notna().sum())
        row("Measured capacity", now, first, " Wh", 1,
            note=f"= {now / 10:.1f} h at a steady 10 W  "
                 f"({n} session{'s' if n != 1 else ''} of {CAPACITY_MIN_DROP:.0f}+ points)")
    if have("hours_on_battery"):
        on, plugged = recent_mean(daily["hours_on_battery"]), recent_mean(daily["hours_plugged"])
        print(f"  {'On battery / plugged in':<27}{_num(on, 1, '') + ' / ' + _num(plugged, 1, ' h'):>11}   per day (last 7 days)")
    if not sessions.empty:
        s30d = sessions[sessions.index > sessions.index.max() - pd.Timedelta(days=30)]
        print(f"  {'Drain rate (sessions)':<27}{_num(s30d['pct_per_hour'].median(), 1, ' %/h'):>11}"
              f"   median of {len(s30d)} session{'s' if len(s30d) != 1 else ''} in the last 30 days, "
              f"worst {_num(s30d['pct_per_hour'].max(), 1, ' %/h')}")

    if have("temp_p95"):
        print("\nCooling")
        now, first = compare(daily["temp_p95"])
        s30, _ = slope30("temp_p95")
        row("CPU temp, 95th percentile", now, first, " °C", 1, s30, " °C")
        if have("temp_mid_load"):
            now, first = compare(daily["temp_mid_load"])
            s30, _ = slope30("temp_mid_load")
            row(f"CPU temp at {MID_LOAD[0]:.0f}-{MID_LOAD[1]:.0f}% load", now, first, " °C", 1, s30, " °C",
                "same load, so a rise here points at cooling (dust, paste)")
        if have("hot_pct"):
            now, first = compare(daily["hot_pct"])
            row(f"Time above {HOT_C:.0f} °C", now, first, "%", 1)

    if have("mem_used_avg"):
        print("\nMemory")
        now, first = compare(daily["mem_used_avg"])
        row("RAM used (average)", now, first, "%", 1)
        last30 = daily[daily.index > last_day - pd.Timedelta(days=30)]
        print(f"  {'Peaks, last 30 days':<27}RAM {_num(last30['mem_used_max'].max(), 1, '%')}, "
              f"swap {_num(last30['swap_max_mb'].max(), 0, ' MB')}")

    if have("disk_free_gb"):
        print("\nDisk")
        free = daily["disk_free_gb"].dropna()
        tr = trend(free, min_span=7, min_points=5, last_days=60)
        note = ""
        if tr is not None:
            if tr["slope"] < -0.01:
                days_left = free.iloc[-1] / -tr["slope"]
                note = (f"shrinking {-tr['slope']:.2f} GB/day, full in ~{days_left:,.0f} days"
                        + (f" (~{days_left / 365:.1f} years)" if days_left > 365 else "")
                        if days_left < 3650 else f"shrinking {-tr['slope']:.2f} GB/day (not full within 10 years)")
            else:
                note = "stable (not shrinking)"
        else:
            note = "forecast needs a week of data"
        print(f"  {'Free space':<27}{_num(free.iloc[-1], 1, ' GB'):>11}   {note}")

    print("\nUsage")
    if have("hours_logged"):
        print(f"  {'Logged per day':<27}{_num(recent_mean(daily['hours_logged']), 1, ' h'):>11}   (last 7 days)")
    if not hourly.empty and "usage_avg" in hourly and hourly["usage_avg"].notna().any():
        cells = hourly["usage_avg"].dropna().groupby([hourly["usage_avg"].dropna().index.dayofweek,
                                                      hourly["usage_avg"].dropna().index.hour])
        table = cells.mean()[cells.count() >= 3]  # a slot needs 3+ observed hours to count
        if not table.empty:
            (wd, hr), val = table.idxmax(), table.max()
            print(f"  {'Busiest slot':<27}{WEEKDAYS[wd] + f' {hr:02d}:00':>11}   average CPU usage {val:.0f}%")


# ------------------------------------------------------------------ graphs


def _style(ax, t: dict, title: str, unit: str) -> None:
    ax.set_facecolor(t["surface"])
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(t["axis"])
    ax.grid(axis="y", color=t["grid"], linewidth=0.6, linestyle="-")
    ax.set_axisbelow(True)
    ax.tick_params(axis="y", length=0, labelsize=8, labelcolor=t["muted"])
    ax.tick_params(axis="x", length=3, color=t["axis"], labelsize=8, labelcolor=t["muted"])
    ax.set_title(title, loc="left", fontsize=10, color=t["ink"], pad=6)
    ax.set_ylabel(unit, rotation=0, ha="right", va="center", fontsize=8, color=t["muted"], labelpad=8)


def _gapped(s: pd.Series, max_gap_days: float) -> pd.Series:
    """Drop NaNs but break the line wherever data is missing for a long stretch."""
    s = s.dropna().sort_index()
    if len(s) < 2:
        return s
    gap = s.index.to_series().diff() > pd.Timedelta(days=max_gap_days)
    if not gap.any():
        return s
    filler = pd.Series(np.nan, index=s.index[gap] - pd.Timedelta(hours=1))
    return pd.concat([s, filler]).sort_index()


def _legend(ax, t: dict) -> None:
    handles, _ = ax.get_legend_handles_labels()
    if len(handles) > 1:
        ax.legend(frameon=False, fontsize=8, labelcolor=t["ink2"], loc="upper right", ncols=len(handles))


def plot_trends(daily: pd.DataFrame, sessions: pd.DataFrame, theme: str, out: Path, show: bool):
    import matplotlib

    if not show:
        matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    t = R.THEMES[theme]
    dots = 0.4 if theme == "light" else 0.7  # faint daily points need more opacity on dark

    def have(col: str) -> bool:
        return col in daily and daily[col].notna().sum() > 0

    panels = []  # (title, unit, draw function)

    if have("health_pct"):
        def health(ax):
            s = daily["health_pct"].dropna()
            ax.scatter(s.index, s.values, s=22, color=t["s1"], alpha=dots, edgecolors="none",
                       label="Daily reading")
            roll = _gapped(s.rolling("7D", min_periods=1).median(), 5)
            ax.plot(roll.index, roll.values, color=t["s1"], linewidth=1.8, label="7-day median")
            ax.margins(y=0.35)
        panels.append(("Battery health (read near full charge)", "% of design", health))

    if not sessions.empty and sessions["capacity_wh"].notna().any():
        def capacity(ax):
            s = sessions["capacity_wh"].dropna()
            ax.scatter(s.index, s.values, s=22, color=t["s1"], alpha=dots, edgecolors="none",
                       label="One discharge session")
            roll = _gapped(s.rolling("14D", min_periods=1).median(), 14)
            ax.plot(roll.index, roll.values, color=t["s1"], linewidth=1.8, label="14-day median")
            ax.margins(y=0.35)
        panels.append((f"Measured battery capacity (sessions that drained {CAPACITY_MIN_DROP:.0f}+ points)",
                       "Wh", capacity))

    if have("temp_p95"):
        def temp(ax):
            series = [("temp_p95", t["s1"], "95th percentile"),
                      ("temp_mid_load", t["s2"], f"At {MID_LOAD[0]:.0f}-{MID_LOAD[1]:.0f}% CPU load")]
            for col, color, label in series:
                if not have(col):
                    continue
                s = daily[col].dropna()
                ax.scatter(s.index, s.values, s=14, color=color, alpha=dots, edgecolors="none")
                roll = _gapped(s.rolling("7D", min_periods=1).median(), 5)
                ax.plot(roll.index, roll.values, color=color, linewidth=1.8, label=f"{label} (7-day median)")
            ax.margins(y=0.35)
        panels.append(("CPU temperature", "°C", temp))

    if have("hot_pct"):
        def hot(ax):
            s = daily["hot_pct"].dropna()
            ax.scatter(s.index, s.values, s=14, color=t["s1"], alpha=dots, edgecolors="none",
                       label="Daily")
            roll = _gapped(s.rolling("7D", min_periods=1).mean(), 5)
            ax.plot(roll.index, roll.values, color=t["s1"], linewidth=1.8, label="7-day average")
            ax.set_ylim(0, max(1.0, float(s.max()) * 1.3))
        panels.append((f"Time spent above {HOT_C:.0f} °C", "% of day", hot))

    if have("hours_on_battery") and have("hours_plugged"):
        def hours(ax):
            idx = daily.index
            ax.bar(idx, daily["hours_plugged"].fillna(0), width=0.8, color=t["s1"],
                   edgecolor=t["surface"], linewidth=0.8, label="Plugged in")
            ax.bar(idx, daily["hours_on_battery"].fillna(0), width=0.8, color=t["s2"],
                   bottom=daily["hours_plugged"].fillna(0), edgecolor=t["surface"], linewidth=0.8,
                   label="On battery")
            total = (daily["hours_plugged"].fillna(0) + daily["hours_on_battery"].fillna(0)).max()
            ax.set_ylim(0, max(1.0, float(total) * 1.3))  # headroom for the legend
        panels.append(("Hours logged per day", "hours", hours))

    if have("disk_free_gb"):
        def disk(ax):
            s = _gapped(daily["disk_free_gb"], 4)
            ax.plot(s.index, s.values, color=t["s1"], linewidth=1.6)
            ax.margins(y=0.3)
        panels.append(("Free disk space", "GB", disk))

    if have("mem_used_avg"):
        def mem(ax):
            s = _gapped(daily["mem_used_avg"], 4)
            ax.plot(s.index, s.values, color=t["s1"], linewidth=1.6, label="Average")
            if have("mem_used_max"):
                p = _gapped(daily["mem_used_max"], 4)
                ax.plot(p.index, p.values, color=t["s2"], linewidth=1.6, label="Daily peak")
            ax.margins(y=0.35)
        panels.append(("RAM used", "%", mem))

    if not panels:
        print("\nNothing to plot yet.")
        return None

    fig = plt.figure(figsize=(11, 1.95 * len(panels) + 0.9), facecolor=t["surface"], layout="constrained")
    axes = fig.subplots(len(panels), 1, sharex=True, squeeze=False)[:, 0]
    x0, x1 = daily.index.min(), daily.index.max()
    fig.suptitle(f"Laptop trends  ·  {x0:%d %b %Y} to {x1:%d %b %Y}", x=0.01, ha="left",
                 fontsize=12, color=t["ink"])
    for ax, (title, unit, draw) in zip(axes, panels):
        _style(ax, t, title, unit)
        draw(ax)
        _legend(ax, t)
    axes[-1].set_xlim(x0 - pd.Timedelta(days=0.6), x1 + pd.Timedelta(days=0.6))
    locator = mdates.AutoDateLocator(minticks=4, maxticks=10)
    axes[-1].xaxis.set_major_locator(locator)
    axes[-1].xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))

    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=150, facecolor=t["surface"])
    if show:
        plt.show()
    plt.close(fig)
    return out


def plot_heatmaps(hourly: pd.DataFrame, theme: str, out: Path, show: bool):
    import matplotlib

    if not show:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap

    t = R.THEMES[theme]
    # One hue, light to dark (dark theme: low values sit near the surface).
    ramp = (["#cde2fb", "#9ec5f4", "#6da7ec", "#3987e5", "#256abf", "#184f95", "#0d366b"] if theme == "light"
            else ["#184f95", "#256abf", "#3987e5", "#6da7ec", "#9ec5f4", "#cde2fb"])
    cmap = LinearSegmentedColormap.from_list("seq", ramp).with_extremes(bad=t["grid"])

    specs = [("usage_avg", "When the CPU is busy (average usage)", "%"),
             ("batt_power_w", "When you run on battery (average power draw)", "W")]
    specs = [s for s in specs if s[0] in hourly and hourly[s[0]].notna().any()]
    if not specs:
        return None

    fig = plt.figure(figsize=(11, 3.3 * len(specs) + 0.6), facecolor=t["surface"], layout="constrained")
    axes = fig.subplots(len(specs), 1, squeeze=False)[:, 0]
    fig.suptitle("Laptop usage by weekday and hour  ·  grey = nothing logged", x=0.01, ha="left",
                 fontsize=12, color=t["ink"])
    for ax, (col, title, unit) in zip(axes, specs):
        grid = (hourly[col].groupby([hourly.index.dayofweek, hourly.index.hour]).mean()
                .unstack().reindex(index=range(7), columns=range(24)))
        mesh = ax.pcolormesh(np.arange(25), np.arange(8), np.ma.masked_invalid(grid.to_numpy()), cmap=cmap,
                             edgecolors=t["surface"], linewidth=0.8)
        ax.set_facecolor(t["surface"])
        ax.invert_yaxis()
        ax.set_yticks(np.arange(7) + 0.5, WEEKDAYS)
        ax.set_xticks(np.arange(0, 24, 3) + 0.5, [f"{h:02d}:00" for h in range(0, 24, 3)])
        ax.tick_params(length=0, labelsize=8, labelcolor=t["muted"])
        for side in ax.spines.values():
            side.set_visible(False)
        ax.set_title(title, loc="left", fontsize=10, color=t["ink"], pad=6)
        cbar = fig.colorbar(mesh, ax=ax, pad=0.01, fraction=0.03)
        cbar.set_label(unit, color=t["muted"], fontsize=8)
        cbar.ax.tick_params(labelsize=8, labelcolor=t["muted"], length=0)
        cbar.outline.set_visible(False)

    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=150, facecolor=t["surface"])
    if show:
        plt.show()
    plt.close(fig)
    return out


# -------------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description="Long-term trends from the monitor logs.")
    ap.add_argument("--log-dir", type=Path, default=Path(os.environ.get("SCS_LOG_DIR", ROOT / "logs")),
                    help="folder containing battery/ cpu/ memory/ disk/ (default: ./logs)")
    ap.add_argument("--days", type=int, help="only graph the last N days (default: everything)")
    ap.add_argument("--out", type=Path, help="folder for the graphs (default: ./reports)")
    ap.add_argument("--show", action="store_true", help="also open the graphs in a window")
    ap.add_argument("--no-plot", action="store_true", help="print numbers only")
    ap.add_argument("--rebuild", action="store_true",
                    help="discard logs/rollup/ and rebuild it from the raw logs")
    ap.add_argument("--theme", choices=R.THEMES, default="light")
    args = ap.parse_args()

    rollup_dir = args.log_dir / "rollup"
    names = {"daily": "date", "hourly": "hour_start", "sessions": "start"}
    old = {k: pd.DataFrame() if args.rebuild else read_rollup(rollup_dir / f"{k}.csv", idx)
           for k, idx in names.items()}

    data = {m: R.load(m, args.log_dir, None) for m in MONITORS}
    if any(not df.empty for df in data.values()):
        new = compute_rollups(data)
        covered = covered_days(data)
        merged = {k: rounded(merge_rollup(old[k], new[k], covered)) for k in names}
        for k, df in merged.items():
            if not df.empty:
                write_rollup(rollup_dir / f"{k}.csv", df)
    else:
        merged = old

    daily, hourly, sessions = merged["daily"], merged["hourly"], merged["sessions"]
    if daily.empty:
        print(f"No log data found in {args.log_dir}.")
        print("Start the monitors with ./startup.sh, let them run for a few weeks, and try again.")
        return 1

    daily = daily.sort_index()
    print_summary(daily, sessions, hourly)
    print(f"\nRollups saved in {rollup_dir}/")

    if args.no_plot:
        return 0
    if len(daily) < 2:
        print("Graphs need at least 2 days of data; skipping them for now.")
        return 0

    plot_daily = daily if not args.days else daily[daily.index > daily.index.max() - pd.Timedelta(days=args.days)]
    plot_sessions = sessions if sessions.empty or not args.days else \
        sessions[sessions.index > daily.index.max() - pd.Timedelta(days=args.days)]
    out_dir = args.out or ROOT / "reports"
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    try:
        saved = [plot_trends(plot_daily, plot_sessions, args.theme, out_dir / f"trends_{stamp}.png", args.show)]
        if not hourly.empty:
            saved.append(plot_heatmaps(hourly, args.theme, out_dir / f"usage_{stamp}.png", args.show))
    except ImportError:
        print("\nmatplotlib is not installed, so no graphs were drawn.")
        print("Run: pip install -r analyze/requirements.txt")
        return 0
    for p in saved:
        if p:
            print(f"Graph saved to {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

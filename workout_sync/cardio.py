"""Polar-compatible Cardio Load (TRIMP), Strain, Tolerance and Status."""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .model import Sample

BANISTER_PARAMS: dict[str, tuple[float, float]] = {
    "male": (0.64, 1.92),
    "female": (0.86, 1.67),
}

UI_STATUS: dict[str, str] = {
    "DETRAINING": "Detraining",
    "RECOVERY_AFTER_OVERREACHING": "Detraining",
    "MAINTAINING": "Maintaining",
    "PRODUCTIVE": "Productive",
    "PRODUCTIVE_DROPPED_FROM_OVERREACHING": "Productive",
    "PRODUCTIVE_ALMOST_OVERREACHING": "Productive",
    "OVERREACHING": "Overreaching",
}


def normalize_sex(sex: str) -> str:
    return "female" if (sex or "").strip().lower() in ("f", "female", "woman") else "male"


def hr_histogram(samples: list[Sample], max_gap: int = 5) -> dict[str, int]:
    """Compress 1s-style HR samples into {bpm_str: seconds} without interpolating nulls."""
    counts: Counter[str] = Counter()
    prev_t: int | None = None
    for s in samples:
        dt = 1 if prev_t is None else s.t - prev_t
        prev_t = s.t
        if s.hr is None or s.hr <= 0:
            continue
        if dt <= 0 or dt > max_gap:
            dt = 1
        counts[str(int(round(s.hr)))] += dt
    return dict(counts)


def cardio_load_from_hist(hist: dict[str, int] | None, hr_rest: int, hr_max: int,
                          sex: str = "male") -> float:
    """Compute Banister TRIMP from a compressed HR histogram."""
    if not hist or hr_max <= hr_rest:
        return 0.0
    a, b = BANISTER_PARAMS[normalize_sex(sex)]
    span = float(hr_max - hr_rest)
    total = 0.0
    for hr_str, sec in hist.items():
        if sec <= 0:
            continue
        hrr = (int(hr_str) - hr_rest) / span
        if hrr > 0.0:
            total += (sec / 60.0) * hrr * a * math.exp(b * hrr)
    return total


def cardio_load(samples: list[Sample], hr_rest: int, hr_max: int, sex: str = "male") -> float:
    return cardio_load_from_hist(hr_histogram(samples), hr_rest, hr_max, sex)


def overreaching_threshold(strain: float, tolerance: float) -> float:
    """Polar's dynamic overreaching threshold when chronic baseline is low."""
    base = 4.0 + 0.05 * strain - 0.2 * tolerance
    if base <= 2.5:
        return max(1.3, base)
    df = base - 2.5
    return 2.5 + 0.625 * df + 0.175 * df * df


def hardness_limits(avg_90d: float) -> dict[str, float]:
    return {
        "very_low": 0.0,
        "low": 0.50 * avg_90d,
        "medium": 0.75 * avg_90d,
        "hard": 1.25 * avg_90d,
        "very_high": 2.00 * avg_90d,
    }


def hardness_label(load: float, avg_90d: float) -> str:
    if avg_90d <= 0.0 or load <= 0.0:
        return ""
    lim = hardness_limits(avg_90d)
    if load >= lim["very_high"]:
        return "VERY_HIGH"
    if load >= lim["hard"]:
        return "HIGH"
    if load >= lim["medium"]:
        return "MEDIUM"
    if load >= lim["low"]:
        return "LOW"
    return "VERY_LOW"


def local_date(start_date_iso: str, tz_name: str = "UTC") -> date:
    dt = datetime.fromisoformat(start_date_iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except ZoneInfoNotFoundError:
        tz = timezone.utc
    return dt.astimezone(tz).date()


@dataclass
class SessionLoad:
    strava_id: int
    local_date: date
    load: float
    has_hr: bool = True


@dataclass
class DailyLoad:
    date: date
    trimp: float
    strain: float
    tolerance: float
    ratio: float
    overreaching_threshold: float
    threshold_line: float
    status: str
    ui_status: str
    risk: str
    avg_90d_load: float
    hardness_limits: dict[str, float]

    def to_dict(self) -> dict:
        return {
            "date": self.date.isoformat(),
            "trimp": round(self.trimp, 2),
            "strain": round(self.strain, 2),
            "tolerance": round(self.tolerance, 2),
            "ratio": round(self.ratio, 4),
            "overreaching_threshold": (
                -1 if self.overreaching_threshold < 0 else round(self.overreaching_threshold, 4)
            ),
            "threshold_line": round(self.threshold_line, 4),
            "status": self.status,
            "ui_status": self.ui_status,
            "risk": self.risk,
            "avg_90d_load": round(self.avg_90d_load, 2),
            "hardness_limits": {k: round(v, 2) for k, v in self.hardness_limits.items()},
        }


def build_report(
    sessions: list[SessionLoad],
    *,
    today: date,
    window_days: int = 28,
    forecast_days: int = 0,
) -> tuple[list[DailyLoad], dict[int, tuple[float, str]]]:
    """Build daily Cardio Load series ending at `today` (+ optional rest forecast) and label each session."""
    by_day: dict[date, list[SessionLoad]] = {}
    for s in sessions:
        by_day.setdefault(s.local_date, []).append(s)

    min_start = today - timedelta(days=max(window_days - 1, 27))
    start = min([min_start, *by_day.keys()]) if by_day else min_start
    if start > today:
        start = today
    end = today + timedelta(days=max(0, forecast_days))
    n_days = (end - start).days + 1

    trimp_series: list[float] = []
    statuses: list[str] = []
    daily: list[DailyLoad] = []
    session_meta: dict[int, tuple[float, str]] = {}

    avg_90d = 0.0
    has_avg_90d = False

    for i in range(n_days):
        d = start + timedelta(days=i)
        day_sessions = by_day.get(d, [])
        day_trimp = sum(s.load for s in day_sessions)
        trimp_series.append(day_trimp)

        strain = sum(trimp_series[max(0, i - 6) : i + 1]) / 7.0
        tolerance = sum(trimp_series[max(0, i - 27) : i + 1]) / 28.0
        ratio = (strain / tolerance) if tolerance > 0.0 else 0.0
        thr_raw = overreaching_threshold(strain, tolerance)

        recent_or = any(statuses[k] == "OVERREACHING" for k in range(max(0, i - 14), i))

        if ratio < 0.8:
            if recent_or:
                status = "RECOVERY_AFTER_OVERREACHING"
                thr = -1.0
            else:
                status = "DETRAINING"
                thr = thr_raw
            risk = "VERY_LOW"
        elif ratio < 1.0:
            status = "MAINTAINING"
            thr = thr_raw
            risk = "LOW"
        elif ratio < thr_raw:
            thr = thr_raw
            risk = "LOW"
            if ratio <= 1.3:
                status = "PRODUCTIVE"
            elif ratio < 2.0:
                status = "PRODUCTIVE_DROPPED_FROM_OVERREACHING"
            else:
                status = "PRODUCTIVE_ALMOST_OVERREACHING"
        else:
            status = "OVERREACHING"
            thr = thr_raw
            risk = "HIGH" if strain >= 50.0 else "LOW"

        statuses.append(status)

        if i > 0:
            prev_day = d - timedelta(days=1)
            prev_loads = [s.load for s in by_day.get(prev_day, []) if s.load > 0.0]
            if prev_loads:
                win_start = d - timedelta(days=90)
                win_loads = [
                    s.load
                    for k in range((prev_day - win_start).days + 1)
                    for s in by_day.get(win_start + timedelta(days=k), [])
                    if s.load > 0.0
                ]
                if win_loads:
                    avg_90d = sum(win_loads) / len(win_loads)
                    has_avg_90d = True

        if not has_avg_90d:
            cur_loads = [s.load for s in day_sessions if s.load > 0.0]
            if cur_loads:
                avg_90d = sum(cur_loads) / len(cur_loads)
                has_avg_90d = True

        for s in day_sessions:
            if s.has_hr:
                session_meta[s.strava_id] = (s.load, hardness_label(s.load, avg_90d))

        daily.append(
            DailyLoad(
                date=d,
                trimp=day_trimp,
                strain=strain,
                tolerance=tolerance,
                ratio=ratio,
                overreaching_threshold=thr,
                threshold_line=thr_raw,
                status=status,
                ui_status=UI_STATUS[status],
                risk=risk,
                avg_90d_load=avg_90d,
                hardness_limits=hardness_limits(avg_90d),
            )
        )

    keep = max(1, window_days) + max(0, forecast_days)
    return daily[-keep:], session_meta

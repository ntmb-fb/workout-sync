import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from workout_sync import db as D
from workout_sync.app import create_app
from workout_sync.cardio import (
    SessionLoad,
    build_report,
    cardio_load,
    cardio_load_from_hist,
    hardness_label,
    hr_histogram,
    local_date,
    overreaching_threshold,
)
from workout_sync.config import Settings
from workout_sync.model import Sample
from workout_sync.sync import Syncer

from .conftest import strava_detail, strava_laps, strava_streams


def test_hr_histogram_skips_nulls_and_clamps_pause_gaps():
    samples = [
        Sample(t=0, hr=None),
        Sample(t=1, hr=None),
        Sample(t=2, hr=120),
        Sample(t=3, hr=120),
        Sample(t=63, hr=140),  # 60s pause gap -> clamped to 1s
        Sample(t=64, hr=140),
        Sample(t=65, hr=0),
    ]
    assert hr_histogram(samples) == {"120": 2, "140": 2}


def test_cardio_load_banister_male_and_female():
    # HR below rest contributes 0
    assert cardio_load([Sample(t=i, hr=50) for i in range(60)], hr_rest=58, hr_max=177) == 0.0
    assert cardio_load_from_hist({}, hr_rest=58, hr_max=177) == 0.0
    assert cardio_load_from_hist({"150": 600}, hr_rest=180, hr_max=177) == 0.0

    # Constant 130 bpm for 30 minutes (1800s), HR_rest=58, HR_max=177
    hrr = (130 - 58) / (177 - 58)
    expected_male = 30.0 * hrr * 0.64 * pow(2.718281828459045, 1.92 * hrr)
    samples = [Sample(t=i, hr=130) for i in range(1800)]
    assert cardio_load(samples, 58, 177, "male") == pytest.approx(expected_male, rel=1e-6)

    expected_female = 30.0 * hrr * 0.86 * pow(2.718281828459045, 1.67 * hrr)
    assert cardio_load(samples, 58, 177, "female") == pytest.approx(expected_female, rel=1e-6)


def test_overreaching_threshold_regimes():
    assert overreaching_threshold(30.0, 30.0) == 1.3  # base = -0.5 -> floored at 1.3
    assert overreaching_threshold(4.4739, 12.29850) == pytest.approx(1.763995, abs=1e-4)
    # base > 2.5 piecewise attenuation branch
    assert overreaching_threshold(0.0, 7.29980) == pytest.approx(2.52528, abs=5e-4)


def test_build_report_all_statuses_and_14_day_recovery_window():
    today = date(2026, 12, 3)
    # Build synthetic scenario:
    # - Days 0..27: moderate baseline (~20/day for 28 days -> tolerance=20)
    # - Day 28..34 (nov 1..nov 7): spike 50/day -> strain climbs high, OVERREACHING
    # - After day 34: zero TRIMP so ratio drops < 0.8 within a few days -> RECOVERY_AFTER_OVERREACHING
    #   for exactly 14 days after last OVERREACHING, transitioning to DETRAINING on day 15!
    start = date(2026, 10, 1)
    sessions = []
    sid = 1
    for i in range(28):
        sessions.append(SessionLoad(sid, start + timedelta(days=i), 20.0))
        sid += 1
    for i in range(28, 35):
        sessions.append(SessionLoad(sid, start + timedelta(days=i), 60.0))
        sid += 1

    daily, meta = build_report(sessions, today=start + timedelta(days=60), window_days=61)
    last_or_idx = max(i for i, d in enumerate(daily) if d.status == "OVERREACHING")
    # Day 14 after last OVERREACHING (when ratio < 0.8) -> RECOVERY_AFTER_OVERREACHING
    d14 = daily[last_or_idx + 14]
    d15 = daily[last_or_idx + 15]
    assert d14.ratio < 0.8 and d14.status == "RECOVERY_AFTER_OVERREACHING"
    assert d14.overreaching_threshold == -1.0
    assert d14.ui_status == "Detraining"
    assert d14.risk == "VERY_LOW"
    assert d15.ratio < 0.8 and d15.status == "DETRAINING"
    assert d15.overreaching_threshold >= 1.3
    assert len(meta) == sid - 1


def test_build_report_productive_substates_and_hardness():
    # Low 21-day baseline + sudden ramp to cover PRODUCTIVE / DROPPED / ALMOST_OVERREACHING
    d0 = date(2026, 10, 1)
    # 21 days at 11/day -> dynamic thr = 4 - 0.15*11 = 2.35
    sessions = [SessionLoad(i + 1, d0 + timedelta(days=i), 11.0) for i in range(21)]
    # Day 27 load=160 -> strain=22.86, tol=13.96, ratio=1.64 -> PRODUCTIVE_DROPPED_FROM_OVERREACHING
    sessions.append(SessionLoad(100, d0 + timedelta(days=27), 160.0))
    daily, meta = build_report(sessions, today=d0 + timedelta(days=28), window_days=29)
    statuses = {d.status for d in daily}
    assert "MAINTAINING" in statuses or "PRODUCTIVE" in statuses
    assert daily[-2].status == "PRODUCTIVE_DROPPED_FROM_OVERREACHING"
    assert daily[-2].ui_status == "Productive"
    assert meta[100][1] == hardness_label(160.0, daily[-2].avg_90d_load)

    # Very low baseline so thr ~2.76, push ratio to ~2.24 -> PRODUCTIVE_ALMOST_OVERREACHING
    sessions2 = [SessionLoad(i + 1, d0 + timedelta(days=i), 7.5) for i in range(21)]
    sessions2.append(SessionLoad(200, d0 + timedelta(days=27), 200.0))
    daily2, _ = build_report(sessions2, today=d0 + timedelta(days=27), window_days=28)
    assert 2.0 <= daily2[-1].ratio < daily2[-1].overreaching_threshold
    assert daily2[-1].status == "PRODUCTIVE_ALMOST_OVERREACHING"
    assert daily2[-1].ui_status == "Productive"


def test_build_report_forecast_decay_and_threshold_line():
    d0 = date(2026, 11, 1)
    # Regular baseline + spike on day 27 -> triggers OVERREACHING, then rest decay for 14 forecast days
    sessions = [SessionLoad(i + 1, d0 + timedelta(days=i), 20.0) for i in range(25)]
    sessions.append(SessionLoad(99, d0 + timedelta(days=27), 180.0))
    today = d0 + timedelta(days=27)
    daily, _ = build_report(sessions, today=today, window_days=28, forecast_days=14)
    assert len(daily) == 42
    history, forecast = daily[:-14], daily[-14:]
    assert history[-1].date == today
    assert forecast[0].date == today + timedelta(days=1)
    assert forecast[-1].date == today + timedelta(days=14)
    # 7 days after last workout (forecast[6]), strain drops to 0.0
    assert forecast[5].strain > 0.0
    assert forecast[6].strain == 0.0
    assert forecast[6].status == "RECOVERY_AFTER_OVERREACHING"
    assert forecast[6].overreaching_threshold == -1.0
    assert forecast[6].threshold_line >= 1.3


def test_local_date_timezone():
    assert local_date("2026-12-03T23:30:00Z", "Europe/Copenhagen") == date(2026, 12, 4)
    assert local_date("2026-12-03T23:30:00Z", "UTC") == date(2026, 12, 3)


def test_db_migrates_legacy_table_lacking_hr_hist(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE activities (
            strava_id INTEGER PRIMARY KEY,
            name TEXT, sport_type TEXT, start_date TEXT, device TEXT,
            skipped_reason TEXT,
            garmin_status TEXT, garmin_detail TEXT, garmin_attempts INTEGER NOT NULL DEFAULT 0,
            polar_status TEXT, polar_detail TEXT, polar_attempts INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
    """)
    conn.close()
    db = D.DB(db_path, "k" * 32)
    cols = {r["name"] for r in db._exec("PRAGMA table_info(activities)")}
    assert "hr_hist" in cols


class FakeStravaWithHR:
    connected = True

    def __init__(self, details):
        self.details = {d["id"]: d for d in details}
        self.hr_calls = []

    def list_activities(self, after, before=None):
        return [{"id": i} for i in self.details]

    def activity(self, aid):
        return self.details[aid]

    def workout(self, aid, detail=None):
        from workout_sync.strava import to_workout
        return to_workout(self.details[aid], strava_streams(), strava_laps())

    def hr_stream(self, aid):
        self.hr_calls.append(aid)
        return [Sample(t=i, hr=130) for i in range(600)]


def test_sync_stores_hr_for_matching_and_device_skipped_but_not_manual(settings):
    settings.hr_max = 177
    settings.hr_rest = 58
    db = D.DB(settings.data_dir / "t.db", settings.secret_key)
    db.set("sync_since", 0)
    recent_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    details = [
        strava_detail(1, start_date=recent_iso, device_name="WorkOutDoors"),
        strava_detail(2, start_date=recent_iso, device_name="Zwift"),  # skipped by DEVICE_FILTER
        strava_detail(3, start_date=recent_iso, manual=True),          # manual -> excluded
    ]
    st = FakeStravaWithHR(details)
    uploads = []
    syncer = Syncer(settings, db, st, {
        "garmin": lambda w, p: (uploads.append(w.id) or "done", ""),
        "polar": lambda w, p: ("done", ""),
    })
    syncer.run()
    assert uploads == [1]
    assert db.activity(2)["garmin_status"] == D.SKIPPED
    assert db.activity(1)["hr_hist"] is not None
    assert db.activity(2)["hr_hist"] is not None
    assert st.hr_calls == [2]  # 1 came free from workout(), 3 is manual
    assert db.activity(3)["hr_hist"] is None

    # cardio_only backfill records history without uploading
    st2 = FakeStravaWithHR([strava_detail(4, start_date=recent_iso, device_name="Zwift")])
    syncer2 = Syncer(settings, db, st2, {"garmin": lambda w, p: (uploads.append(w.id) or "done", "")})
    syncer2.run(cardio_only=True)
    assert uploads == [1]
    assert db.activity(4)["garmin_status"] == D.SKIPPED
    assert db.activity(4)["skipped_reason"] == "cardio load history"
    assert db.activity(4)["hr_hist"] is not None


def test_cardio_load_web_and_endpoint(settings):
    c = TestClient(create_app(settings, start_scheduler=False))
    # Disabled by default
    assert c.get("/cardio-load").status_code == 401
    r = c.get("/cardio-load?token=tok")
    assert r.status_code == 200 and r.json()["enabled"] is False

    # Enable HR settings and insert one workout today
    settings.hr_max = 177
    settings.hr_rest = 58
    settings.sex = "male"
    app = create_app(settings, start_scheduler=False)
    app.state.syncer.start_background = lambda *a, **kw: True
    c = TestClient(app)

    today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    app.state.db.add_activity(101, "Tempo Ride", "Ride", today_iso, "WorkOutDoors", ["garmin"], None)
    app.state.db.set_hr_hist(101, {"140": 1800})  # 30 min at 140 bpm

    r_tok = c.get("/cardio-load", headers={"X-Sync-Token": "tok"})
    assert r_tok.status_code == 200
    data = r_tok.json()
    assert data["enabled"] is True
    assert len(data["days"]) == 28
    assert len(data["forecast"]) == 14
    assert data["today"]["trimp"] > 0 and data["today"]["strain"] > 0
    assert "threshold_line" in data["today"]

    r_basic = c.get("/cardio-load?days=7&forecast=0", auth=("admin", "pw"))
    assert r_basic.status_code == 200 and len(r_basic.json()["days"]) == 7 and r_basic.json()["forecast"] == []

    html = c.get("/", auth=("admin", "pw")).text
    assert "Cardio Load" in html
    assert "cardio-status-chart" in html
    assert "cardio-load-chart" in html
    assert "cardio-data" in html
    assert 'data-days="180"' in html
    assert "<th>Load</th>" in html

    backfill = c.post("/cardio-load/backfill", auth=("admin", "pw"), follow_redirects=False)
    assert backfill.status_code == 303 and "90%20days" in backfill.headers["location"]

import logging

import pytest
from fastapi.testclient import TestClient

from workout_sync import config
from workout_sync.app import create_app
from workout_sync.config import FIELDS, Settings

AUTH = ("a", "pw")


@pytest.fixture(autouse=True)
def keep_log_level():
    level = logging.getLogger().level
    yield
    logging.getLogger().setLevel(level)


def boot(tmp_path, env=None, **kw):
    s = Settings(data_dir=tmp_path, admin_password="pw", secret_key=kw.pop("secret_key", "k" * 32))
    return s, TestClient(create_app(s, start_scheduler=False, env=env), follow_redirects=False)


def form(s, **changes):
    """What a browser sends for the current settings, with some fields changed."""
    d = {f.name: f.show(s) for f in FIELDS if f.kind not in ("bool", "password")}
    d |= {f.name: "on" for f in FIELDS if f.kind == "bool" and getattr(s, f.name)}
    d |= changes
    return {k: v for k, v in d.items() if v is not None}


def test_defaults(tmp_path):
    s, c = boot(tmp_path)
    assert s.timezone == "Europe/Copenhagen"
    assert len(s.sync_token) == 32  # generated
    assert boot(tmp_path)[0].sync_token == s.sync_token
    r = c.get("/settings", auth=AUTH)
    assert r.status_code == 200 and "Europe/Copenhagen" in r.text


def test_needs_login(tmp_path):
    _, c = boot(tmp_path)
    assert c.get("/settings").status_code == 401
    assert c.post("/settings", data={}).status_code == 401


def test_old_env_is_imported_once(tmp_path):
    env = {"TZ": "Europe/London", "SYNC_TIMES": "", "DEVICE_FILTER": "A, B", "POLAR_ENABLED": "false", "HR_MAX": "",
           "HR_REST": "55", "SYNC_TOKEN": "tok", "SMTP_PASSWORD": "hunter2", "SMTP_PORT": "abc",
           "PUBLIC_URL": "http://nas:8080/", "LOG_LEVEL": "warning", "SEX": "F"}
    boot(tmp_path, env)
    s, c = boot(tmp_path)  # variables removed from .env
    assert (s.timezone, s.sync_times, s.device_filter, s.polar_enabled) == ("Europe/London", [], ["A", "B"], False)
    assert (s.hr_max, s.hr_rest, s.sync_token, s.smtp_password) == (0, 55, "tok", "hunter2")
    assert s.smtp_port == 587  # invalid, ignored
    assert (s.public_url, s.log_level, s.sex) == ("http://nas:8080", "WARNING", "female")
    raw = (tmp_path / "workout-sync.db").read_bytes()
    assert b"hunter2" not in raw
    assert "hunter2" not in c.get("/settings", auth=AUTH).text

    c.post("/settings", data=form(s, timezone="Europe/Copenhagen", hr_rest=""), auth=AUTH)
    assert boot(tmp_path, env)[0].timezone == "Europe/Copenhagen"  # the saved value wins


def test_save_applies_now_and_after_restart(tmp_path):
    s = Settings(data_dir=tmp_path, admin_password="pw", secret_key="k" * 32)
    app = create_app(s)
    with TestClient(app, follow_redirects=False) as c:
        r = c.post("/settings", auth=AUTH, data=form(
            s, sync_times="18:30, 6:05", timezone="Asia/Tokyo", strava_client_id="42", strava_client_secret="sec",
            public_url="http://nas:8080/", garmin_enabled=None, hr_max="180", hr_rest="50", sync_token="new"))
        assert r.status_code == 303 and r.headers["location"].startswith("/settings?msg=")
        page = c.get("/", auth=AUTH).text
        assert "06:05, 18:30 (Asia/Tokyo) · next 20" in page
        loc = c.get("/strava/connect", auth=AUTH).headers["location"]
        assert "client_id=42" in loc and "nas%3A8080%2Fstrava%2Fcallback" in loc
        assert app.state.syncer.strava.client_secret == "sec"
        assert app.state.syncer.s.targets == ["polar"]
        assert c.get("/cardio-load?token=new").json()["enabled"] is True
    s2, _ = boot(tmp_path)
    assert (s2.sync_times, s2.timezone, s2.strava_client_secret) == (["06:05", "18:30"], "Asia/Tokyo", "sec")
    assert s2.garmin_enabled is False and s2.polar_enabled is True


def test_passwords_are_kept_unless_replaced_or_removed(tmp_path):
    s, c = boot(tmp_path, {"SMTP_PASSWORD": "one"})
    c.post("/settings", data=form(s, smtp_password=""), auth=AUTH)
    assert s.smtp_password == "one"
    c.post("/settings", data=form(s, smtp_password="two"), auth=AUTH)
    assert s.smtp_password == "two"
    c.post("/settings", data=form(s, clear_smtp_password="on"), auth=AUTH)
    assert s.smtp_password == "" == boot(tmp_path)[0].smtp_password


@pytest.mark.parametrize("field,value", [
    ("timezone", "Mars/Base"), ("timezone", ""), ("sync_times", "25:00"), ("sync_times", "noon"),
    ("public_url", ""), ("webhook_url", "sync.example.com"), ("max_attempts", "0"), ("smtp_port", "x"),
    ("hr_max", "180"), ("sex", "x"), ("log_level", "LOUD"), ("alert_to", "a@b.c\nBcc: d@e.f"),
])
def test_errors_save_nothing(tmp_path, field, value):
    s, c = boot(tmp_path)
    before = vars(s).copy()
    r = c.post("/settings", data=form(s, device_filter="typed", **{field: value}), auth=AUTH)
    assert r.status_code == 400 and "Nothing saved" in r.text and 'value="typed"' in r.text
    assert vars(s) == before


def test_empty_sync_token_makes_a_new_one(tmp_path):
    s, c = boot(tmp_path, {"SYNC_TOKEN": "old"})
    c.post("/settings", data=form(s, sync_token=""), auth=AUTH)
    assert len(s.sync_token) == 32


def test_other_websites_cannot_save(tmp_path):
    s, c = boot(tmp_path)
    for headers, code in (({"Origin": "http://evil.example"}, 403), ({"Origin": "http://testserver"}, 303),
                          ({"Origin": "https://x", "Sec-Fetch-Site": "same-origin"}, 303),
                          ({"Sec-Fetch-Site": "cross-site"}, 403), ({}, 303)):
        assert c.post("/settings", data=form(s), auth=AUTH, headers=headers).status_code == code, headers


def test_changed_webhook_is_registered(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr("workout_sync.app.threading.Thread", lambda target, **kw: started.append(target) or Dummy())
    s, c = boot(tmp_path)
    c.post("/settings", data=form(s, webhook_url="https://sync.example.com", strava_client_id="1"), auth=AUTH)
    assert [f.__name__ for f in started] == ["ensure_webhook"]
    c.post("/settings", data=form(s), auth=AUTH)  # unchanged
    assert len(started) == 1


class Dummy:
    def start(self):
        pass


def test_changed_secret_key_does_not_block_start(tmp_path):
    boot(tmp_path, {"SMTP_PASSWORD": "x", "TZ": "Asia/Tokyo"})
    s, _ = boot(tmp_path, secret_key="other")
    assert s.smtp_password == "" and s.sync_token and s.timezone == "Asia/Tokyo"


def test_every_setting_is_on_the_tab():
    docker = {"data_dir", "admin_password", "secret_key"}
    assert {f.name for f in config.FIELDS} | docker == set(Settings.__dataclass_fields__)

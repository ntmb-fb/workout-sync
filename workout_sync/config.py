"""Settings. A few come from Docker (see .env.example); the rest live in the
database and are edited on the Settings tab."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import available_timezones

if TYPE_CHECKING:
    from .db import DB

log = logging.getLogger(__name__)
STORED = "settings"
STORED_SECRET = "settings_secret"  # encrypted with SECRET_KEY


@dataclass
class Settings:
    # From Docker
    data_dir: Path = Path("/data")
    admin_password: str = ""
    secret_key: str = ""
    # From the Settings tab
    public_url: str = "http://localhost:8777"
    sync_token: str = ""
    strava_client_id: str = ""
    strava_client_secret: str = ""
    sync_times: list[str] = field(default_factory=lambda: ["06:00", "12:00", "18:00", "23:00"])
    timezone: str = "Europe/Copenhagen"
    device_filter: list[str] = field(default_factory=lambda: ["WorkOutDoors"])
    garmin_enabled: bool = True
    polar_enabled: bool = True
    garmin_spoof_device: bool = False
    garmin_spoof_product: int = 3113  # Forerunner 945
    max_attempts: int = 3
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    alert_to: str = ""
    webhook_url: str = ""  # public base URL Strava can reach; empty = no webhook
    hr_max: int = 0
    hr_rest: int = 0
    sex: str = "male"
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.environ.get
        return cls(data_dir=Path(e("DATA_DIR", "/data")), admin_password=e("ADMIN_PASSWORD", ""),
                   secret_key=e("SECRET_KEY", ""))

    def check(self) -> None:
        missing = [n for n, v in (("ADMIN_PASSWORD", self.admin_password),
                                  ("SECRET_KEY", self.secret_key)) if not v]
        if missing:
            raise SystemExit(f"Missing required settings: {', '.join(missing)}")

    @property
    def webhook_callback(self) -> str:
        return f"{self.webhook_url}/strava/webhook" if self.webhook_url else ""

    @property
    def webhook_verify_token(self) -> str:
        """Sent to Strava once; derived so it is not the same as the sync token."""
        return hashlib.sha256(f"strava-webhook:{self.secret_key}".encode()).hexdigest()[:32]

    @property
    def targets(self) -> list[str]:
        return [t for t, on in (("garmin", self.garmin_enabled), ("polar", self.polar_enabled)) if on]

    @property
    def cardio_enabled(self) -> bool:
        return self.hr_max > self.hr_rest > 0


# ---------------------------------------------------------------- parsing (raise ValueError with a message)

def _text(v: str) -> str:
    v = v.strip()
    if not v.isprintable():
        raise ValueError("Contains characters that are not allowed")
    return v


def _bool(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")


def _list(v: str) -> list[str]:
    return [x.strip() for x in _text(v).split(",") if x.strip()]


def _times(v: str) -> list[str]:
    out = set()
    for t in _list(v):
        m = re.fullmatch(r"([0-9]{1,2}):([0-9]{2})", t)
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            raise ValueError(f"'{t}' is not a time like 06:00")
        out.add(f"{int(m[1]):02d}:{m[2]}")
    return sorted(out)


def _url(v: str) -> str:
    v = _text(v).rstrip("/")
    if v and not re.match(r"https?://[^/\s]+", v):
        raise ValueError("Must start with http:// or https://")
    return v


def _timezone(v: str) -> str:
    v = v.strip()
    if v not in available_timezones():
        raise ValueError(f"Unknown time zone '{v}'")
    return v


def _int(lo: int, hi: int, zero_ok: bool = False) -> Callable[[str], int]:
    def parse(v: str) -> int:
        v = v.strip()
        if zero_ok and v in ("", "0"):
            return 0
        if not re.fullmatch(r"[0-9]{1,9}", v) or not lo <= int(v) <= hi:
            raise ValueError(f"Must be a number from {lo} to {hi}")
        return int(v)
    return parse


def _sex(v: str) -> str:
    return _choice(*_SEX)({"f": "female", "woman": "female", "m": "male", "man": "male"}.get(v.strip().lower(), v))


def _choice(*options: str) -> Callable[[str], str]:
    def parse(v: str) -> str:
        for o in options:
            if v.strip().lower() == o.lower():
                return o
        raise ValueError(f"Must be one of: {', '.join(options)}")
    return parse


# ---------------------------------------------------------------- what the Settings tab shows

@dataclass(frozen=True)
class Field:
    name: str  # attribute of Settings
    env: str  # old environment variable, imported once
    label: str
    parse: Callable[[str], Any] = _text
    help: str = ""
    kind: str = "text"  # text, password (never shown again), number, bool, select
    options: tuple[str, ...] = ()
    placeholder: str = ""
    required: bool = False
    secret: bool = False  # stored encrypted

    def show(self, s: Settings) -> str:
        """The value as form text."""
        v = getattr(s, self.name)
        if isinstance(v, list):
            return ", ".join(v)
        return "" if v == 0 else str(v)


_SEX = ("male", "female")
_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

SECTIONS: list[tuple[str, list[Field]]] = [
    ("Connection", [
        Field("public_url", "PUBLIC_URL", "Address of this page", _url, required=True,
              help="Strava sends you back here after login."),
        Field("strava_client_id", "STRAVA_CLIENT_ID", "Strava client ID",
              help="From strava.com/settings/api. If you switch to another Strava app, connect Strava again."),
        Field("strava_client_secret", "STRAVA_CLIENT_SECRET", "Strava client secret", kind="password", secret=True),
        Field("webhook_url", "WEBHOOK_URL", "Webhook address", _url, placeholder="https://sync.example.com",
              help="Public HTTPS address Strava can reach, to sync right after each upload. Empty = off."),
        Field("sync_token", "SYNC_TOKEN", "Sync token", secret=True,
              help="For the /sync URL. Clear it and save to get a new one."),
    ]),
    ("Schedule", [
        Field("timezone", "TZ", "Time zone", _timezone, required=True),
        Field("sync_times", "SYNC_TIMES", "Sync times", _times, placeholder="06:00, 18:00",
              help="Comma separated. Empty = only on demand."),
    ]),
    ("What to sync", [
        Field("device_filter", "DEVICE_FILTER", "Devices", _list,
              help="Only activities whose Strava device name contains one of these. Comma separated. Empty = all."),
        Field("max_attempts", "MAX_ATTEMPTS", "Automatic tries", _int(1, 100), kind="number", required=True,
              help="Per activity and service, before it needs a manual resend."),
        Field("garmin_enabled", "GARMIN_ENABLED", "Send to Garmin Connect", _bool, kind="bool"),
        Field("polar_enabled", "POLAR_ENABLED", "Send to Polar Flow", _bool, kind="bool"),
        Field("garmin_spoof_device", "GARMIN_SPOOF_DEVICE", "Label files as a Garmin watch", _bool, kind="bool",
              help="So Garmin calculates Training Effect, Load and Status."),
        Field("garmin_spoof_product", "GARMIN_SPOOF_PRODUCT", "Garmin product ID", _int(1, 65534), kind="number",
              required=True, help="Used with the Garmin watch label. 3113 = Forerunner 945."),
    ]),
    ("Cardio Load", [
        Field("hr_max", "HR_MAX", "Max heart rate", _int(60, 250, zero_ok=True), kind="number",
              help="Set both heart rates to turn Cardio Load on."),
        Field("hr_rest", "HR_REST", "Resting heart rate", _int(20, 150, zero_ok=True), kind="number"),
        Field("sex", "SEX", "Sex", _sex, kind="select", options=_SEX),
    ]),
    ("Failure emails", [
        Field("alert_to", "ALERT_TO", "Send to", help="Empty = no emails."),
        Field("smtp_host", "SMTP_HOST", "Mail server", placeholder="smtp.gmail.com"),
        Field("smtp_port", "SMTP_PORT", "Port", _int(1, 65535), kind="number", required=True),
        Field("smtp_user", "SMTP_USER", "User name"),
        Field("smtp_password", "SMTP_PASSWORD", "Password", kind="password", secret=True,
              help="Gmail needs an app password: myaccount.google.com/apppasswords"),
    ]),
    ("Advanced", [
        Field("log_level", "LOG_LEVEL", "Log detail", _choice(*_LEVELS), kind="select", options=_LEVELS),
    ]),
]
FIELDS = [f for _, fields in SECTIONS for f in fields]
# For these an empty variable means something; for the rest it means "not set"
_EMPTY_COUNTS = ("SYNC_TIMES", "DEVICE_FILTER")


# ---------------------------------------------------------------- storage

def load(s: Settings, db: DB, env: Mapping[str, str]) -> None:
    """Fill s from the database. Variables from older versions that are not in the
    database yet are copied into it, so they can be removed from .env afterwards."""
    stored = {**db.get(STORED, {}), **db.get_secret(STORED_SECRET, {})}
    new = {}
    for f in FIELDS:
        raw = env.get(f.env)
        if f.name in stored:
            setattr(s, f.name, stored[f.name])
        elif raw is not None and (raw.strip() or f.env in _EMPTY_COUNTS):
            try:
                new[f.name] = f.parse(raw)
            except ValueError as e:
                log.warning("Ignoring %s: %s", f.env, e)
    if not (s.sync_token or new.get("sync_token")):
        new["sync_token"] = secrets.token_hex(16)
    if new:
        save(s, db, new)


def save(s: Settings, db: DB, values: dict[str, Any]) -> None:
    """Store values and update s, which the rest of the app shares."""
    for key, secret, get, put in ((STORED, False, db.get, db.set),
                                  (STORED_SECRET, True, db.get_secret, db.set_secret)):
        part = {f.name: values[f.name] for f in FIELDS if f.secret == secret and f.name in values}
        if part:
            put(key, {**get(key, {}), **part})
    for name, v in values.items():
        setattr(s, name, v)


def parse_form(s: Settings, form: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Returns (values, errors by field name)."""
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for f in FIELDS:
        raw = str(form.get(f.name, ""))
        if f.kind == "bool":  # browsers leave out unchecked boxes
            values[f.name] = _bool(raw)
            continue
        if f.kind == "password" and not raw:  # never shown, so empty = keep
            if form.get(f"clear_{f.name}"):
                values[f.name] = ""
            continue
        if f.name not in form:
            continue
        try:
            values[f.name] = f.parse(raw)
            if f.required and not values[f.name]:
                raise ValueError("Required")
        except ValueError as e:
            errors[f.name] = str(e)
    if values.get("sync_token") == "":
        values["sync_token"] = secrets.token_hex(16)
    if "hr_max" not in errors and "hr_rest" not in errors:
        hi, lo = values.get("hr_max", s.hr_max), values.get("hr_rest", s.hr_rest)
        if bool(hi) != bool(lo):
            errors["hr_rest" if hi else "hr_max"] = "Set both heart rates, or neither"
        elif hi and hi <= lo:
            errors["hr_max"] = "Must be higher than the resting heart rate"
    return values, errors

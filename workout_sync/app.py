"""Web UI, /sync endpoint and the schedule."""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates

from . import __version__, config
from . import db as D
from .cardio import SessionLoad, build_report, cardio_load_from_hist, local_date
from .config import Settings
from .garmin import Garmin
from .model import Workout
from .polar import Polar
from .strava import Strava
from .sync import Syncer, utc_date

log = logging.getLogger(__name__)
POLAR_CREDS = "polar_credentials"
WEBHOOK_ID = "strava_webhook_id"
WEBHOOK_ERROR = "strava_webhook_error"


def _redirect(msg: str = "", path: str = "/") -> RedirectResponse:
    return RedirectResponse(path + (f"?msg={quote(msg)}" if msg else ""), status_code=303)


def _today_in_tz(tz_name: str) -> datetime:
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except ZoneInfoNotFoundError:
        tz = timezone.utc
    return datetime.now(tz)


def create_app(settings: Settings, *, strava: Strava | None = None, garmin: Garmin | None = None,
               start_scheduler: bool = True, env: Mapping[str, str] | None = None) -> FastAPI:
    """env: where to look for variables from older versions that now live on the Settings tab."""
    db = D.DB(settings.data_dir / "workout-sync.db", settings.secret_key)
    config.load(settings, db, env or {})
    strava = strava or Strava(db, "", "", "")  # apply_settings fills these in
    garmin = garmin or Garmin(settings.data_dir / "garmin")

    def upload_garmin(w: Workout, fit_path: Path):
        return garmin.upload(fit_path)

    def upload_polar(w: Workout, fit_path: Path):
        creds = db.get_secret(POLAR_CREDS)
        if not creds:
            raise RuntimeError("Polar is not connected")
        p = Polar()
        p.login(creds["email"], creds["password"])
        return p.upload(w)

    syncer = Syncer(settings, db, strava, {"garmin": upload_garmin, "polar": upload_polar})

    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    templates.env.globals["version"] = __version__
    basic = HTTPBasic(auto_error=False)

    def auth(creds: HTTPBasicCredentials | None = Depends(basic)):
        if creds and secrets.compare_digest(creds.password.encode(), settings.admin_password.encode()):
            return
        raise HTTPException(401, "Login required", headers={"WWW-Authenticate": 'Basic realm="workout-sync"'})

    def _check_token_or_basic(request: Request, token: str, creds: HTTPBasicCredentials | None) -> None:
        token = token or request.headers.get("X-Sync-Token", "")
        ok_token = bool(token) and secrets.compare_digest(token.encode(), settings.sync_token.encode())
        ok_basic = bool(creds) and secrets.compare_digest(creds.password.encode(), settings.admin_password.encode())
        if not (ok_token or ok_basic):
            raise HTTPException(401, "Bad or missing token")

    def _cardio_report(days: int = 28, forecast_days: int = 14) -> tuple[dict, dict[int, tuple[float, str]]]:
        if not settings.cardio_enabled:
            return {"enabled": False, "reason": "Set your max and resting heart rate in Settings to turn on Cardio Load."}, {}
        today = _today_in_tz(settings.timezone).date()
        since_iso = (today - timedelta(days=max(days, 28) + 100)).isoformat()
        sessions: list[SessionLoad] = []
        for row in db.activities_with_hr(since_iso=since_iso):
            hist = json.loads(row["hr_hist"])
            load = cardio_load_from_hist(hist, settings.hr_rest, settings.hr_max, settings.sex)
            sessions.append(SessionLoad(
                strava_id=row["strava_id"],
                local_date=local_date(row["start_date"], settings.timezone),
                load=load,
                has_hr=bool(hist),
            ))
        daily, session_meta = build_report(sessions, today=today, window_days=days, forecast_days=forecast_days)
        history = daily[:-forecast_days] if forecast_days > 0 else daily
        forecast = daily[-forecast_days:] if forecast_days > 0 else []
        day_dicts = [d.to_dict() for d in history]
        forecast_dicts = [d.to_dict() for d in forecast]
        payload = {
            "enabled": True,
            "settings": {"hr_max": settings.hr_max, "hr_rest": settings.hr_rest, "sex": settings.sex},
            "today": day_dicts[-1],
            "days": day_dicts,
            "forecast": forecast_dicts,
        }
        return payload, session_meta

    scheduler = BackgroundScheduler(timezone=settings.timezone)

    def apply_settings() -> None:
        """Pass the current settings on to the parts that keep their own copy."""
        logging.getLogger().setLevel(settings.log_level)
        strava.client_id = settings.strava_client_id
        strava.client_secret = settings.strava_client_secret
        strava.redirect_uri = f"{settings.public_url}/strava/callback"
        scheduler.remove_all_jobs()
        for t in settings.sync_times:
            hh, mm = t.split(":")
            scheduler.add_job(lambda: syncer.run("schedule"),
                              CronTrigger(hour=int(hh), minute=int(mm), timezone=settings.timezone))

    apply_settings()

    def fmt_ts(ts: float | None) -> str:
        return datetime.fromtimestamp(ts, ZoneInfo(settings.timezone)).strftime("%Y-%m-%d %H:%M") if ts else ""

    def ensure_webhook() -> str:
        """Make sure Strava pushes events to our callback URL. Returns a status message."""
        callback = settings.webhook_callback
        if not callback:
            return "Set the webhook address in Settings first"
        if not settings.strava_client_id:
            return "Set the Strava client ID and secret in Settings first"
        try:
            sub_id = None
            for sub in strava.list_subscriptions():
                if sub.get("callback_url") == callback:
                    sub_id = int(sub["id"])
                else:  # Strava allows one per app, so an old URL has to go
                    log.info("Removing Strava webhook %s for %s", sub.get("id"), sub.get("callback_url"))
                    strava.delete_subscription(int(sub["id"]))
            if sub_id is None:
                sub_id = strava.create_subscription(callback, settings.webhook_verify_token)
        except Exception as e:
            log.warning("Strava webhook setup failed: %s", e)
            db.set(WEBHOOK_ERROR, str(e)[:300])
            return f"Webhook setup failed: {e}"
        db.set(WEBHOOK_ID, sub_id)
        db.delete(WEBHOOK_ERROR)
        log.info("Strava webhook %s active for %s", sub_id, callback)
        return "Strava webhook active"

    def ensure_webhook_soon():
        time.sleep(3)  # Strava calls us back during setup, so the server must be up first
        ensure_webhook()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_scheduler:
            scheduler.start()
            if settings.webhook_url and settings.strava_client_id:
                threading.Thread(target=ensure_webhook_soon, daemon=True).start()
        yield
        if scheduler.running:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="workout-sync", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.db, app.state.syncer = db, syncer

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/sync")
    def sync(request: Request, token: str = "", creds: HTTPBasicCredentials | None = Depends(basic)):
        _check_token_or_basic(request, token, creds)
        started = syncer.start_background("url")
        if "text/html" in request.headers.get("accept", ""):
            return _redirect("Sync started" if started else "A sync is already running")
        return JSONResponse({"status": "started" if started else "busy"}, status_code=202 if started else 409)

    @app.get("/cardio-load")
    def cardio_load_json(request: Request, days: int = 28, forecast: int = 14, token: str = "",
                         creds: HTTPBasicCredentials | None = Depends(basic)):
        _check_token_or_basic(request, token, creds)
        days = max(1, min(days, 180))
        forecast = max(0, min(forecast, 28))
        payload, _ = _cardio_report(days=days, forecast_days=forecast)
        return payload

    @app.post("/cardio-load/backfill", dependencies=[Depends(auth)])
    def cardio_load_backfill():
        now = datetime.now(timezone.utc)
        rng = (now - timedelta(days=90), now)
        started = syncer.start_background("cardio-backfill", backfill=rng, cardio_only=True)
        return _redirect("Importing 90 days of HR history for Cardio Load" if started else "A sync is already running")

    @app.get("/", dependencies=[Depends(auth)])
    def index(request: Request, msg: str = ""):
        jobs = scheduler.get_jobs() if scheduler.running else []
        next_run = min((j.next_run_time for j in jobs if j.next_run_time), default=None)
        since = db.get("sync_since")
        cardio, session_loads = _cardio_report(days=28, forecast_days=14)
        return templates.TemplateResponse(request, "index.html", {
            "msg": msg, "s": settings, "rows": db.recent(100), "last": db.get("last_run"),
            "running": syncer.running, "next_run": next_run,
            "since": fmt_ts(since),
            "strava": strava, "garmin": garmin,
            "webhook_id": db.get(WEBHOOK_ID), "webhook_error": db.get(WEBHOOK_ERROR), "polar_email": (db.get_secret(POLAR_CREDS) or {}).get("email"),
            "fmt_ts": fmt_ts,
            "cardio": cardio, "session_loads": session_loads,
        })

    # ---- Settings

    def settings_page(request: Request, msg: str = "", form: Mapping | None = None, errors: dict | None = None):
        """form: what the user just typed, when it had errors."""
        def value(f: config.Field) -> str:
            return f.show(settings) if form is None else str(form.get(f.name, ""))

        def checked(f: config.Field) -> bool:
            return getattr(settings, f.name) if form is None else bool(form.get(f.name))

        return templates.TemplateResponse(request, "settings.html", {
            "msg": msg, "s": settings, "sections": config.SECTIONS, "errors": errors or {},
            "value": value, "checked": checked, "timezones": sorted(available_timezones()),
        }, status_code=400 if errors else 200)

    def same_site(request: Request) -> None:
        """Browsers send the saved login along with forms on other websites, so refuse those."""
        site, origin = request.headers.get("sec-fetch-site"), request.headers.get("origin")
        if site:
            ok = site in ("same-origin", "none")
        elif origin:  # plain http: browsers leave Sec-Fetch-Site out
            ok = urlsplit(origin).netloc in (request.headers.get("host"), request.headers.get("x-forwarded-host"),
                                             urlsplit(settings.public_url).netloc)
        else:
            ok = True  # not a browser
        if not ok:
            raise HTTPException(403, "Open the Settings tab and save from there")

    @app.get("/settings", dependencies=[Depends(auth)])
    def settings_get(request: Request, msg: str = ""):
        return settings_page(request, msg)

    @app.post("/settings", dependencies=[Depends(auth), Depends(same_site)])
    async def settings_save(request: Request):
        form = await request.form()
        values, errors = config.parse_form(settings, form)
        if errors:
            return settings_page(request, "Nothing saved yet. Please fix the fields marked in red.", form, errors)

        def webhook_inputs():
            return settings.webhook_url, settings.strava_client_id, settings.strava_client_secret

        before = webhook_inputs()
        config.save(settings, db, values)
        apply_settings()
        if webhook_inputs() != before and settings.webhook_url and settings.strava_client_id:
            threading.Thread(target=ensure_webhook, daemon=True).start()
        return _redirect("Settings saved", "/settings")

    @app.post("/sync-now", dependencies=[Depends(auth)])
    def sync_now():
        return _redirect("Sync started" if syncer.start_background("button") else "A sync is already running")

    @app.post("/backfill", dependencies=[Depends(auth)])
    def backfill(date_from: str = Form(...), date_to: str = Form(...)):
        try:
            rng = (utc_date(date_from), utc_date(date_to, end=True))
        except ValueError:
            return _redirect("Dates must look like 2026-10-01")
        started = syncer.start_background("backfill", backfill=rng)
        return _redirect(f"Importing {date_from} to {date_to}" if started else "A sync is already running")

    @app.post("/resend/{strava_id}/{target}", dependencies=[Depends(auth)])
    def resend(strava_id: int, target: str):
        if target not in D.TARGETS or not db.activity(strava_id):
            raise HTTPException(404)
        db.reset(strava_id, target)
        syncer.start_background("resend")
        return _redirect(f"Resending to {target.title()}")

    @app.get("/fit/{strava_id}.fit", dependencies=[Depends(auth)])
    def fit(strava_id: int):
        path = syncer.fit_dir / f"{strava_id}.fit"
        if not path.exists():
            raise HTTPException(404)
        return FileResponse(path, media_type="application/octet-stream", filename=path.name)

    # ---- Strava

    @app.get("/strava/connect", dependencies=[Depends(auth)])
    def strava_connect():
        if not settings.strava_client_id:
            return _redirect("Set the Strava client ID and secret in Settings first")
        state = secrets.token_urlsafe(16)
        db.set("strava_state", state)
        return RedirectResponse(strava.authorize_url(state))

    @app.get("/strava/callback", dependencies=[Depends(auth)])
    def strava_callback(code: str = "", state: str = "", scope: str = "", error: str = ""):
        if error or not code:
            return _redirect(f"Strava said: {error or 'no code'}")
        if state != db.get("strava_state"):
            return _redirect("Strava login expired, try again")
        if "activity:read" not in scope:
            return _redirect("Please allow access to your activities on the Strava page")
        strava.exchange_code(code)
        if db.get("sync_since") is None:  # go-live: only activities from now on
            db.set("sync_since", datetime.now().timestamp())
        return _redirect("Strava connected")

    # ---- Strava webhook (no login: Strava calls these)

    @app.get("/strava/webhook")
    def strava_webhook_check(request: Request):
        q = request.query_params
        if not settings.webhook_url:
            raise HTTPException(404)
        token = q.get("hub.verify_token", "")
        if q.get("hub.mode") != "subscribe" or not secrets.compare_digest(
                token.encode(), settings.webhook_verify_token.encode()):
            raise HTTPException(403)
        return {"hub.challenge": q.get("hub.challenge", "")}

    @app.post("/strava/webhook")
    async def strava_webhook(request: Request):
        if not settings.webhook_url:
            raise HTTPException(404)
        try:
            ev = await request.json()
        except Exception:
            raise HTTPException(400)
        # Strava doesn't sign events, so only act on ones that match our subscription
        # and athlete. The worst a fake event can do is start a sync.
        ours = (ev.get("subscription_id") == db.get(WEBHOOK_ID)
                and (strava.athlete_id is None or ev.get("owner_id") == strava.athlete_id))
        if ours and ev.get("object_type") == "activity" and ev.get("aspect_type") == "create":
            log.info("Strava webhook: new activity %s", ev.get("object_id"))
            syncer.request("webhook")
        return {"ok": True}  # Strava wants a 200 within 2 seconds

    @app.post("/strava/webhook/setup", dependencies=[Depends(auth)])
    def strava_webhook_setup():
        return _redirect(ensure_webhook())

    @app.post("/strava/disconnect", dependencies=[Depends(auth)])
    def strava_disconnect():
        strava.disconnect()
        return _redirect("Strava disconnected")

    # ---- Garmin

    @app.post("/garmin/login", dependencies=[Depends(auth)])
    def garmin_login(email: str = Form(...), password: str = Form(...)):
        try:
            status = garmin.login(email, password)
        except Exception as e:
            log.exception("Garmin login failed")
            return _redirect(f"Garmin login failed: {e}")
        return _redirect("Enter the code Garmin sent you" if status == "needs_mfa" else "Garmin connected")

    @app.post("/garmin/mfa", dependencies=[Depends(auth)])
    def garmin_mfa(code: str = Form(...)):
        try:
            garmin.finish_mfa(code)
        except Exception as e:
            log.exception("Garmin MFA failed")
            return _redirect(f"Garmin code failed: {e}")
        return _redirect("Garmin connected")

    @app.post("/garmin/logout", dependencies=[Depends(auth)])
    def garmin_logout():
        garmin.logout()
        return _redirect("Garmin disconnected")

    # ---- Polar

    @app.post("/polar/login", dependencies=[Depends(auth)])
    def polar_login(email: str = Form(...), password: str = Form(...)):
        try:
            Polar().login(email, password)
        except Exception as e:
            return _redirect(f"Polar login failed: {e}")
        db.set_secret(POLAR_CREDS, {"email": email, "password": password})
        return _redirect("Polar connected")

    @app.post("/polar/logout", dependencies=[Depends(auth)])
    def polar_logout():
        db.delete(POLAR_CREDS)
        return _redirect("Polar disconnected")

    return app

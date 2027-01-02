# workout-sync

Copies your workouts from **Strava** to **Garmin Connect** and **Polar Flow**, automatically.
It runs as one small Docker container, for example on a NAS.

It was made for an Apple Watch running [WorkOutDoors](https://www.workoutdoors.net/), which uploads
to Strava by itself. It works with any recording app or device that uploads to Strava.

```
Watch app ──auto upload──▶ Strava ──▶ workout-sync ──▶ Garmin Connect
                                      (webhook, 4×/day └─▶ Polar Flow
                                       or on demand)
```

> **Unofficial.** For personal use only. Not affiliated with or endorsed by Strava, Garmin or Polar.
> Garmin and Polar have no public upload API for individuals, so this tool uses the same
> unofficial endpoints as their own apps. They can change without notice and stop working.
> Use at your own risk.

## What it does

- Checks Strava for new activities on a schedule (default 06:00, 12:00, 18:00, 23:00), when you
  press **Sync now**, or when something calls the `/sync` URL.
- Optionally syncs within seconds of each upload, through a Strava webhook.
- Takes only activities from the devices you choose (default: `WorkOutDoors`). It ignores manual entries.
- Builds a FIT file from the Strava data: GPS, heart rate, cadence, power, altitude, laps, pauses.
- Uploads it to Garmin Connect as an import. Imports are not shared back to Strava, so you get no loops.
- Uploads it to Polar Flow with GPS, heart rate, speed and altitude.
- Uploads each activity once per service. If a service already has it, the UI shows "already there".
- Retries failures automatically (3 times by default). After that, you can press **Resend**.
- Optionally emails you when something fails.
- Starts from the day you connect Strava. To copy older activities, use **Import older activities**.
- Optionally computes Polar-compatible Cardio Load (per-workout TRIMP, Strain, Tolerance and Status) from Strava heart-rate streams in the web UI and at `GET /cardio-load`.

What it does **not** do: it doesn't copy edits or deletes made later, and it doesn't copy
anything from Garmin or Polar back to Strava.

## Setup

You need a Docker host on x86-64 (amd64), Docker Compose, and accounts on Strava, Garmin and/or Polar.

### 1. Create a Strava API app

1. Go to <https://www.strava.com/settings/api> and create an app. Name and website can be anything.
2. Set **Authorization Callback Domain** to the host name or IP you will use to open the web UI,
   without `http://` or a port, for example `192.168.1.10`.
3. Write down the **Client ID** and **Client Secret**.

### 2. Start the container

Make a folder, e.g. `workout-sync/`, and put two files in it:

- [`docker-compose.yml`](docker-compose.yml)
- `.env`: copy [`.env.example`](.env.example) and fill it in. Generate `SECRET_KEY` with
  `openssl rand -hex 32`.

Then run:

```sh
docker compose up -d
```

**Synology (Container Manager):** create the folder in File Station (e.g. `/docker/workout-sync`),
upload `.env` there, then go to **Container Manager → Project → Create**. Select that folder
and paste the contents of `docker-compose.yml`.

The image is `ntmb/workout-sync:latest` on Docker Hub (linux/amd64).
Data (database, Garmin tokens, generated FIT files) is stored in `./data`.

### 3. Connect your accounts

Open the web UI (e.g. `http://192.168.1.10:8777`) and log in with any user name and your
`ADMIN_PASSWORD`. On the **Settings** tab, fill in the address of the page and your Strava client ID and
secret, and save. Then, on the **Overview** tab:

1. **Connect Strava** and allow access to your activities.
2. **Connect Garmin**: enter your email and password. If you use two-step verification,
   enter the code when it asks. Only the login tokens are stored, not your password. They
   stay valid for a long time. If they expire, the UI asks you to log in again.
3. **Connect Polar**: enter your email and password. The Polar endpoint needs a login on
   every sync, so the password is stored encrypted with `SECRET_KEY`.

### 4. Test it

Use **Import older activities** with yesterday's date (or the date of a recent workout).
Check the activity in Garmin Connect and Polar Flow.

### 5. Avoid duplicates

- If Polar Flow or Garmin Connect is set to share to Strava, turn that off. Otherwise your
  own Garmin or Polar recordings show up twice on Strava.
- If another sync tool also copies these workouts, turn its automatic sync off.

## Sync on demand (optional)

`POST http://<host>:8777/sync?token=<SYNC_TOKEN>` starts a sync right away.
The sync token is on the **Settings** tab. It can also be sent in an `X-Sync-Token` header.

**iOS Shortcut that syncs right after a workout:**

1. Shortcuts app → **Automation** → **New Automation** → **App** → choose your workout app →
   **Is Closed** → **Run Immediately**.
2. Add the action **Get Contents of URL**:
   - URL: `http://<host>:8777/sync?token=<SYNC_TOKEN>`
   - Method: `POST`

Your phone must be able to reach the host, so this only works on your home network or over VPN.
Strava sometimes needs a minute to process an upload. If the sync runs too early, the next
scheduled sync picks the activity up.

## Instant sync with a Strava webhook (optional)

Strava can tell workout-sync about each new activity, so it syncs right away instead of at the next
scheduled time. For this, Strava must be able to reach the container from the internet.

1. Make the container reachable from the internet over HTTPS, for example with your NAS's reverse
   proxy, a Cloudflare Tunnel or Tailscale Funnel. Strava only calls `/strava/webhook`. If your
   proxy can, forward only that path. The rest of the UI is password protected either way.
2. Enter that public address, e.g. `https://sync.example.com`, as **Webhook address** on the
   **Settings** tab and save.
3. workout-sync registers the webhook with Strava. The Strava card in the UI shows
   whether it is active, and has a button to set it up again.

Strava allows one webhook per API app. If your app already has one for another address,
workout-sync replaces it. Keep the schedule on as a safety net: Strava doesn't resend
events it couldn't deliver.

## Settings

Almost everything is on the **Settings** tab of the web UI. Changes apply right away, without a restart.
Passwords and tokens are stored encrypted with `SECRET_KEY`. The time zone is `Europe/Copenhagen` by default.

Only these stay environment variables in `.env`, because the app needs them before it can show the tab:

| Variable | Default | Meaning |
| --- | --- | --- |
| `ADMIN_PASSWORD` | – (required) | Web UI password. |
| `SECRET_KEY` | – (required) | Encrypts stored passwords and tokens. If you change it, enter them again. |
| `PORT` | `8777` | Port inside the container. |
| `DATA_DIR` | `/data` | Data folder inside the container. |

**Updating from an older version:** the other variables in your `.env` (`TZ`, `SYNC_TIMES`, `STRAVA_CLIENT_ID` and
so on) are copied to the Settings tab the first time the new version starts. After that they are ignored, and
you can remove them from `.env`.

The default port changed from `8080` to `8777`. If your `docker-compose.yml` still says `"8080:8080"`, change it to
`"8080:8777"` to keep your address. Or use `"8777:8777"` and update the address on the **Settings** tab, any
iOS Shortcut and your reverse proxy. If you set `PORT` in `.env` yourself, nothing changes.

## Troubleshooting

- **Status and errors** are shown in the web UI. More detail: `docker logs workout-sync`.
- **"Skipped: device … not in the device filter"**: the activity came from another device. Press
  **Send** to sync it anyway, or change **Devices** on the **Settings** tab.
- **Garmin login fails or is blocked**: Garmin changes its login now and then. Update the
  image (`docker compose pull && docker compose up -d`). Fixes usually arrive through the
  [python-garminconnect](https://github.com/cyberjunky/python-garminconnect) library.
- **Polar upload fails**: the unofficial Polar endpoint may have changed. Open an issue.
- **A FIT file looks wrong**: every activity has a **FIT** link in the UI, so you can download
  the generated file and check it.

## How Polar uploads work

Polar has no public upload API. The retired Polar Beat app uploaded sessions to
`www.polarremote.com/v2` as protobuf messages, and that endpoint still accepts them.
See [docs/polar-protocol.md](docs/polar-protocol.md).

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
DATA_DIR=./data ADMIN_PASSWORD=x SECRET_KEY=x python -m workout_sync
```

Code layout (`workout_sync/`):

| File | Role |
| --- | --- |
| `strava.py` | Strava OAuth, webhook subscription, activity list, streams → `Workout` |
| `fitfile.py` | `Workout` → FIT file |
| `garmin.py` | Garmin login (with MFA) and upload |
| `polar.py` | `Workout` → Polar protobuf messages and upload |
| `cardio.py` | Polar-compatible TRIMP, Strain, Tolerance and Cardio Load Status |
| `sync.py` | One sync run: find new activities, upload, retry |
| `config.py` | Settings: fields on the Settings tab, checks, storage, import of old variables |
| `app.py` | Web UI, `/sync`, `/cardio-load`, Strava webhook, schedule |

A GitHub Action runs the tests and publishes the `linux/amd64` image to Docker Hub on every push to `main`.
It needs one repository secret: `DOCKERHUB_TOKEN` (a Docker Hub access token with Read & Write).

Dependabot opens pull requests for new dependency versions: daily for `garminconnect` (it carries
the fixes when Garmin changes its login), weekly for the rest. Merge one and the new image follows.

## License

[MIT](LICENSE)

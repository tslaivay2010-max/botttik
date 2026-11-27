# TikTok Chest Radar Cloud V11 — Docker build fix

This update fixes the Render build failure shown in the V10 log.

## Why V10 failed

V10 used the Render native Python runtime with:

```sh
python -m playwright install --with-deps chromium
```

The `--with-deps` option tries to install Linux system packages. Render's native build environment attempted to switch to root (`su`) and failed with `Authentication failure`.

## What V11 changes

- Switches Render Blueprint to `runtime: docker`.
- Installs Python dependencies and headless Chromium inside the Docker image build, where package installation runs with root permissions.
- Uses Playwright `1.65.2`, matching the version resolved in the supplied Render build log.
- Installs Chromium headless shell only to reduce image size; the application runs Chromium headless.
- Keeps the Free plan and the requested five LIVE slots.
- Keeps `/health` and `/keepalive` endpoints.
- Keeps all credentials as Render environment variables; no secrets are committed.

## Update the GitHub repository

Copy the contents of this `TikTokChestRadar` folder into the root of your cloned `botttik` repository. Keep the repository's existing `.git` folder. Do not copy `.env`.

Then run:

```bat
git add .
git commit -m "Fix Render Playwright build with Docker"
git push origin main
```

Render should redeploy from the updated `render.yaml`. If you created the service manually rather than through a Blueprint, set its runtime/language to Docker and its Dockerfile path to `./Dockerfile`.

## Render environment variables

Set these in Render Dashboard → Service → Environment:

- `TELEGRAM_BOT_TOKEN`: a newly rotated Telegram bot token (the token pasted in the earlier chat must be revoked).
- `TELEGRAM_CHAT_ID`: `-5323236615` if this remains your intended destination.
- `DASHBOARD_PASSWORD`: a unique password.
- `SIGN_API_KEY_1`, `SIGN_API_KEY_2`: optional valid signing-service keys; leave blank if unavailable.

Other settings are declared in `render.yaml`.

## Free-plan limitations

Five LIVE slots are configured, but this is not a guarantee that Chromium plus five WebSocket sessions will fit in Render Free's 512 MB RAM. Monitor Render Metrics and Events. If the service exits with an out-of-memory error, reduce `MAX_CONCURRENCY` and `SCAN_CONCURRENCY` to 2 or 3 in Render Environment and redeploy.

Free filesystem data is ephemeral and can be lost on restart, deploy, or spin-down. An external cron service must call `https://YOUR-SERVICE.onrender.com/keepalive` periodically; a cron job that does not make an HTTP request to this service will not keep it awake. Keepalive does not prevent platform restarts or guarantee 24/7 uptime.

## Detection limitations

- LIVE discovery is limited to rooms surfaced by TikTok's LIVE feed.
- TikTok can block or challenge headless Chromium.
- Events delivered to a session can be detected, but a chest that started before the bot joined may be missed if TikTok does not send a current-state snapshot.
- This unofficial integration may break if TikTok changes its Webcast protocol or signing requirements.

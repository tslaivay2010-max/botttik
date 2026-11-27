# TikTok Chest Radar Cloud v10 Free — 5 LIVE slots + external keepalive

This edition targets Render Free and configures **five concurrent LIVE WebSocket sessions**. It remains a best-effort configuration: Render Free has 512 MB RAM, and Chromium headless plus five live streams can exceed available memory under some conditions. Watch Render Metrics / Events. If the service restarts or memory approaches the limit, lower both `MAX_CONCURRENCY` and `SCAN_CONCURRENCY` to `2` or `3`.

## What changed

- Render Web Service plan is `free`; no Persistent Disk is declared.
- `MAX_CONCURRENCY=5` and `SCAN_CONCURRENCY=5`; the dashboard permits 1–5 sessions.
- Scanner starts automatically at service startup (`AUTO_START=1`).
- Public read-only heartbeat routes: `/health` and `/keepalive`.
- Data is stored under `/tmp/tiktok-chest-radar-data`. This is ephemeral and can be lost on restarts, redeploys, or spin-down.
- Chromium remains headless for automatic discovery from TikTok's LIVE feed.

## Keep the Render Free service awake with an external cron/uptime monitor

Render Free web services spin down after 15 consecutive minutes without an incoming HTTP request or an incoming WebSocket message. A cron task that merely runs on another machine but does **not** call this service will not keep it awake.

Configure your external cron provider (for example, cron-job.org or an uptime monitor) with:

- Method: `GET`
- URL: `https://YOUR-SERVICE.onrender.com/keepalive`
- Interval: every **10 minutes** (not 15 minutes; leave margin for scheduling delays)
- Expected response: HTTP `200` with JSON containing `"ok": true`

You can also use `https://YOUR-SERVICE.onrender.com/health`. The endpoint is intentionally public and read-only; it exposes only service health and session counts, not secrets or dashboard state.

**Important:** use an external scheduler/monitor if it is free. A Render Cron Job is a separate billable service (Render documents a minimum monthly charge per cron-job service); it is not the free keepalive mechanism described above. The external pings can keep a Free Web Service active while delivered on time, but they do not prevent Render from restarting the instance, do not provide persistent storage, and do not guarantee 24/7 availability. Render Free includes 750 instance-hours per workspace per calendar month; other Free services in the same workspace share that allowance.

## Free plan limits and memory warning

- Render Free web services have 512 MB RAM and can be restarted by Render.
- Free services spin down after 15 minutes without qualifying inbound traffic.
- Free web services have ephemeral storage and do not support Persistent Disks.
- Five sessions are configured because that is the requested scan concurrency, **not because five is guaranteed stable on 512 MB**. Chromium is memory-heavy. If Render reports an out-of-memory exit or restarts, set `MAX_CONCURRENCY=3` and `SCAN_CONCURRENCY=3`, redeploy, then test. If still unstable, use 2.
- One free web service running all month is about 720 hours; the workspace allowance is 750 hours, shared with other free services.

Sources: https://render.com/docs/free and https://render.com/changelog/free-web-services-now-remain-active-while-receiving-websocket-messages

## Deploy

1. Push this folder's contents to the root of your GitHub repository. `render.yaml` must be in the repository root.
2. In Render choose **New → Blueprint**, connect the repository and branch `main`.
3. Confirm the Blueprint says `plan: free`, no disk, and environment values `MAX_CONCURRENCY=5`, `SCAN_CONCURRENCY=5`.
4. Add secrets in Render Environment (do not commit them):
   - `TELEGRAM_BOT_TOKEN`: a newly rotated token from BotFather. Revoke the token pasted in the earlier chat.
   - `TELEGRAM_CHAT_ID`: `-5323236615` only if that is still the intended destination.
   - `DASHBOARD_PASSWORD`: a long, unique password.
   - `SIGN_API_KEY_1` and `SIGN_API_KEY_2`: optional compatible signing-service keys; leave blank if unavailable.
5. Deploy, copy the service URL, and configure your external cron GET to `/keepalive` every 10 minutes.

## Telegram message and chest timer

One confirmed chest event sends one Telegram message with the LIVE username, total coins, recipient count, integer quotient/remainder, LIVE link and inline countdown link. Ratio is a whole-number division summary, not probability or a guaranteed payout. The countdown UI can render milliseconds, but the upstream TikTok timestamp may have only second-level precision.

## Detection limitations

- Discovery only sees LIVE rooms surfaced in TikTok's feed; it does not enumerate every LIVE globally.
- TikTok can challenge/block headless Chromium with login checks, CAPTCHA, region restrictions or anti-bot protections.
- `EnvelopeEvent` and `SuperFanBoxEvent` detect parsed events delivered to the connected session. If a chest started before the scanner joins and TikTok does not replay its current state, it may be missed. A connected room with no chest event is not proof no chest is active.
- TikTokLive is an unofficial integration and may break when TikTok changes its protocol or signing requirements.
- Neither the cron pinger nor this code can guarantee 100% detection or uninterrupted 24/7 operation on Render Free.

## GitHub push (Windows CMD)

Run `PUSH_TO_GITHUB.cmd` from this folder, or:

```bat
git add .
git commit -m "TikTok Chest Radar Cloud v10 Free - 5 slots and keepalive"
git push origin main
```

Do not commit `.env`, Telegram tokens, signing keys, or credentials.

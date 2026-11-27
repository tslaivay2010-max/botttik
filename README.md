# TikTok Chest Radar Cloud V13 — no signing API key

Render Docker build for the cloud dashboard, LIVE discovery, WebSocket event
monitoring, Telegram alerts, and per-chest countdown pages.

## V13 changes

- Removes `SIGN_API_KEY`, `SIGN_API_KEY_1`, and `SIGN_API_KEY_2` from the
  application configuration and Render Blueprint.
- Clears legacy signing-key environment variables at process startup and sets
  `WebDefaults.tiktok_sign_api_key = None`.
- Creates `TikTokLiveClient` without signer key arguments, so TikTokLive uses
  its default unauthenticated public/free signing client.
- Keeps the Docker/Chromium build fix (`libatomic1` plus Playwright headless
  Chromium installation).
- Keeps the requested maximum of five LIVE slots; Render Free memory may
  require lowering this to one or two if the service is restarted for OOM.

## Important signing limitation

“No API key” means no private Euler Stream signing key is needed or passed.
TikTokLive still uses its default hosted signing provider to obtain the signed
WebSocket URL. The unauthenticated/free tier can have stricter rate limits,
capacity limits, or service outages. Removing the key does not remove that
external signing dependency and does not guarantee every LIVE connection.

## Render environment variables

Set these in Render Dashboard → Environment:

- `TELEGRAM_BOT_TOKEN`: a newly rotated Telegram bot token. Revoke the token
  that was pasted into an earlier chat.
- `TELEGRAM_CHAT_ID`: the intended Telegram destination. The Blueprint defaults
  to `-5323236615`.
- `DASHBOARD_PASSWORD`: a strong, unique dashboard password.

No signing API key variables are needed. Remove old `SIGN_API_KEY`,
`SIGN_API_KEY_1`, and `SIGN_API_KEY_2` entries from Render Environment.
Other defaults are declared in `render.yaml`.

## Deploy update

Copy this folder's contents into the root of the cloned Git repository, keeping
the existing `.git` directory. Do not copy `.env` or secrets. Then run:

```bat
git add .
git commit -m "V13 remove signing API keys"
git push origin main
```

Render should deploy the new commit automatically when Auto-Deploy is enabled.

## Keepalive

Configure an external cron service to make a GET request to
`https://YOUR-SERVICE.onrender.com/keepalive` every 10 minutes. This may reduce
idle spin-down but cannot prevent platform restarts, free-plan quota limits,
or guarantee 24/7 uptime.

## Detection limitations

- LIVE discovery is limited to rooms shown to the headless browser by TikTok's
  LIVE feed. TikTok may block or challenge headless access.
- The bot can detect events delivered to an active WebSocket session. A chest
  that started before the bot joined may be missed when TikTok does not send a
  current-state snapshot.
- This is an unofficial integration; TikTok protocol changes can break it.
- Do not treat an attempted connection as a verified LIVE scan; only a real
  `ConnectEvent` confirms WebSocket connection.

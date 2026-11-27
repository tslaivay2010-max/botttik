# TikTok Chest Radar Cloud v8 — Render only

This build is designed to run entirely on Render. It does not need a Windows PC, local Chrome Beta, or a desktop window. Render installs Chromium and runs it headlessly for TikTok LIVE feed discovery.

## What starts automatically

- Render starts the FastAPI dashboard and one scanner process (`--workers 1`).
- `AUTO_START=1` starts discovery plus up to 10 concurrent LIVE WebSocket workers after the service boots.
- Chromium runs with `HEADLESS=1`; the scanner is not dependent on a browser window on your computer.
- Discovered creators are persisted under `/var/data/auto_discovered.txt`.
- Chest events update the web dashboard, append to `/var/data/events.jsonl`, and send Telegram alerts.
- A public `/chest/<id>` page displays a millisecond-updating countdown when TikTok supplies an `unpack_at` timestamp.

## Render deployment

1. Create a GitHub repository and upload the contents of this folder. Do not upload `.env` or any real key.
2. In Render select **New → Blueprint**, connect the repository, and let Render read `render.yaml`.
3. Choose the configured Starter web service. This is a paid always-on plan; Render Free web services can spin down after inactivity and are not suitable for a continuously running scanner.
4. In the service's Environment page set:
   - `TELEGRAM_BOT_TOKEN`: a **new token** generated after revoking the token pasted in chat.
   - `TELEGRAM_CHAT_ID`: `-5323236615` if this is still the intended group.
   - `SIGN_API_KEY_1` and `SIGN_API_KEY_2`: two valid keys for the compatible Euler Stream signer. Do not paste the Telegram bot token here.
   - `DASHBOARD_PASSWORD`: a long, unique dashboard password.
   - `PUBLIC_BASE_URL`: optional; the app attempts to use Render's external service URL if left blank.
5. Deploy. The scanner auto-starts after startup. Open your Render service URL; HTTP Basic Auth uses `DASHBOARD_PASSWORD` when set.
6. Click **Gửi thử Telegram** to verify the Telegram bot and group. The test message is explicitly labelled as a test and is not a real chest.

## Runtime configuration

| Variable | Default | Purpose |
|---|---:|---|
| `AUTO_START` | `1` | Start scanning when Render starts the process |
| `HEADLESS` | `1` | Run Chromium without a desktop window |
| `SCAN_CONCURRENCY` | `10` | Up to 10 concurrent LIVE WebSocket sessions |
| `RETRY_SECONDS` | `30` | Retry delay |
| `DATA_DIR` | `/var/data` | Persistent storage mount |
| `SIGN_API_KEY_1` / `_2` | empty | Alternating per-client signing keys |

To pause scanning, use **DỪNG** in the dashboard. To resume, use **BẮT ĐẦU TỰ QUÉT**. A Render restart/redeploy starts it again when `AUTO_START=1`.

## Telegram notification format

Each confirmed chest sends exactly **one Telegram message** with this layout:

- `Van Hai - Rương`
- `Live: @username`
- `Số xu / người nhận: 20/16`
- `Ratio: 1 xu/suất (dư 4 xu)`
- `Link LIVE: Mở LIVE`

The message includes one inline URL button below it: `🟩 ⏱ ĐỒNG HỒ RƯƠNG`. It opens the public `/chest/<id>` countdown page. Telegram controls the button's native background styling; the green-square emoji provides the green tile marker.

`Ratio` now uses integer division only. For example, `20 / 16` displays `1 xu/suất (dư 4 xu)`; no fractional coin amount is shown. This quotient-and-remainder is only a compact arithmetic summary, **not the actual per-viewer payout or probability of receiving exactly one/two coins**. TikTok's event fields provide the total coins and recipient count, but do not provide the distribution of rewards among individual viewers. The countdown page still opens if the event does not include an `unpack_at` timestamp; in that case it explicitly shows that no source countdown time was supplied.

Only parsed `EnvelopeEvent` / `SuperFanBoxEvent` payloads containing chest fields are notified. Duplicate event IDs are suppressed.

## Important limitations — no false guarantees

- TikTok does not provide a public official endpoint that lists every active LIVE or returns a complete snapshot of every already-active chest in all rooms. Feed discovery is limited to rooms surfaced to the server's TikTok LIVE feed session.
- Headless Chromium runs on Render, but TikTok can present CAPTCHA, login checks, geo restrictions, or bot protections. If that happens, the cloud scanner may not discover feed entries; it cannot be solved by claiming that the browser has logged in.
- A WebSocket envelope event is normally emitted when the box appears and again when it is hidden. If a box was dropped before the monitor joins and TikTok does not replay its state in the initial connection payload, the tool cannot guarantee that it will see that already-active box. Do not treat `connected but no envelope event` as proof that there is no active chest.
- `unpack_at` is supplied in Unix seconds by the upstream event schema. The web timer refreshes to millisecond display precision, but the source timestamp is not millisecond-accurate.
- `TikTokLive` is an unofficial, reverse-engineered library. Protocol changes, rate limits, and signing-provider outages can interrupt monitoring. 100% uptime or 100% global detection cannot honestly be guaranteed.
- The two `SIGN_API_KEY` variables are for a compatible TikTok LIVE signing service (e.g. Euler Stream). They are not Telegram tokens. `fukktoken` is not a documented variable or parameter in this project's dependency docs; do not paste an unknown credential into source code. If it refers to a separate provider, use that provider's exact docs and environment variable name.
- The scanner only monitors and reports; it does not auto-claim rewards or interact with TikTok accounts.

## Push this project to GitHub from Windows CMD

1. Create an empty GitHub repository first (do not add a README or .gitignore there).
2. Extract this ZIP, open the `TikTokChestRadar` folder in File Explorer, and double-click `PUSH_TO_GITHUB.cmd`, or run it from CMD.
3. Paste your repository URL when prompted, for example `https://github.com/USERNAME/REPOSITORY.git`. Git Credential Manager will handle sign-in; do not paste a Personal Access Token into source files.

Manual CMD commands (run inside this folder):

```bat
git init
git add .
git commit -m "TikTok Chest Radar Cloud v8"
git branch -M main
git remote add origin https://github.com/USERNAME/REPOSITORY.git
git push -u origin main
```

If `origin` already exists, use `git remote set-url origin https://github.com/USERNAME/REPOSITORY.git` instead of `git remote add origin`. The push command can be rejected if the GitHub repository already contains commits; in that case clone the existing repository first and copy these project files into the clone (keep its `.git` folder), then commit and push.

## Security

The Telegram bot token previously pasted into chat must be considered compromised. Revoke it with **@BotFather** and create a new token. Store it only as the Render secret `TELEGRAM_BOT_TOKEN`; do not put it into code, a ZIP, GitHub, or browser-side JavaScript.

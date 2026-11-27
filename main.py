from __future__ import annotations

import asyncio
import contextlib
import hashlib
import secrets
from html import escape as html_escape
import json
import os
import re
import uuid
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Depends
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from dotenv import load_dotenv
import httpx

load_dotenv()

try:
    from TikTokLive import TikTokLiveClient
    from TikTokLive.client.web.web_settings import WebDefaults
    from TikTokLive.events import (
        ConnectEvent,
        DisconnectEvent,
        EnvelopeEvent,
        LiveEndEvent,
        SuperFanBoxEvent,
        UnknownEvent,
        WebsocketResponseEvent,
    )
except ImportError as exc:
    raise RuntimeError(
        "TikTokLive is missing. Install dependencies with: pip install -r requirements.txt"
    ) from exc

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR))).expanduser()
DATA_DIR.mkdir(parents=True, exist_ok=True)
USERS_FILE = DATA_DIR / "users.txt"
AUTO_FILE = DATA_DIR / "auto_discovered.txt"
EVENTS_FILE = DATA_DIR / "events.jsonl"
PROFILE_DIR = DATA_DIR / "ChromeBetaRadarProfile"
PUBLIC_BASE_URL = (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
MAX_TARGETS = 3000
# Render Free currently provides 512 MB RAM. This build allows five LIVE
# WebSocket slots as requested, but Chromium + five streams can exceed memory
# on some feeds; watch Render memory metrics and lower the setting if restarted.
try:
    MAX_CONCURRENCY = max(1, min(5, int(os.environ.get("MAX_CONCURRENCY", "5"))))
except (TypeError, ValueError):
    MAX_CONCURRENCY = 5


def now_dt() -> datetime:
    return datetime.now().astimezone()


def now_text() -> str:
    return now_dt().isoformat(timespec="seconds")


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def normalize_username(raw: str) -> str | None:
    value = (raw or "").strip()
    if not value or value.startswith("#"):
        return None
    match = re.search(r"tiktok\.com/@([A-Za-z0-9._]+)", value, re.I)
    if match:
        value = match.group(1)
    value = value.lstrip("@")
    value = value.split("?")[0].split("/")[0].strip()
    if not re.fullmatch(r"[A-Za-z0-9._]{1,50}", value):
        return None
    return value


def parse_usernames(raw: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\s,;]+", raw or ""):
        name = normalize_username(part)
        key = name.lower() if name else ""
        if name and key not in seen:
            seen.add(key)
            result.append(name)
    return result[:MAX_TARGETS]


def event_summary(event: Any) -> str:
    try:
        if hasattr(event, "model_dump"):
            raw = event.model_dump()
        elif hasattr(event, "dict"):
            raw = event.dict()
        elif hasattr(event, "__dict__"):
            raw = event.__dict__
        else:
            raw = str(event)
        return json.dumps(raw, ensure_ascii=False, default=str)[:1800]
    except Exception:
        return repr(event)[:1800]


def field_value(obj: Any, *names: str) -> Any:
    for name in names:
        try:
            value = getattr(obj, name, None)
            if value not in (None, "", 0):
                return value
        except Exception:
            pass
    return None


def raw_field(obj: Any, *names: str) -> Any:
    """Return the first non-None field, retaining numeric zero values."""
    for name in names:
        try:
            value = getattr(obj, name, None)
            if value is not None and value != "":
                return value
        except Exception:
            pass
    return None


def as_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def build_timer_url(chest_id: str) -> str:
    base = PUBLIC_BASE_URL or "http://127.0.0.1:8766"
    return f"{base}/chest/{chest_id}"


def telegram_text(item: dict[str, Any]) -> str:
    """Build the single compact chest notification message."""
    username_raw = str(item.get("username") or "unknown")
    username = html_escape(username_raw)
    coins = as_int(item.get("coins"))
    people = as_int(item.get("recipient_count"))
    coins_text = f"{coins:,}".replace(",", ".") if coins is not None else "?"
    people_text = f"{people:,}".replace(",", ".") if people is not None else "?"

    # Use integer division only: coins are whole units, never fractional.
    # The remainder is shown explicitly instead of inventing a per-viewer payout.
    # This is an integer quotient, NOT a probability of receiving that amount.
    if coins is not None and people is not None and people > 0:
        ratio_whole, ratio_remainder = divmod(coins, people)
        ratio_text = f"{ratio_whole} xu/suất"
        if ratio_remainder:
            ratio_text += f" (dư {ratio_remainder} xu)"
    else:
        ratio_text = "Chưa đủ dữ liệu"

    live_url = html_escape(
        str(item.get("url") or f"https://www.tiktok.com/@{username_raw}/live"),
        quote=True,
    )
    return "\n".join([
        "<b>Van Hai - Rương</b>",
        f"Live: <b>@{username}</b>",
        f"Số xu / người nhận: <b>{coins_text}/{people_text}</b>",
        f"Ratio: <b>{ratio_text}</b>",
        f'Link LIVE: <a href="{live_url}">Mở LIVE</a>',
    ])


class StartRequest(BaseModel):
    usernames: list[str] = Field(default_factory=list)
    auto_discovery: bool = True
    concurrency: int = Field(default=MAX_CONCURRENCY, ge=1, le=MAX_CONCURRENCY)
    retry_seconds: int = Field(default=30, ge=10, le=300)


class UsersRequest(BaseModel):
    usernames: list[str] = Field(default_factory=list)


class Radar:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.auto_names: dict[str, str] = {}
        self.events: deque[dict[str, Any]] = deque(maxlen=500)
        self.logs: deque[dict[str, str]] = deque(maxlen=700)
        self.running = False
        self.auto_discovery = True
        self.concurrency = MAX_CONCURRENCY
        self.retry_seconds = 30
        self.started_at: str | None = None

        self.queue: asyncio.Queue[str] | None = None
        self.queued: set[str] = set()
        self.active: set[str] = set()
        self.clients: dict[str, Any] = {}
        self.worker_tasks: list[asyncio.Task] = []
        self.discovery_task: asyncio.Task | None = None
        self.delayed_tasks: set[asyncio.Task] = set()
        self.connect_lock = asyncio.Lock()
        self.last_connect_start = 0.0

        self.playwright = None
        self.browser_context = None
        self.discovery_page = None
        self.discovery_rounds = 0
        self.discovery_total = 0
        self.discovery_last_at: str | None = None
        self.discovery_error: str | None = None
        self._event_dedupe: dict[str, datetime] = {}
        self.chests_by_id: dict[str, dict[str, Any]] = {}
        self.telegram_tasks: set[asyncio.Task] = set()
        self.telegram_error: str | None = None
        self.telegram_sent = 0
        self.sign_keys = [
            os.environ.get("SIGN_API_KEY_1", "").strip(),
            os.environ.get("SIGN_API_KEY_2", "").strip(),
        ]
        # Compatibility with a single older SIGN_API_KEY environment variable.
        if not any(self.sign_keys) and os.environ.get("SIGN_API_KEY", "").strip():
            self.sign_keys = [os.environ["SIGN_API_KEY"].strip()]
        self.sign_keys = [key for key in self.sign_keys if key]
        self.sign_key_counter = 0

        self._load_file(USERS_FILE, source="MANUAL")
        self._load_file(AUTO_FILE, source="AUTO")
        self._load_chest_history()
        self.log("Sẵn sàng • tự tìm LIVE • Render Free • tối đa 5 phiên LIVE • Telegram + đồng hồ rương.")

    def _load_chest_history(self) -> None:
        if not EVENTS_FILE.exists():
            return
        try:
            lines = EVENTS_FILE.read_text(encoding="utf-8").splitlines()[-500:]
            for line in lines:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                # Backfill integer ratio text for chest records saved by older versions.
                if not item.get("ratio_text"):
                    old_coins = as_int(item.get("coins"))
                    old_people = as_int(item.get("recipient_count"))
                    if old_coins is not None and old_people is not None and old_people > 0:
                        whole, remainder = divmod(old_coins, old_people)
                        item["ratio_text"] = f"{whole} xu/suất" + (f" (dư {remainder} xu)" if remainder else "")
                        item["ratio"] = whole
                        item["ratio_remainder"] = remainder
                        item["ratio_kind"] = "integer_quotient_and_remainder_not_probability"
                    else:
                        item["ratio_text"] = "Chưa đủ dữ liệu"
                self.events.appendleft(item)
                self.chests_by_id[str(item["id"])] = item
        except OSError as exc:
            self.log(f"Không đọc được lịch sử rương: {exc}", "WARN")

    async def _send_telegram(self, item: dict[str, Any]) -> None:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if not token or not chat_id:
            self.telegram_error = "Chưa cấu hình TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID."
            self.log("Có rương nhưng chưa gửi Telegram: thiếu biến môi trường bot/chat.", "WARN")
            return
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        timer_url = str(item.get("timer_url") or build_timer_url(str(item.get("id") or "unknown")))
        payload = {
            "chat_id": chat_id,
            "text": telegram_text(item),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            # Telegram URL buttons are native buttons; the green-square emoji
            # supplies the requested green clock tile/icon.
            "reply_markup": {
                "inline_keyboard": [[{
                    "text": "🟩 ⏱ ĐỒNG HỒ RƯƠNG",
                    "url": timer_url,
                }]]
            },
        }
        last_error = None
        for attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    response = await client.post(url, json=payload)
                    response.raise_for_status()
                    result = response.json()
                    if not result.get("ok"):
                        raise RuntimeError(str(result.get("description") or "Telegram API returned ok=false"))
                self.telegram_sent += 1
                self.telegram_error = None
                self.log(f"Telegram đã gửi • @{item.get('username')} • chest={item.get('envelope_id') or item['id']}", "TELEGRAM")
                return
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {str(exc).replace(token, '[REDACTED]')}"
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
        self.telegram_error = (last_error or "Unknown Telegram error")[:350]
        self.log(f"Gửi Telegram thất bại: {self.telegram_error}", "ERROR")

    def test_telegram(self) -> asyncio.Task:
        demo = {
            "id": "telegram-test", "username": "test_live", "sender": "Radar test",
            "coins": 100, "recipient_count": 10, "open_at_ms": None,
            "timer_url": build_timer_url("telegram-test"),
            "url": "https://www.tiktok.com/live",
        }
        task = asyncio.create_task(self._send_telegram(demo), name="telegram-test")
        self.telegram_tasks.add(task)
        task.add_done_callback(self.telegram_tasks.discard)
        return task

    def log(self, message: str, level: str = "INFO") -> None:
        self.logs.appendleft({"time": now_text(), "level": level, "message": str(message)[:700]})

    def _new_row(self, username: str, source: str) -> dict[str, Any]:
        return {
            "username": username,
            "source": source,
            "status": "ĐÃ PHÁT HIỆN • CHỜ KẾT NỐI",
            "connected": False,
            "room_id": None,
            "chest_count": 0,
            "last_chest": None,
            "last_chest_kind": None,
            "last_checked": None,
            "connected_at": None,
            "last_packet": None,
            "ws_batches": 0,
            "webcast_messages": 0,
            "unknown_messages": 0,
            "envelope_candidates": 0,
            "last_event_type": None,
            "event_type_counts": {},
            "unknown_example": None,
            "error": None,
        }

    def _ensure_row(self, username: str, source: str = "MANUAL") -> dict[str, Any]:
        key = username.lower()
        if key not in self.rows:
            self.rows[key] = self._new_row(username, source)
        elif source == "AUTO":
            self.rows[key]["source"] = "AUTO"
        return self.rows[key]

    def _load_file(self, path: Path, source: str) -> None:
        if not path.exists():
            return
        try:
            names = parse_usernames(path.read_text(encoding="utf-8"))
            for name in names:
                self._ensure_row(name, source)
                if source == "AUTO":
                    self.auto_names[name.lower()] = name
        except OSError as exc:
            self.log(f"Không đọc được {path.name}: {exc}", "WARN")

    def _write_names(self, path: Path, names: list[str], header: str) -> None:
        try:
            path.write_text(header + "\n" + "\n".join(names) + ("\n" if names else ""), encoding="utf-8")
        except OSError as exc:
            self.log(f"Không ghi được {path.name}: {exc}", "WARN")

    def _save_auto(self) -> None:
        names = [self.auto_names[k] for k in sorted(self.auto_names)]
        self._write_names(AUTO_FILE, names, "# Tu dong phat hien tu TikTok LIVE feed")

    def _save_manual(self) -> None:
        names = [r["username"] for r in self.rows.values() if r["source"] == "MANUAL"]
        self._write_names(USERS_FILE, sorted(set(names), key=str.lower), "# Username nhap thu cong")

    def add_manual_users(self, usernames: list[str]) -> list[str]:
        valid: list[str] = []
        for raw in usernames:
            name = normalize_username(raw)
            if name:
                self._ensure_row(name, "MANUAL")
                valid.append(name)
        self._save_manual()
        return list(dict((n.lower(), n) for n in valid).values())

    def add_discovered(self, usernames: list[str]) -> int:
        added = 0
        for raw in usernames:
            name = normalize_username(raw)
            if not name:
                continue
            key = name.lower()
            if key not in self.auto_names:
                self.auto_names[key] = name
                self._ensure_row(name, "AUTO")
                self.discovery_total += 1
                added += 1
            else:
                self._ensure_row(name, "AUTO")
            self._enqueue(name)
        if added:
            self._save_auto()
            self.log(f"TỰ TÌM: phát hiện thêm {added} LIVE • tổng {self.discovery_total} username.", "DISCOVERY")
        return added

    def _enqueue(self, username: str) -> None:
        if not self.running or self.queue is None:
            return
        key = username.lower()
        if key in self.queued or key in self.active:
            return
        self.queued.add(key)
        row = self._ensure_row(username, "AUTO" if key in self.auto_names else "MANUAL")
        if not row["connected"]:
            row["status"] = "ĐÃ PHÁT HIỆN • CHỜ SLOT"
        self.queue.put_nowait(username)

    def _schedule_requeue(self, username: str, delay: int) -> None:
        async def later() -> None:
            try:
                await asyncio.sleep(delay)
                self._enqueue(username)
            finally:
                self.delayed_tasks.discard(asyncio.current_task())

        task = asyncio.create_task(later(), name=f"retry-{username}")
        self.delayed_tasks.add(task)

    def record_chest(self, username: str, event: Any, kind: str) -> None:
        row = self._ensure_row(username)
        info = getattr(event, "envelope_info", None)
        if info is None:
            info = event
        envelope_id = raw_field(info, "envelope_id", "envelopeId", "id")
        business_type = raw_field(info, "business_type", "businessType")
        coins = as_int(raw_field(info, "diamond_count", "diamondCount", "coin_count", "total_coins", "coins"))
        recipient_count = as_int(raw_field(info, "people_count", "peopleCount", "recipient_count", "count"))
        unpack_at = as_int(raw_field(info, "unpack_at", "unpackAt", "open_at", "openAt"))
        sender = raw_field(info, "send_user_name", "sendUserName", "sender_name", "nickname")

        # Hide/update frames may contain only an ID and no chest payload.
        # Do not notify those as a newly discovered chest.
        has_chest_payload = any(value is not None and value > 0 for value in (coins, recipient_count, unpack_at))
        if not has_chest_payload:
            self.log(f"Bỏ qua envelope frame thiếu dữ liệu rương mới tại @{username}.", "DEBUG")
            return

        details = event_summary(event)
        dedupe_seed = f"{username.lower()}|{envelope_id or details}"
        dedupe_key = hashlib.sha1(dedupe_seed.encode("utf-8", "ignore")).hexdigest()
        stamp_dt = now_dt()
        previous = self._event_dedupe.get(dedupe_key)
        if previous and stamp_dt - previous < timedelta(minutes=10):
            return
        self._event_dedupe[dedupe_key] = stamp_dt
        self._event_dedupe = {k: v for k, v in self._event_dedupe.items() if stamp_dt - v < timedelta(minutes=30)}

        chest_uuid = uuid.uuid4().hex
        open_at_ms = unpack_at * 1000 if unpack_at and unpack_at > 0 else None
        if coins is not None and recipient_count is not None and recipient_count > 0:
            ratio_whole, ratio_remainder = divmod(coins, recipient_count)
        else:
            ratio_whole, ratio_remainder = None, None
        ratio_text = (
            f"{ratio_whole} xu/suất" + (f" (dư {ratio_remainder} xu)" if ratio_remainder else "")
            if ratio_whole is not None else "Chưa đủ dữ liệu"
        )
        item = {
            "id": chest_uuid,
            "time": stamp_dt.isoformat(timespec="milliseconds"),
            "username": username,
            "kind": kind,
            "envelope_id": str(envelope_id) if envelope_id is not None else None,
            "dedupe_key": dedupe_key,
            "business_type": business_type,
            "coins": coins,
            "recipient_count": recipient_count,
            "average_per_recipient_integer": ratio_whole,
            "ratio": ratio_whole,
            "ratio_remainder": ratio_remainder,
            "ratio_text": ratio_text,
            "ratio_kind": "integer_quotient_and_remainder_not_probability",
            "sender": str(sender) if sender is not None else None,
            "unpack_at": unpack_at,
            "open_at_ms": open_at_ms,
            "timer_precision": "seconds_from_upstream" if open_at_ms else "unavailable",
            "timer_url": build_timer_url(chest_uuid),
            "details": details,
            "url": f"https://www.tiktok.com/@{username}/live",
        }
        self.events.appendleft(item)
        self.chests_by_id[chest_uuid] = item
        row["chest_count"] += 1
        row["last_chest"] = item["time"]
        row["last_chest_kind"] = kind
        row["status"] = "🎁 ĐÃ PHÁT HIỆN RƯƠNG"
        row["error"] = None
        try:
            with EVENTS_FILE.open("a", encoding="utf-8") as file:
                file.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")
        except OSError as exc:
            self.log(f"Không ghi được events.jsonl: {exc}", "WARN")
        self.log(
            f"🎁 {kind} tại @{username} • {coins if coins is not None else '?'} xu / "
            f"{recipient_count if recipient_count is not None else '?'} suất • timer={item['timer_url']}",
            "CHEST",
        )
        try:
            task = asyncio.create_task(self._send_telegram(item), name=f"telegram-chest-{chest_uuid}")
            self.telegram_tasks.add(task)
            task.add_done_callback(self.telegram_tasks.discard)
        except RuntimeError:
            self.log("Không tạo được tác vụ Telegram: chưa có event loop.", "WARN")

    async def _on_connect(self, username: str, event: Any) -> None:
        row = self._ensure_row(username)
        row["connected"] = True
        row["connected_at"] = now_text()
        row["last_checked"] = now_text()
        row["last_packet"] = now_text()
        row["room_id"] = field_value(event, "room_id")
        row["error"] = None
        row["status"] = "ĐÃ KẾT NỐI • ĐANG NGHE RƯƠNG"
        self.log(f"WebSocket OK @{username} • room_id={row['room_id'] or 'N/A'}", "CONNECT")

    async def _on_ws_response(self, username: str, event: Any) -> None:
        row = self._ensure_row(username)
        raw = getattr(event, "raw", None)
        messages = getattr(raw, "messages", None) if raw is not None else None
        try:
            n_messages = len(messages) if messages is not None else 0
        except TypeError:
            n_messages = 0
        row["ws_batches"] += 1
        row["webcast_messages"] += n_messages
        # Inspect raw Webcast method names too. This is diagnostic only: a raw
        # name containing Envelope is a candidate, not a confirmed chest.
        methods: list[str] = []
        if messages is not None:
            with contextlib.suppress(TypeError):
                for message in messages:
                    method = field_value(message, "method", "type", "message_type")
                    if method is not None:
                        method_text = str(method)[:100]
                        methods.append(method_text)
                        row["event_type_counts"][method_text] = row["event_type_counts"].get(method_text, 0) + 1
                        if "envelope" in method_text.lower() or "redenvelop" in method_text.lower():
                            row["envelope_candidates"] += 1
        if methods:
            row["last_event_type"] = ", ".join(methods[-4:])
        row["last_packet"] = now_text()
        row["last_checked"] = row["last_packet"]
        if row["connected"] and row["chest_count"] == 0:
            row["status"] = "ĐANG NGHE • CHƯA THẤY RƯƠNG"

    async def _monitor_one(self, username: str, slot: int) -> int:
        key = username.lower()
        row = self._ensure_row(username, "AUTO" if key in self.auto_names else "MANUAL")
        # TikTokLive snapshots the signing API key into each client's own
        # signer during construction; this allows two keys to be alternated
        # safely across concurrent sessions.
        sign_key = None
        if self.sign_keys:
            sign_key = self.sign_keys[self.sign_key_counter % len(self.sign_keys)]
            self.sign_key_counter += 1
        client_kwargs: dict[str, Any] = {"unique_id": username}
        if sign_key:
            client_kwargs["web_kwargs"] = {"signer_kwargs": {"sign_api_key": sign_key}}
        client = TikTokLiveClient(**client_kwargs)
        self.clients[key] = client
        row["connected"] = False
        row["status"] = "ĐANG BẮT TAY WEBSOCKET"
        row["error"] = None
        row["last_checked"] = now_text()

        async def on_connect(event: Any) -> None:
            await self._on_connect(username, event)

        async def on_packet(event: Any) -> None:
            await self._on_ws_response(username, event)

        async def on_envelope(event: Any) -> None:
            self.record_chest(username, event, "RƯƠNG / ENVELOPE")

        async def on_superfan_box(event: Any) -> None:
            self.record_chest(username, event, "SUPER FAN BOX")

        async def on_unknown(event: Any) -> None:
            row["unknown_messages"] += 1
            summary = event_summary(event)
            row["unknown_example"] = summary[:600]
            if "envelope" in summary.lower() or "redenvelop" in summary.lower():
                row["envelope_candidates"] += 1
                self.log(f"UnknownEvent có marker envelope tại @{username}; cần cập nhật parser, chưa tính là rương xác nhận.", "WARN")

        async def on_disconnect(event: Any) -> None:
            row["connected"] = False
            if self.running:
                row["status"] = "WEBSOCKET ĐÃ NGẮT"

        async def on_live_end(event: Any) -> None:
            row["connected"] = False
            row["status"] = "LIVE ĐÃ KẾT THÚC"

        # Register every listener BEFORE start/connect. The first signed
        # WebSocket payload can already contain the chest event.
        client.add_listener(ConnectEvent, on_connect)
        client.add_listener(WebsocketResponseEvent, on_packet)
        client.add_listener(EnvelopeEvent, on_envelope)
        client.add_listener(SuperFanBoxEvent, on_superfan_box)
        client.add_listener(UnknownEvent, on_unknown)
        client.add_listener(DisconnectEvent, on_disconnect)
        client.add_listener(LiveEndEvent, on_live_end)

        try:
            # Small start spacing protects the public signing endpoint from a
            # burst of ten simultaneous signature requests, while keeping ten
            # WebSocket sessions alive concurrently once connected.
            async with self.connect_lock:
                wait_for = 0.9 - (asyncio.get_running_loop().time() - self.last_connect_start)
                if wait_for > 0:
                    await asyncio.sleep(wait_for)
                self.last_connect_start = asyncio.get_running_loop().time()
            await client.connect(process_connect_events=True, compress_ws_events=True, fetch_live_check=True)
            return self.retry_seconds
        finally:
            row["connected"] = False
            with contextlib.suppress(Exception):
                if getattr(client, "connected", False):
                    await asyncio.wait_for(client.disconnect(), timeout=8)
            with contextlib.suppress(Exception):
                close = getattr(client, "close", None)
                if close:
                    result = close()
                    if asyncio.iscoroutine(result):
                        await result
            self.clients.pop(key, None)

    async def _worker(self, slot: int) -> None:
        assert self.queue is not None
        while self.running:
            try:
                username = await asyncio.wait_for(self.queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            key = username.lower()
            self.queued.discard(key)
            if key in self.active or not self.running:
                self.queue.task_done()
                continue
            self.active.add(key)
            retry_after = self.retry_seconds
            try:
                self.log(f"Slot {slot}: mở phiên LIVE @{username}")
                retry_after = await self._monitor_one(username, slot)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"
                row = self._ensure_row(username)
                row["connected"] = False
                row["error"] = message[:360]
                if "UserOfflineError" in type(exc).__name__ or "UserOfflineError" in message:
                    row["status"] = "OFFLINE • SẼ KIỂM TRA LẠI"
                    retry_after = max(self.retry_seconds, 60)
                elif "SignatureRateLimitError" in type(exc).__name__:
                    row["status"] = "BỊ GIỚI HẠN KÝ • CHỜ THỬ LẠI"
                    value = getattr(exc, "retry_after", None)
                    with contextlib.suppress(TypeError, ValueError):
                        retry_after = max(self.retry_seconds, min(300, int(value)))
                else:
                    row["status"] = "LỖI KẾT NỐI • SẼ THỬ LẠI"
                    retry_after = max(15, self.retry_seconds)
                self.log(f"@{username}: {message}", "ERROR")
            finally:
                self.active.discard(key)
                self.queue.task_done()
            if self.running:
                self._schedule_requeue(username, retry_after)

    async def _launch_discovery_browser(self) -> None:
        from playwright.async_api import async_playwright

        self.playwright = await async_playwright().start()
        headless = os.environ.get("HEADLESS", "1").strip().lower() in ("1", "true", "yes", "on")
        if not headless:
            self.log("HEADLESS đang tắt; Render Cloud vẫn cần Chromium headless, chuyển về headless=True.", "WARN")
            headless = True
        launch_options: dict[str, Any] = {
            "user_data_dir": str(PROFILE_DIR),
            "headless": True,
            "no_viewport": True,
            "args": ["--disable-blink-features=AutomationControlled", "--disable-notifications", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--disable-background-networking", "--disable-extensions", "--no-zygote"],
        }
        self.log("Chạy discovery bằng Chromium headless trên Render Cloud.", "DISCOVERY")
        self.browser_context = await self.playwright.chromium.launch_persistent_context(**launch_options)
        pages = self.browser_context.pages
        self.discovery_page = pages[0] if pages else await self.browser_context.new_page()
        await self.discovery_page.goto("https://www.tiktok.com/live", wait_until="domcontentloaded", timeout=60000)
        await self.discovery_page.wait_for_timeout(7000)
        self.log("Đã mở TikTok LIVE feed bằng Chromium headless trên Render. Nếu TikTok chặn bằng CAPTCHA/đăng nhập, dashboard sẽ báo lỗi; không có cửa sổ desktop để thao tác.", "DISCOVERY")

    async def _extract_feed_usernames(self) -> list[str]:
        page = self.discovery_page
        if page is None:
            return []
        raw_links: list[str] = []
        try:
            raw_links = await page.locator("a[href]").evaluate_all("els => els.map(a => a.href)")
        except Exception:
            pass
        found: list[str] = []
        seen: set[str] = set()
        for href in raw_links:
            match = re.search(r"tiktok\.com/@([A-Za-z0-9._]{1,50})/live(?:[/?#]|$)", str(href), re.I)
            if match:
                name = match.group(1)
                if name.lower() not in seen:
                    seen.add(name.lower())
                    found.append(name)
        # Fallback to LIVE routes present in the rendered document, but never
        # infer usernames from plain comments or unrelated text.
        try:
            html = await page.locator("body").inner_html()
            for match in re.finditer(r"/@([A-Za-z0-9._]{1,50})/live(?:[/?#\"'&]|$)", html, re.I):
                name = match.group(1)
                if name.lower() not in seen:
                    seen.add(name.lower())
                    found.append(name)
        except Exception:
            pass
        return found[:500]

    async def _discovery_loop(self) -> None:
        try:
            await self._launch_discovery_browser()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.discovery_error = f"{type(exc).__name__}: {exc}"
            self.log(f"Không mở được Chromium headless / TikTok LIVE feed: {self.discovery_error}", "ERROR")
            return

        empty_rounds = 0
        while self.running and self.auto_discovery:
            try:
                names = await self._extract_feed_usernames()
                self.discovery_rounds += 1
                self.discovery_last_at = now_text()
                added = self.add_discovered(names)
                empty_rounds = 0 if names else empty_rounds + 1
                if names and added == 0 and self.discovery_rounds % 10 == 0:
                    self.log(f"Feed có {len(names)} username LIVE đã biết; đang tiếp tục cuộn tìm phòng mới.", "DISCOVERY")
                await self.discovery_page.evaluate("""() => {
                    const step = Math.max(700, Math.floor(window.innerHeight * 0.82));
                    window.scrollBy(0, step);
                    for (const el of document.querySelectorAll('*')) {
                        if (el.scrollHeight > el.clientHeight + 500 && el.clientHeight > 250) {
                            el.scrollTop = Math.min(el.scrollTop + step, el.scrollHeight);
                        }
                    }
                }""")
                await self.discovery_page.wait_for_timeout(1800)
                # The feed sometimes stops loading after enough scrolling.
                # Refresh periodically to get a new set of current LIVE cards.
                if self.discovery_rounds % 18 == 0:
                    await self.discovery_page.reload(wait_until="domcontentloaded", timeout=60000)
                    await self.discovery_page.wait_for_timeout(5000)
                if empty_rounds == 8:
                    self.log("Chưa đọc được link /@username/live từ feed. Kiểm tra log Chromium headless: TikTok có thể yêu cầu đăng nhập/xác minh hoặc chặn feed máy chủ.", "WARN")
                    empty_rounds = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.discovery_error = f"{type(exc).__name__}: {exc}"
                self.log(f"Lỗi khi đọc LIVE feed: {self.discovery_error}", "ERROR")
                await asyncio.sleep(5)

    async def start(self, usernames: list[str], auto_discovery: bool, concurrency: int, retry_seconds: int) -> None:
        if self.running:
            raise HTTPException(status_code=409, detail="Radar đang chạy rồi.")
        manual = self.add_manual_users(usernames)
        if not auto_discovery and not manual:
            raise HTTPException(status_code=400, detail="Bật Tự tìm LIVE hoặc nhập ít nhất một username.")
        self.running = True
        self.auto_discovery = auto_discovery
        self.concurrency = min(MAX_CONCURRENCY, max(1, concurrency))
        self.retry_seconds = max(10, min(300, retry_seconds))
        self.started_at = now_text()
        self.queue = asyncio.Queue()
        self.queued.clear()
        self.active.clear()
        self.discovery_error = None
        self.last_connect_start = 0.0

        # Reuse the locally stored discoveries, then keep discovering new ones.
        initial: dict[str, str] = {}
        if auto_discovery:
            initial.update(self.auto_names)
        for name in manual:
            initial[name.lower()] = name
        for name in initial.values():
            self._enqueue(name)

        self.worker_tasks = [
            asyncio.create_task(self._worker(i + 1), name=f"chest-radar-slot-{i + 1}")
            for i in range(self.concurrency)
        ]
        if auto_discovery:
            self.discovery_task = asyncio.create_task(self._discovery_loop(), name="tiktok-live-discovery")
        self.log(
            f"BẮT ĐẦU • tối đa {self.concurrency} phiên LIVE song song • "
            f"tự tìm LIVE={'BẬT' if auto_discovery else 'TẮT'} • đăng ký EnvelopeEvent + SuperFanBoxEvent.",
            "START",
        )

    async def stop(self) -> None:
        if not self.running and not self.worker_tasks and not self.discovery_task:
            return
        self.running = False
        all_tasks = list(self.worker_tasks)
        self.worker_tasks.clear()
        if self.discovery_task:
            all_tasks.append(self.discovery_task)
            self.discovery_task = None
        all_tasks.extend(self.delayed_tasks)
        self.delayed_tasks.clear()
        for task in all_tasks:
            task.cancel()
        if all_tasks:
            await asyncio.gather(*all_tasks, return_exceptions=True)
        for client in list(self.clients.values()):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.disconnect(), timeout=5)
            with contextlib.suppress(Exception):
                close = getattr(client, "close", None)
                if close:
                    result = close()
                    if asyncio.iscoroutine(result):
                        await result
        self.clients.clear()
        if self.browser_context:
            with contextlib.suppress(Exception):
                await self.browser_context.close()
            self.browser_context = None
        if self.playwright:
            with contextlib.suppress(Exception):
                await self.playwright.stop()
            self.playwright = None
        for row in self.rows.values():
            if row["connected"] or row["status"] in ("ĐANG BẮT TAY WEBSOCKET", "ĐÃ PHÁT HIỆN • CHỜ SLOT"):
                row["connected"] = False
                row["status"] = "ĐÃ DỪNG"
        self.queued.clear()
        self.active.clear()
        self.log("Đã dừng toàn bộ worker giới hạn theo gói Render, WebSocket và Chromium headless discovery.", "STOP")

    def state(self) -> dict[str, Any]:
        rows = []
        for source_row in self.rows.values():
            row = dict(source_row)
            last_packet = parse_time(row.get("last_packet"))
            if row.get("connected") and last_packet:
                age = max(0, int((now_dt() - last_packet).total_seconds()))
                row["packet_age_seconds"] = age
                row["stream_health"] = "CÓ DỮ LIỆU" if age <= 40 else "LUỒNG ÍT DỮ LIỆU"
            else:
                row["packet_age_seconds"] = None
                row["stream_health"] = "CHƯA KẾT NỐI"
            rows.append(row)
        rows.sort(key=lambda r: (r["chest_count"] == 0, not r["connected"], r["username"].lower()))
        connected = sum(1 for r in rows if r["connected"])
        return {
            "running": self.running,
            "auto_discovery": self.auto_discovery,
            "started_at": self.started_at,
            "concurrency": self.concurrency,
            "retry_seconds": self.retry_seconds,
            "telegram": {
                "configured": bool(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() and os.environ.get("TELEGRAM_CHAT_ID", "").strip()),
                "sent": self.telegram_sent,
                "error": self.telegram_error,
            },
            "signing": {"configured_keys": len(self.sign_keys), "strategy": "round-robin per client"},
            "rows": rows,
            "events": list(self.events),
            "logs": list(self.logs),
            "discovery": {
                "rounds": self.discovery_rounds,
                "total": self.discovery_total,
                "last_at": self.discovery_last_at,
                "error": self.discovery_error,
            },
            "counts": {
                "targets": len(rows),
                "connected": connected,
                "connecting": sum(1 for r in rows if "BẮT TAY" in str(r["status"])),
                "queued": len(self.queued),
                "ws_batches": sum(r["ws_batches"] for r in rows),
                "webcast_messages": sum(r["webcast_messages"] for r in rows),
                "unknown_messages": sum(r["unknown_messages"] for r in rows),
                "chests": sum(r["chest_count"] for r in rows),
            },
        }


radar = Radar()
app = FastAPI(title="TikTok Chest Radar Cloud", version="10.0.0")
security = HTTPBasic(auto_error=False)


def require_dashboard_auth(credentials: HTTPBasicCredentials | None = Depends(security)) -> None:
    expected = os.environ.get("DASHBOARD_PASSWORD", "").strip()
    if not expected:
        return
    supplied = credentials.password if credentials else ""
    if not secrets.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Cần mật khẩu dashboard.", headers={"WWW-Authenticate": "Basic"})


@app.get("/health")
@app.get("/keepalive")
async def health() -> dict[str, Any]:
    """Public, read-only heartbeat endpoint for external uptime monitors."""
    connected = sum(1 for row in radar.rows.values() if row.get("connected"))
    return {
        "ok": True,
        "service": "TikTok Chest Radar Cloud",
        "version": "10.0.0",
        "running": radar.running,
        "connected_live_sessions": connected,
        "max_live_sessions": MAX_CONCURRENCY,
        "headless": os.environ.get("HEADLESS", "1").lower() in ("1", "true", "yes"),
        "time": now_text(),
    }


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_dashboard_auth)])
async def home() -> str:
    return HTML


@app.get("/api/state", dependencies=[Depends(require_dashboard_auth)])
async def get_state() -> dict[str, Any]:
    return radar.state()


@app.post("/api/users", dependencies=[Depends(require_dashboard_auth)])
async def save_users(body: UsersRequest) -> dict[str, Any]:
    names = radar.add_manual_users(body.usernames)
    if radar.running:
        for name in names:
            radar._enqueue(name)
    return {"ok": True, "count": len(names), "usernames": names}


@app.post("/api/start", dependencies=[Depends(require_dashboard_auth)])
async def start_scan(body: StartRequest) -> dict[str, Any]:
    if not radar.running:
        await radar.start(body.usernames, body.auto_discovery, body.concurrency, body.retry_seconds)
    return {"ok": True, "already_running": radar.running, "concurrency": radar.concurrency, "auto_discovery": radar.auto_discovery}


@app.post("/api/stop", dependencies=[Depends(require_dashboard_auth)])
async def stop_scan() -> dict[str, bool]:
    await radar.stop()
    return {"ok": True}


@app.post("/api/test-telegram", dependencies=[Depends(require_dashboard_auth)])
async def test_telegram() -> dict[str, Any]:
    if not (os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() and os.environ.get("TELEGRAM_CHAT_ID", "").strip()):
        raise HTTPException(status_code=400, detail="Thiếu TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID trong biến môi trường.")
    task = radar.test_telegram()
    await task
    if radar.telegram_error:
        raise HTTPException(status_code=502, detail=radar.telegram_error)
    return {"ok": True, "sent": radar.telegram_sent}


@app.get("/chest/{chest_id}", response_class=HTMLResponse)
async def chest_timer(chest_id: str) -> str:
    item = radar.chests_by_id.get(chest_id)
    if not item:
        raise HTTPException(status_code=404, detail="Không tìm thấy sự kiện rương này.")
    title = html_escape(f"Rương LIVE @{item.get('username', 'unknown')}")
    username = html_escape(str(item.get("username", "unknown")))
    coins = html_escape(str(item.get("coins") if item.get("coins") is not None else "Chưa rõ"))
    people = html_escape(str(item.get("recipient_count") if item.get("recipient_count") is not None else "Chưa rõ"))
    live_url = html_escape(str(item.get("url", "#")), quote=True)
    target = as_int(item.get("open_at_ms")) or 0
    precision = "Mốc thời gian do TikTok gửi có độ phân giải theo giây; đồng hồ cập nhật hiển thị mili giây." if target else "Sự kiện này không chứa thời điểm mở rương."
    return f'''<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title><style>
    *{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:grid;place-items:center;background:radial-gradient(circle at top,#183955,#07101c 65%);color:#eef6ff;font:16px Segoe UI,Arial}}.card{{width:min(94vw,650px);padding:30px;border:1px solid #2d4a69;border-radius:24px;background:#0d1b2dcc;box-shadow:0 25px 80px #0007}}.brand{{color:#62e5e9;font-weight:900;letter-spacing:2px;font-size:12px}}h1{{font-size:26px;margin:12px 0}}.timer{{font-variant-numeric:tabular-nums;font-size:clamp(38px,9vw,68px);font-weight:900;letter-spacing:1px;color:#ffdc86;text-align:center;margin:28px 0}}.state{{text-align:center;color:#9eb7d3}}.live-button{{display:flex;justify-content:center;align-items:center;gap:9px;margin:20px 0;padding:15px 18px;border-radius:14px;background:linear-gradient(110deg,#20d47a,#119b59);color:#041b10;text-decoration:none;font-weight:900;letter-spacing:.3px;box-shadow:0 10px 26px #10b96a44}}.grid{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}.tile{{background:#091525;border:1px solid #263d59;border-radius:14px;padding:14px}}.label{{font-size:11px;color:#88a4c3}}.value{{font-size:22px;font-weight:800;margin-top:5px}}a{{color:#63e8e9}}.note{{font-size:12px;line-height:1.6;color:#8da5c0;margin-top:20px}}@media(max-width:450px){{.card{{padding:19px}}}}</style></head><body><main class="card"><div class="brand">VAN HAI - TIK · CHEST TIMER</div><h1>🎁 {title}</h1><div class="timer" id="timer">--:--:--.---</div><div class="state" id="state">Đang đồng bộ thời gian…</div><a class="live-button" href="{live_url}" target="_blank" rel="noreferrer">🟩 ↗ MỞ PHÒNG LIVE</a><div class="grid"><div class="tile"><div class="label">SỐ XU TRONG RƯƠNG</div><div class="value">{coins}</div></div><div class="tile"><div class="label">SỐ NGƯỜI NHẬN</div><div class="value">{people}</div></div></div><p>🔴 LIVE <b>@{username}</b> · <a href="{live_url}" target="_blank" rel="noreferrer">Mở LIVE</a></p><div class="note">{precision}<br>Đồng hồ này chỉ hiển thị mốc thời gian được cung cấp trong Webcast; không tự suy đoán thời gian nếu TikTok không gửi trường mở rương.</div></main><script>
    const target={target};const timer=document.getElementById('timer');const state=document.getElementById('state');
    function frame(){{if(!target){{timer.textContent='--:--:--.---';state.textContent='Không có mốc mở rương trong dữ liệu';return;}}const left=target-Date.now();if(left<=0){{timer.textContent='00:00:00.000';state.textContent='ĐÃ ĐẾN MỐC MỞ RƯƠNG';return;}}const ms=Math.floor(left%1000);const total=Math.floor(left/1000);const h=Math.floor(total/3600);const m=Math.floor((total%3600)/60);const s=total%60;timer.textContent=[h,m,s].map(v=>String(v).padStart(2,'0')).join(':')+'.'+String(ms).padStart(3,'0');state.textContent='Còn lại đến thời điểm mở rương';requestAnimationFrame(frame);}}
    if(target)requestAnimationFrame(frame);else frame();</script></body></html>'''


@app.on_event("startup")
async def on_startup() -> None:
    # Render-only mode: start discovery + configured LIVE WebSocket workers automatically.
    auto_start = os.environ.get("AUTO_START", "1").strip().lower() in ("1", "true", "yes", "on")
    if auto_start:
        concurrency = min(MAX_CONCURRENCY, max(1, as_int(os.environ.get("SCAN_CONCURRENCY", str(MAX_CONCURRENCY))) or MAX_CONCURRENCY))
        retry_seconds = max(10, min(300, as_int(os.environ.get("RETRY_SECONDS", "30")) or 30))
        await radar.start([], True, concurrency, retry_seconds)
        radar.log("CLOUD AUTO-START: scanner chạy trên Render headless, không cần Windows/Chrome giao diện.", "START")


@app.on_event("shutdown")
async def on_shutdown() -> None:
    await radar.stop()


HTML = r'''<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>TikTok Chest Radar Cloud v10 Free · Telegram + Render</title>
<style>
:root{color-scheme:dark;--bg:#070c15;--panel:#101b2b;--panel2:#0b1421;--line:#263a53;--text:#eaf3ff;--muted:#91a7c1;--cyan:#5de4e8;--green:#55e59a;--gold:#ffd36e;--red:#ff778d;--violet:#9b9cff}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 18% -8%,#17405a 0,transparent 38%),var(--bg);font:14px/1.45 Segoe UI,Arial,sans-serif;color:var(--text)}.wrap{max-width:1500px;margin:auto;padding:24px}.top{display:flex;justify-content:space-between;align-items:center;gap:18px;margin-bottom:20px}.brand{display:flex;gap:14px;align-items:center}.logo{width:50px;height:50px;border-radius:16px;background:linear-gradient(140deg,#23c5d5,#665eff);display:grid;place-items:center;font-size:26px;box-shadow:0 9px 30px #1c98be44}.eyebrow{font-size:10px;letter-spacing:2px;color:var(--cyan);font-weight:800}.title{font-size:25px;font-weight:850}.subtitle{color:var(--muted);font-size:12px}.pill,.tag{border:1px solid var(--line);background:#0d1828;border-radius:999px;padding:8px 13px;color:var(--muted);font-size:12px}.dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--red);margin-right:7px}.dot.on{background:var(--green);box-shadow:0 0 9px #55e59a}.stats{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:14px}.stat,.panel{background:linear-gradient(180deg,#111e30,#0d1726);border:1px solid var(--line);border-radius:16px;box-shadow:0 12px 35px #0002}.stat{padding:15px 17px}.stat-label{color:var(--muted);font-size:11px}.stat-value{font-size:28px;font-weight:850;margin-top:4px}.stat-hint{font-size:10px;color:#7086a2}.layout{display:grid;grid-template-columns:330px 1fr;gap:14px;align-items:start}.panel{padding:17px}.panel-head{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:12px}.panel-title{font-size:14px;font-weight:800}.tag{font-size:9px;letter-spacing:.6px;padding:4px 8px;border-radius:7px}.controls{display:grid;grid-template-columns:1fr 1fr;gap:9px;margin:13px 0}.field label{display:block;color:var(--muted);font-size:10px;margin-bottom:5px}.field input{width:100%;background:#081321;border:1px solid #30445d;color:var(--text);padding:9px;border-radius:9px;outline:none}.switchrow{display:flex;align-items:center;gap:9px;margin:12px 0 8px;color:#dcecff;font-weight:700;font-size:12px}.switchrow input{accent-color:#42d2d9;width:17px;height:17px}.textarea{width:100%;height:106px;resize:vertical;border:1px solid #30445d;border-radius:10px;background:#081321;color:#e8f2ff;padding:11px;font:11px/1.6 Consolas,monospace;outline:none}.hint{color:#839bb7;font-size:10px;margin:6px 0}.btn{border:0;border-radius:10px;padding:10px 12px;font-weight:800;cursor:pointer;transition:.15s}.btn:hover{filter:brightness(1.1);transform:translateY(-1px)}.primary{background:linear-gradient(100deg,#25c9d2,#7180ff);color:#06131d;flex:1}.stop{background:#321c27;color:#ffa4b5;border:1px solid #784054;min-width:82px}.secondary{background:#18283c;color:#c3d6ec;border:1px solid #30465f}.actions{display:flex;gap:8px;margin-top:12px}.full{width:100%;margin-top:8px}.note{border-top:1px solid var(--line);margin-top:15px;padding-top:12px;color:#8da3bd;font-size:10px;line-height:1.65}.note b{color:#e0ecfa}.rightcol{display:grid;gap:13px}.table-wrap{overflow:auto}table{border-collapse:collapse;width:100%;min-width:850px}th{text-align:left;color:#8299b4;font-size:9px;text-transform:uppercase;letter-spacing:.8px;padding:9px;border-bottom:1px solid var(--line)}td{padding:10px 9px;border-bottom:1px solid #1b2b40;font-size:11px;vertical-align:middle}tbody tr:last-child td{border-bottom:0}.user{font-weight:800;color:#edf5ff}.sub{color:#8299b4;font-size:9px;margin-top:3px}.status{display:inline-flex;align-items:center;border-radius:7px;padding:4px 7px;font-size:9px;background:#14263b;color:#a9c6e5;white-space:nowrap}.status.chest{background:#3c2e14;color:#ffdb82;border:1px solid #80632a}.status.err{background:#351c28;color:#ff9eae}.status.off{background:#1b2838;color:#8ca2bb}.status.ok{background:#12362f;color:#88f2c1;border:1px solid #276950}.link{color:var(--cyan);text-decoration:none}.link:hover{text-decoration:underline}.events{display:grid;gap:7px;max-height:260px;overflow:auto}.event{border:1px solid #293d57;background:#0b1523;border-radius:10px;padding:10px 12px;display:grid;grid-template-columns:30px 1fr auto;gap:9px;align-items:center}.event-icon{width:29px;height:29px;border-radius:9px;display:grid;place-items:center;background:#382c16;color:#ffd773}.event-name{font-weight:800;font-size:11px}.event-desc{font-size:9px;color:#90a6bf;margin-top:3px;overflow-wrap:anywhere}.event-time{font-size:9px;color:#8ca1b9;white-space:nowrap}.logs{max-height:160px;overflow:auto;font:10px/1.6 Consolas,monospace}.logline{padding:3px 0;border-bottom:1px solid #17263a;color:#9eb1c8}.logline .time{color:#607995;margin-right:7px}.logline.error{color:#ff9baa}.logline.chest{color:#ffda7b}.logline.discovery{color:#88e6ed}.empty{padding:20px;text-align:center;color:#7c92ad;font-size:11px}.toast{position:fixed;right:20px;bottom:20px;padding:12px 15px;background:#173047;border:1px solid #3f6c8e;border-radius:12px;box-shadow:0 10px 40px #0008;display:none;z-index:9}.foot{text-align:center;color:#526982;font-size:9px;margin:16px 0 4px}.health{font-size:9px;color:#8fa9c4}.health.good{color:#71e8ad}.discoveryline{color:#a9c1db;font-size:10px;line-height:1.6;margin-top:9px}
@media(max-width:1000px){.layout{grid-template-columns:1fr}.stats{grid-template-columns:repeat(3,1fr)}}@media(max-width:650px){.wrap{padding:12px}.top{align-items:flex-start;flex-direction:column}.stats{grid-template-columns:repeat(2,1fr)}.title{font-size:21px}}
</style></head><body><div class="wrap">
<header class="top"><div class="brand"><div class="logo">🎁</div><div><div class="eyebrow">RENDER FREE • LOW-MEMORY MODE</div><div class="title">TIKTOK CHEST RADAR <span style="color:var(--cyan)">CLOUD v10 FREE</span></div><div class="subtitle">RENDER FREE • Headless • Telegram alert • web countdown</div></div></div><div class="pill"><span class="dot" id="runDot"></span><span id="runText">ĐANG DỪNG</span></div></header>
<section class="stats">
 <div class="stat"><div class="stat-label">LIVE TÌM ĐƯỢC</div><div class="stat-value" id="countTargets">0</div><div class="stat-hint">Username từ LIVE feed</div></div>
 <div class="stat"><div class="stat-label">WEBSOCKET ĐÃ KẾT NỐI</div><div class="stat-value" id="countConnected">0/5</div><div class="stat-hint">Phiên LIVE đang nghe</div></div>
 <div class="stat"><div class="stat-label">GÓI WEBSOCKET</div><div class="stat-value" id="countBatches">0</div><div class="stat-hint">Response batch đã nhận</div></div>
 <div class="stat"><div class="stat-label">WEBCAST MESSAGES</div><div class="stat-value" id="countMessages">0</div><div class="stat-hint">Message đã parse trong packet</div></div>
 <div class="stat"><div class="stat-label">RƯƠNG PHÁT HIỆN</div><div class="stat-value" id="countChests">0</div><div class="stat-hint">Envelope + Super Fan Box</div></div>
</section>
<div class="layout"><aside class="panel">
 <div class="panel-head"><div class="panel-title">Cấu hình quét</div><span class="tag">TỰ ĐỘNG</span></div>
 <label class="switchrow"><input type="checkbox" id="autoDiscovery" checked> TỰ TÌM LIVE TRÊN TIKTOK</label>
 <div class="hint">Render Free có 512 MB RAM. Bản này cấu hình tối đa 5 LIVE WebSocket song song cùng Chromium headless; nếu RAM tăng cao hoặc service restart, giảm xuống 2–3 phiên. Dùng cron bên ngoài gọi /keepalive mỗi 10 phút để hạn chế sleep; cron không ngăn Render restart hoặc hết 750 giờ miễn phí.</div>
 <div class="controls"><div class="field"><label>PHIÊN LIVE ĐỒNG THỜI</label><input id="concurrency" type="number" min="1" max="5" value="5"></div><div class="field"><label>THỬ LẠI (GIÂY)</label><input id="retry" type="number" min="10" max="300" value="30"></div></div>
 <div class="panel-head" style="margin-top:15px"><div class="panel-title">Danh sách bổ sung (tùy chọn)</div><span class="tag">KHÔNG BẮT BUỘC</span></div>
 <textarea class="textarea" id="usernames" spellcheck="false" placeholder="Để trống để bot tự tìm LIVE&#10;Có thể dán username/link nếu muốn ưu tiên một vài phòng"></textarea>
 <div class="actions"><button class="btn primary" id="startBtn">▶ BẮT ĐẦU TỰ QUÉT</button><button class="btn stop" id="stopBtn">■ DỪNG</button></div>
 <button class="btn secondary full" id="notifyBtn">Bật thông báo trình duyệt</button>
 <button class="btn secondary full" id="telegramTestBtn">Gửi thử Telegram</button>
 <div class="discoveryline" id="telegramInfo">Telegram: chưa kiểm tra cấu hình.</div>
 <div class="discoveryline" id="signInfo">Signing keys: chưa đọc cấu hình.</div>
 <div class="discoveryline" id="discoveryInfo">Auto Discovery: chưa chạy.</div>
 <div class="note"><b>Không báo rương giả:</b> chỉ đánh dấu khi WebSocket nhận <b>EnvelopeEvent</b> hoặc <b>SuperFanBoxEvent</b>. Không dò từ khóa trong comment.<br><br><b>Kiểm tra sâu:</b> listener được đăng ký trước khi connect; bật xử lý payload đầu tiên; theo dõi số WebSocket batch và Webcast message để biết luồng có dữ liệu thật hay không.<br><br><b>Đọc trạng thái đúng:</b> “Đã kết nối • chưa thấy rương” không có nghĩa phòng chắc chắn không có rương; có thể sự kiện đã gửi trước lúc bot vào hoặc TikTok không phát lại cho người vào sau.</div>
 </aside><main class="rightcol">
  <section class="panel"><div class="panel-head"><div class="panel-title">5 phiên giám sát LIVE (Free)</div><span class="tag" id="rowCount">0 USERS</span></div><div class="table-wrap"><table><thead><tr><th>LIVE / USER</th><th>Kết nối</th><th>Luồng</th><th>WS batch</th><th>Messages</th><th>Rương</th><th>Gần nhất</th></tr></thead><tbody id="usersBody"><tr><td colspan="7" class="empty">Bật tự tìm LIVE rồi bắt đầu quét.</td></tr></tbody></table></div></section>
  <section class="panel"><div class="panel-head"><div class="panel-title">Sự kiện rương vừa nhận</div><span class="tag" id="eventCount">0 EVENTS</span></div><div class="events" id="events"><div class="empty">Chưa nhận được EnvelopeEvent.</div></div></section>
  <section class="panel"><div class="panel-head"><div class="panel-title">Nhật ký kỹ thuật</div><span class="tag">CONNECTION / DISCOVERY / ERRORS</span></div><div class="logs" id="logs"><div class="empty">Đang chờ hoạt động...</div></div></section>
 </main></div><div class="foot">RADAR CLOUD DASHBOARD • TELEGRAM ALERTS • 5 FREE LIVE SLOTS • Không cần Windows • Không tự động claim / tương tác tài khoản</div></div><div class="toast" id="toast"></div>
<script>
let previousEventIds=new Set(), notificationEnabled=false, firstLoad=true;
const $=id=>document.getElementById(id);
function toast(msg){const el=$('toast');el.textContent=msg;el.style.display='block';setTimeout(()=>el.style.display='none',2800)}
function fmt(v){if(!v)return '—';try{return new Date(v).toLocaleTimeString('vi-VN')}catch{return v}}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function stClass(s){if(String(s).includes('RƯƠNG'))return 'chest';if(String(s).includes('LỖI')||String(s).includes('GIỚI HẠN'))return 'err';if(String(s).includes('OFFLINE')||String(s).includes('DỪNG'))return 'off';if(String(s).includes('KẾT NỐI')||String(s).includes('ĐANG NGHE'))return 'ok';return ''}
async function refresh(){try{const r=await fetch('/api/state');const d=await r.json();
 $('countTargets').textContent=d.counts.targets;$('countConnected').textContent=d.counts.connected+'/'+d.concurrency;$('countBatches').textContent=d.counts.ws_batches;$('countMessages').textContent=d.counts.webcast_messages;$('countChests').textContent=d.counts.chests;$('rowCount').textContent=d.rows.length+' USERS';$('eventCount').textContent=d.events.length+' EVENTS';$('runDot').className='dot'+(d.running?' on':'');$('runText').textContent=d.running?'ĐANG QUÉT':'ĐANG DỪNG';
 const di=d.discovery||{};$('discoveryInfo').textContent=`Auto Discovery: ${d.auto_discovery?'BẬT':'TẮT'} • ${di.total||0} phát hiện • ${di.rounds||0} vòng cuộn • lần đọc gần nhất ${fmt(di.last_at)}${di.error?' • lỗi: '+di.error:''}`;
 const tg=d.telegram||{};$('telegramInfo').textContent=`Telegram: ${tg.configured?'ĐÃ CẤU HÌNH':'CHƯA CẤU HÌNH'} • gửi thành công ${tg.sent||0}${tg.error?' • lỗi: '+tg.error:''}`;
 const sk=d.signing||{};$('signInfo').textContent=`Signing API keys: ${sk.configured_keys||0}/2 • ${sk.strategy||'—'}`;
 $('usersBody').innerHTML=d.rows.length?d.rows.map(x=>`<tr><td><div class="user">@${esc(x.username)}</div><div class="sub">${x.source==='AUTO'?'TỰ TÌM':'THỦ CÔNG'} • room ${esc(x.room_id||'—')}</div><div class="sub"><a class="link" href="https://www.tiktok.com/@${encodeURIComponent(x.username)}/live" target="_blank" rel="noreferrer">Mở LIVE ↗</a></div></td><td><span class="status ${stClass(x.status)}">${esc(x.status)}</span>${x.error?`<div class="sub">${esc(x.error)}</div>`:''}</td><td><span class="health ${x.stream_health==='CÓ DỮ LIỆU'?'good':''}">${esc(x.stream_health)}</span><div class="sub">${x.packet_age_seconds==null?'Chưa có packet':x.packet_age_seconds+' giây trước'}</div></td><td>${x.ws_batches}</td><td>${x.webcast_messages}<div class="sub">unknown ${x.unknown_messages} • envelope candidates ${x.envelope_candidates||0}</div><div class="sub">${esc(x.last_event_type||'')}</div></td><td><b>${x.chest_count}</b></td><td>${fmt(x.last_chest||x.last_packet||x.connected_at)}</td></tr>`).join(''):'<tr><td colspan="7" class="empty">Chưa có LIVE nào được phát hiện từ feed.</td></tr>';
 $('events').innerHTML=d.events.length?d.events.map(e=>`<div class="event"><div class="event-icon">🎁</div><div><div class="event-name">${esc(e.kind)} • @${esc(e.username)}</div><div class="event-desc">ID ${esc(e.envelope_id||'không có')} • business_type ${esc(e.business_type??'không rõ')} • coins ${esc(e.coins??'—')} • số người ${esc(e.recipient_count??'—')} • Ratio ${esc(e.ratio_text||'Chưa đủ dữ liệu')}</div><div class="event-desc"><a class="link" href="${esc(e.url)}" target="_blank" rel="noreferrer">Mở phòng LIVE ↗</a> · <a class="link" href="${esc(e.timer_url||'#')}" target="_blank" rel="noreferrer">Đếm ngược ↗</a></div></div><div class="event-time">${fmt(e.time)}</div></div>`).join(''):'<div class="empty">Chưa có sự kiện rương được gửi tới các phiên đang nghe.</div>';
 $('logs').innerHTML=d.logs.map(l=>`<div class="logline ${l.level==='ERROR'?'error':l.level==='CHEST'?'chest':l.level==='DISCOVERY'?'discovery':''}"><span class="time">${fmt(l.time)}</span>[${esc(l.level)}] ${esc(l.message)}</div>`).join('');
 if(!firstLoad&&notificationEnabled&&'Notification'in window&&Notification.permission==='granted'){for(const e of [...d.events].reverse()){if(!previousEventIds.has(e.id)){new Notification('TikTok có sự kiện rương!',{body:`@${e.username} • ${e.kind}`});}}}
 previousEventIds=new Set(d.events.map(e=>e.id));firstLoad=false;
 }catch(e){$('runText').textContent='MẤT KẾT NỐI DASHBOARD'}}
async function post(url,body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});const d=await r.json();if(!r.ok)throw new Error(d.detail||'Yêu cầu thất bại');return d}
$('startBtn').onclick=async()=>{try{const raw=$('usernames').value.split(/[\n,;\s]+/).map(x=>x.trim()).filter(Boolean);const d=await post('/api/start',{usernames:raw,auto_discovery:$('autoDiscovery').checked,concurrency:Number($('concurrency').value||1),retry_seconds:Number($('retry').value||30)});toast('Đã chạy • tối đa '+d.concurrency+' phiên LIVE');refresh()}catch(e){toast(e.message)}};
$('stopBtn').onclick=async()=>{try{await post('/api/stop');toast('Đã dừng Radar');refresh()}catch(e){toast(e.message)}};
$('telegramTestBtn').onclick=async()=>{try{await post('/api/test-telegram');toast('Đã gửi tin nhắn thử Telegram');refresh()}catch(e){toast(e.message)}};
$('notifyBtn').onclick=async()=>{if(!('Notification'in window)){toast('Trình duyệt không hỗ trợ thông báo');return}const p=await Notification.requestPermission();notificationEnabled=p==='granted';toast(notificationEnabled?'Đã bật thông báo rương':'Chưa cấp quyền thông báo')};
refresh();setInterval(refresh,10000);
</script></body></html>'''

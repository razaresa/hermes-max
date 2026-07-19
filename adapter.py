"""MAX messenger platform plugin for Hermes Agent.

The plugin intentionally lives under ``~/.hermes/plugins/max`` and carries
its own MAX trust chain and durable state. Hermes upgrades replace the managed
source tree and virtualenv but leave this plugin untouched.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import random
import re
import sqlite3
import ssl
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

try:
    import httpx

    HTTPX_AVAILABLE = True
except ImportError:
    httpx = None  # type: ignore[assignment]
    HTTPX_AVAILABLE = False

try:
    from aiohttp import web

    AIOHTTP_AVAILABLE = True
except ImportError:
    web = None  # type: ignore[assignment]
    AIOHTTP_AVAILABLE = False

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
    cache_media_bytes,
)

logger = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://platform-api2.max.ru"
MAX_MESSAGE_LENGTH = 4096
DEFAULT_POLL_TIMEOUT = 30
DEFAULT_POLL_LIMIT = 100
DEFAULT_INBOUND_MAX_MB = 25
INTERACTION_STATE_LIMIT = 256
UPDATE_TYPES = (
    "message_created",
    "message_callback",
    "bot_started",
    "bot_added",
    "bot_removed",
)
RECONNECT_BACKOFF = (1, 2, 5, 10, 30, 60)
WEBHOOK_SECRET_RE = re.compile(r"^[A-Za-z0-9-]{5,256}$")


class MaxApiError(RuntimeError):
    def __init__(
        self,
        status: int,
        message: str,
        *,
        retryable: bool = False,
        retry_after: Optional[float] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _hermes_home() -> Path:
    return Path(os.getenv("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()


def _state_dir() -> Path:
    path = _hermes_home() / "plugin-data" / "max"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=str(Path(__file__).with_name("russiantrustedca.pem")))
    return context


def _token_lock_identity(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]


def _user_name(user: Dict[str, Any]) -> str:
    return str(user.get("name") or user.get("username") or user.get("user_id") or "MAX user")


def _safe_error_text(response: "httpx.Response") -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            return str(payload.get("message") or payload.get("code") or "MAX API error")[:300]
    except Exception:
        pass
    return (response.text or "MAX API error")[:300]


def _response_message_id(data: Dict[str, Any]) -> Optional[str]:
    message = data.get("message") if isinstance(data, dict) else None
    body = message.get("body") if isinstance(message, dict) else None
    mid = body.get("mid") if isinstance(body, dict) else None
    return str(mid) if mid is not None else None


def _mapped_chat_type(value: Any) -> str:
    return {"dialog": "dm", "chat": "group", "channel": "channel"}.get(
        str(value or "dialog"), "dm"
    )


def _callback_button(
    text: str,
    payload: str,
    intent: str = "default",
) -> Dict[str, str]:
    return {
        "type": "callback",
        "text": str(text)[:64],
        "payload": str(payload)[:256],
        "intent": intent,
    }


def _inline_keyboard(rows: List[List[Dict[str, str]]]) -> Dict[str, Any]:
    return {
        "type": "inline_keyboard",
        "payload": {"buttons": rows},
    }


class MaxHttpClient:
    def __init__(self, token: str, api_base: str) -> None:
        self.token = token.strip()
        self.api_base = api_base.rstrip("/")
        self.client: Optional["httpx.AsyncClient"] = None

    async def open(self) -> None:
        if not HTTPX_AVAILABLE:
            raise RuntimeError("httpx is unavailable")
        if self.client is None:
            self.client = httpx.AsyncClient(
                verify=_ssl_context(),
                follow_redirects=True,
                timeout=httpx.Timeout(45.0, connect=15.0),
            )

    async def close(self) -> None:
        if self.client is not None:
            await self.client.aclose()
            self.client = None

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        await self.open()
        assert self.client is not None
        response = await self.client.request(
            method,
            f"{self.api_base}/{path.lstrip('/')}",
            params=params,
            json=body,
            headers={"Authorization": self.token, "Content-Type": "application/json"},
            timeout=timeout,
        )
        if response.status_code >= 300:
            retry_after: Optional[float] = None
            try:
                retry_after = float(response.headers.get("Retry-After", ""))
            except (TypeError, ValueError):
                pass
            raise MaxApiError(
                response.status_code,
                _safe_error_text(response),
                retryable=response.status_code in {408, 425, 429, 500, 502, 503, 504},
                retry_after=retry_after,
            )
        if response.status_code == 204 or not response.content:
            return {}
        data = response.json()
        return data if isinstance(data, dict) else {"result": data}

    async def upload(self, file_path: str, upload_type: str) -> str:
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(path)
        prepare = await self.request("POST", "/uploads", params={"type": upload_type})
        upload_url = str(prepare.get("url") or "")
        if not upload_url:
            raise RuntimeError("MAX did not return an upload URL")

        await self.open()
        assert self.client is not None
        token = prepare.get("token")
        if token:
            file_size = path.stat().st_size
            start = 0
            with path.open("rb") as handle:
                while True:
                    chunk = handle.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    end = start + len(chunk) - 1
                    response = await self.client.post(
                        upload_url,
                        content=chunk,
                        headers={
                            "Content-Disposition": f'attachment; filename="{path.name}"',
                            "Content-Range": f"bytes {start}-{end}/{file_size}",
                            "Content-Type": "application/x-binary; charset=x-user-defined",
                            "X-File-Name": path.name,
                            "X-Uploading-Mode": "parallel",
                        },
                        timeout=120.0,
                    )
                    if response.status_code >= 400:
                        raise MaxApiError(response.status_code, _safe_error_text(response))
                    start = end + 1
            return str(token)

        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        with path.open("rb") as handle:
            response = await self.client.post(
                upload_url,
                files={"data": (path.name, handle, mime_type)},
                timeout=120.0,
            )
        if response.status_code >= 400:
            raise MaxApiError(response.status_code, _safe_error_text(response))
        data = response.json()
        if isinstance(data, dict):
            if data.get("token"):
                return str(data["token"])
            photos = data.get("photos")
            if isinstance(photos, dict):
                for value in photos.values():
                    if isinstance(value, dict) and value.get("token"):
                        return str(value["token"])
                    if isinstance(value, str):
                        return value
        raise RuntimeError("MAX upload response did not contain a token")


class MaxAdapter(BasePlatformAdapter):
    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH

    def __init__(self, config: PlatformConfig):
        super().__init__(config=config, platform=Platform("max"))
        extra = config.extra or {}
        self._token = str(os.getenv("MAX_BOT_TOKEN") or extra.get("token") or "").strip()
        self._api_base = str(
            os.getenv("MAX_API_BASE_URL") or extra.get("api_base") or DEFAULT_API_BASE
        ).rstrip("/")
        self._transport = str(
            os.getenv("MAX_TRANSPORT") or extra.get("transport") or "polling"
        ).strip().lower()
        self._poll_timeout = _env_int("MAX_POLL_TIMEOUT", DEFAULT_POLL_TIMEOUT, 5, 90)
        self._poll_limit = _env_int("MAX_POLL_LIMIT", DEFAULT_POLL_LIMIT, 1, 1000)
        self._backlog_mode = str(os.getenv("MAX_BACKLOG_MODE", "process")).strip().lower()
        self._require_mention = _env_bool("MAX_REQUIRE_MENTION", True)
        self._inbound_max_bytes = _env_int(
            "MAX_INBOUND_MAX_MB", DEFAULT_INBOUND_MAX_MB, 1, 250
        ) * 1024 * 1024
        self._api = MaxHttpClient(self._token, self._api_base)
        self._poll_task: Optional[asyncio.Task] = None
        self._web_runner: Any = None
        self._db: Optional[sqlite3.Connection] = None
        self._bot_id: Optional[str] = None
        self._bot_username = ""
        self._processed_since_prune = 0
        self._exec_approval_state: OrderedDict[str, str] = OrderedDict()
        self._slash_confirm_state: OrderedDict[str, str] = OrderedDict()
        self._clarify_state: OrderedDict[str, tuple[str, List[str]]] = OrderedDict()

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not self._token:
            self._set_fatal_error("max_token_missing", "MAX_BOT_TOKEN is not configured", retryable=False)
            return False
        if not HTTPX_AVAILABLE:
            self._set_fatal_error("max_httpx_missing", "httpx is unavailable", retryable=False)
            return False
        if not self._acquire_platform_lock(
            "max-bot-token", _token_lock_identity(self._token), "MAX bot token"
        ):
            return False

        try:
            self._open_state()
            await self._api.open()
            me = await self._api.request("GET", "/me")
            self._bot_id = str(me.get("user_id")) if me.get("user_id") is not None else None
            self._bot_username = str(me.get("username") or "").lstrip("@")

            if self._transport == "webhook":
                await self._start_webhook()
                self._mark_connected()
            elif self._transport == "polling":
                await self._assert_polling_available()
                self._mark_connected()
                self._poll_task = asyncio.create_task(self._poll_loop(), name="max-polling")
            else:
                raise RuntimeError("MAX_TRANSPORT must be 'polling' or 'webhook'")

            logger.info(
                "[%s] Connected via %s as @%s",
                self.name,
                self._transport,
                self._bot_username or "max-bot",
            )
            return True
        except MaxApiError as exc:
            code = "max_unauthorized" if exc.status == 401 else "max_connect_error"
            self._set_fatal_error(code, f"MAX API {exc.status}: {exc}", retryable=exc.retryable)
        except Exception as exc:
            self._set_fatal_error("max_connect_error", str(exc), retryable=True)
        await self._cleanup_resources()
        self._release_platform_lock()
        return False

    async def disconnect(self) -> None:
        self._running = False
        self._mark_disconnected()
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        await self._cleanup_resources()
        self._release_platform_lock()
        logger.info("[%s] Disconnected", self.name)

    async def _cleanup_resources(self) -> None:
        if self._web_runner is not None:
            try:
                await self._web_runner.cleanup()
            finally:
                self._web_runner = None
        await self._api.close()
        if self._db is not None:
            self._db.close()
            self._db = None

    async def _assert_polling_available(self) -> None:
        try:
            data = await self._api.request("GET", "/subscriptions")
        except MaxApiError as exc:
            if exc.status in {404, 405}:
                return
            raise
        subscriptions = data.get("subscriptions")
        if isinstance(subscriptions, list) and subscriptions:
            raise RuntimeError(
                "MAX bot already has a webhook subscription; use MAX_TRANSPORT=webhook "
                "or remove the subscription before polling"
            )

    async def _poll_loop(self) -> None:
        backoff_index = 0
        marker = self._load_marker()
        first_batch = True
        while self._running:
            try:
                params: Dict[str, Any] = {
                    "timeout": self._poll_timeout,
                    "limit": self._poll_limit,
                    "types": ",".join(UPDATE_TYPES),
                }
                if marker is not None:
                    params["marker"] = marker
                data = await self._api.request(
                    "GET",
                    "/updates",
                    params=params,
                    timeout=float(self._poll_timeout + 20),
                )
                updates = data.get("updates") or []
                next_marker = data.get("marker")
                if (
                    first_batch
                    and marker is None
                    and self._backlog_mode == "skip"
                    and isinstance(updates, list)
                ):
                    logger.info("[%s] Skipping %d queued updates on first start", self.name, len(updates))
                else:
                    for update in updates if isinstance(updates, list) else []:
                        await self._process_update_once(update)
                if next_marker is not None:
                    marker = int(next_marker)
                    self._store_marker(marker)
                first_batch = False
                backoff_index = 0
            except asyncio.CancelledError:
                return
            except MaxApiError as exc:
                if exc.status == 401:
                    self._set_fatal_error("max_unauthorized", "MAX rejected the bot token", retryable=False)
                    await self._notify_fatal_error()
                    return
                delay = exc.retry_after or RECONNECT_BACKOFF[min(backoff_index, len(RECONNECT_BACKOFF) - 1)]
                logger.warning("[%s] MAX polling error %s; retrying in %.1fs", self.name, exc.status, delay)
                await asyncio.sleep(delay)
                backoff_index += 1
            except Exception as exc:
                delay = RECONNECT_BACKOFF[min(backoff_index, len(RECONNECT_BACKOFF) - 1)]
                delay += random.random()
                logger.warning("[%s] MAX polling error: %s; retrying in %.1fs", self.name, exc, delay)
                await asyncio.sleep(delay)
                backoff_index += 1

    async def _start_webhook(self) -> None:
        if not AIOHTTP_AVAILABLE:
            raise RuntimeError("aiohttp is required for MAX webhook transport")
        webhook_url = os.getenv("MAX_WEBHOOK_URL", "").strip()
        secret = os.getenv("MAX_WEBHOOK_SECRET", "").strip()
        if not webhook_url.startswith("https://"):
            raise RuntimeError("MAX_WEBHOOK_URL must be a public HTTPS URL")
        if not WEBHOOK_SECRET_RE.fullmatch(secret):
            raise RuntimeError("MAX_WEBHOOK_SECRET must be 5-256 letters, digits, or hyphens")

        parsed = urlparse(webhook_url)
        path = os.getenv("MAX_WEBHOOK_PATH", "").strip() or parsed.path or "/max/webhook"
        if not path.startswith("/"):
            path = f"/{path}"
        host = os.getenv("MAX_WEBHOOK_HOST", "127.0.0.1").strip()
        port = _env_int("MAX_WEBHOOK_PORT", 8650, 1, 65535)

        app = web.Application(client_max_size=1024 * 1024)

        async def webhook_handler(request):
            incoming = request.headers.get("X-Max-Bot-Api-Secret", "")
            if not hmac.compare_digest(incoming, secret):
                return web.json_response({"ok": False}, status=403)
            try:
                update = await request.json()
            except Exception:
                return web.json_response({"ok": False}, status=400)
            await self._process_update_once(update)
            return web.json_response({"ok": True})

        async def health_handler(_request):
            return web.json_response({"ok": True, "platform": "max"})

        app.router.add_post(path, webhook_handler)
        app.router.add_get(path, health_handler)
        self._web_runner = web.AppRunner(app, access_log=None)
        await self._web_runner.setup()
        site = web.TCPSite(self._web_runner, host=host, port=port)
        await site.start()
        await self._api.request(
            "POST",
            "/subscriptions",
            body={"url": webhook_url, "update_types": list(UPDATE_TYPES), "secret": secret},
        )
        logger.info("[%s] Webhook listening on %s:%d%s", self.name, host, port, path)

    async def _process_update_once(self, update: Any) -> None:
        if not isinstance(update, dict):
            return
        key = self._dedup_key(update)
        if self._was_processed(key):
            return
        await self._dispatch_update(update)
        self._remember_processed(key)

    async def _dispatch_update(self, update: Dict[str, Any]) -> None:
        update_type = str(update.get("update_type") or "")
        if update_type == "message_created":
            event = await self._message_created_event(update)
        elif update_type == "message_callback":
            if await self._dispatch_interaction_callback(update):
                return
            event = self._callback_event(update)
        elif update_type == "bot_started":
            event = self._bot_started_event(update)
        else:
            return
        if event is not None:
            await self.handle_message(event)

    @staticmethod
    def _bounded_put(store: OrderedDict, key: str, value: Any) -> None:
        store[key] = value
        store.move_to_end(key)
        while len(store) > INTERACTION_STATE_LIMIT:
            store.popitem(last=False)

    async def _answer_callback(
        self,
        update: Dict[str, Any],
        notification: str,
        status_text: Optional[str] = None,
    ) -> None:
        callback = update.get("callback") or {}
        callback_id = str(callback.get("callback_id") or "").strip()
        if not callback_id:
            return
        response: Dict[str, Any] = {"notification": notification[:160]}
        if status_text:
            message = update.get("message") or {}
            body = message.get("body") or {}
            original_text = str(body.get("text") or "").strip()
            updated_text = "\n\n".join(
                part for part in (original_text, status_text) if part
            )
            response["message"] = {
                "text": updated_text,
                "attachments": [],
                "notify": False,
                "format": "markdown",
            }
        try:
            await self._api.request(
                "POST",
                "/answers",
                params={"callback_id": callback_id},
                body=response,
            )
        except Exception:
            logger.warning("[%s] MAX callback acknowledgement failed", self.name, exc_info=True)

    async def _dispatch_interaction_callback(self, update: Dict[str, Any]) -> bool:
        callback = update.get("callback") or {}
        payload = str(callback.get("payload") or "").strip()
        if not payload.startswith(("appr:", "sc:", "cl:")):
            return False

        user = callback.get("user") or {}
        message = update.get("message") or {}
        recipient = message.get("recipient") or {}
        user_id = str(user.get("user_id") or "").strip()
        chat_id = str(recipient.get("chat_id") or "").strip()
        chat_type = _mapped_chat_type(recipient.get("chat_type"))
        authorized = self._is_sender_authorized(user_id, chat_type, chat_id)
        if authorized is not True:
            await self._answer_callback(update, "Нет доступа")
            return True

        if payload.startswith("appr:"):
            parts = payload.split(":", 2)
            if len(parts) != 3:
                return False
            _, approval_id, choice = parts
            session_key = self._exec_approval_state.get(approval_id)
            if not session_key or choice not in {"once", "session", "always", "deny"}:
                await self._answer_callback(update, "Кнопка устарела")
                return True
            try:
                from tools.approval import resolve_gateway_approval

                resolved = resolve_gateway_approval(session_key, choice)
            except Exception:
                logger.exception("[%s] MAX approval callback failed", self.name)
                await self._answer_callback(update, "Не удалось обработать")
                return True
            self._exec_approval_state.pop(approval_id, None)
            self.resume_typing_for_chat(chat_id)
            labels = {
                "once": ("Разрешено один раз", "✅ Разрешено один раз"),
                "session": ("Разрешено на сессию", "🧩 Разрешено на сессию"),
                "always": ("Разрешено всегда", "♾️ Разрешено всегда"),
                "deny": ("Отклонено", "❌ Отклонено"),
            }
            notification, status = labels[choice]
            if not resolved:
                notification, status = "Кнопка устарела", "⌛ Подтверждение устарело"
            await self._answer_callback(update, notification, status)
            return True

        if payload.startswith("sc:"):
            parts = payload.split(":", 2)
            if len(parts) != 3:
                return False
            _, choice, confirm_id = parts
            session_key = self._slash_confirm_state.get(confirm_id)
            if not session_key or choice not in {"once", "always", "cancel"}:
                await self._answer_callback(update, "Кнопка устарела")
                return True
            self._slash_confirm_state.pop(confirm_id, None)
            statuses = {
                "once": "✅ Подтверждено один раз",
                "always": "♾️ Подтверждено всегда",
                "cancel": "❌ Отменено",
            }
            await self._answer_callback(update, statuses[choice], statuses[choice])
            try:
                from tools import slash_confirm

                result_text = await slash_confirm.resolve(session_key, confirm_id, choice)
            except Exception:
                logger.exception("[%s] MAX slash confirmation failed", self.name)
                return True
            if result_text:
                await self.send(chat_id, result_text)
            return True

        parts = payload.split(":", 2)
        if len(parts) != 3:
            return False
        _, clarify_id, selected = parts
        pending = self._clarify_state.get(clarify_id)
        if not pending:
            await self._answer_callback(update, "Кнопка устарела")
            return True
        session_key, choices = pending
        if selected == "other":
            try:
                from tools.clarify_gateway import mark_awaiting_text

                waiting = mark_awaiting_text(clarify_id)
            except Exception:
                logger.exception("[%s] MAX clarify text mode failed", self.name)
                waiting = False
            if waiting:
                self._bounded_put(self._clarify_state, clarify_id, (session_key, choices))
                await self._answer_callback(
                    update,
                    "Напишите ответ",
                    "✍️ Напишите ответ обычным сообщением",
                )
            else:
                self._clarify_state.pop(clarify_id, None)
                await self._answer_callback(update, "Кнопка устарела")
            return True
        try:
            choice_index = int(selected)
            response_text = choices[choice_index]
        except (ValueError, IndexError):
            await self._answer_callback(update, "Неизвестный вариант")
            return True
        try:
            from tools.clarify_gateway import resolve_gateway_clarify

            resolved = resolve_gateway_clarify(clarify_id, response_text)
        except Exception:
            logger.exception("[%s] MAX clarify callback failed", self.name)
            resolved = False
        self._clarify_state.pop(clarify_id, None)
        if resolved:
            await self._answer_callback(update, response_text, f"✅ Выбрано: {response_text}")
        else:
            await self._answer_callback(update, "Кнопка устарела", "⌛ Вопрос устарел")
        return True

    async def _message_created_event(self, update: Dict[str, Any]) -> Optional[MessageEvent]:
        message = update.get("message") or {}
        sender = message.get("sender") or {}
        sender_id = sender.get("user_id")
        if sender.get("is_bot") or (self._bot_id and str(sender_id) == self._bot_id):
            return None
        recipient = message.get("recipient") or {}
        body = message.get("body") or {}
        chat_id = recipient.get("chat_id")
        if chat_id is None or sender_id is None:
            return None
        chat_type = _mapped_chat_type(recipient.get("chat_type"))
        text = str(body.get("text") or "").strip()
        link = message.get("link") if isinstance(message.get("link"), dict) else {}
        link_sender = link.get("sender") if isinstance(link.get("sender"), dict) else {}
        reply_to_own = bool(self._bot_id and str(link_sender.get("user_id")) == self._bot_id)

        if chat_type != "dm" and self._require_mention:
            mention = f"@{self._bot_username}" if self._bot_username else ""
            mentioned = bool(mention and mention.lower() in text.lower())
            if not mentioned and not reply_to_own and not text.startswith("/"):
                return None
            if mentioned:
                text = re.sub(re.escape(mention), "", text, flags=re.IGNORECASE).strip()

        source = self.build_source(
            chat_id=str(chat_id),
            chat_name=str(chat_id),
            chat_type=chat_type,
            user_id=str(sender_id),
            user_name=_user_name(sender),
            message_id=str(body.get("mid") or ""),
        )
        event = MessageEvent(
            text=text,
            message_type=MessageType.TEXT,
            source=source,
            raw_message=update,
            message_id=str(body.get("mid") or ""),
            reply_to_message_id=str((link.get("message") or {}).get("mid") or "") or None,
            reply_to_text=(link.get("message") or {}).get("text"),
            reply_to_author_id=str(link_sender.get("user_id") or "") or None,
            reply_to_author_name=_user_name(link_sender) if link_sender else None,
            reply_to_is_own_message=reply_to_own,
            timestamp=self._timestamp(update.get("timestamp") or message.get("timestamp")),
            metadata={"max_user_locale": update.get("user_locale")},
        )
        await self._attach_media(event, body.get("attachments") or [])
        if not event.text and event.media_urls:
            event.text = "Пользователь отправил вложение в MAX."
        if not event.text and not event.media_urls:
            return None
        return event

    def _callback_event(self, update: Dict[str, Any]) -> Optional[MessageEvent]:
        callback = update.get("callback") or {}
        user = callback.get("user") or {}
        message = update.get("message") or {}
        recipient = message.get("recipient") or {}
        chat_id = recipient.get("chat_id")
        user_id = user.get("user_id")
        if chat_id is None or user_id is None:
            return None
        payload = str(callback.get("payload") or "").strip()
        if not payload:
            return None
        source = self.build_source(
            chat_id=str(chat_id),
            chat_name=str(chat_id),
            chat_type=_mapped_chat_type(recipient.get("chat_type")),
            user_id=str(user_id),
            user_name=_user_name(user),
        )
        return MessageEvent(
            text=payload,
            source=source,
            raw_message=update,
            message_id=str(callback.get("callback_id") or ""),
            timestamp=self._timestamp(update.get("timestamp")),
        )

    def _bot_started_event(self, update: Dict[str, Any]) -> Optional[MessageEvent]:
        user = update.get("user") or {}
        chat_id = update.get("chat_id")
        user_id = user.get("user_id")
        if chat_id is None or user_id is None:
            return None
        payload = str(update.get("payload") or "").strip()
        text = f"/start {payload}".strip()
        source = self.build_source(
            chat_id=str(chat_id),
            chat_name=str(chat_id),
            chat_type="dm",
            user_id=str(user_id),
            user_name=_user_name(user),
        )
        return MessageEvent(
            text=text,
            message_type=MessageType.COMMAND,
            source=source,
            raw_message=update,
            message_id=f"start:{update.get('timestamp')}:{user_id}",
            timestamp=self._timestamp(update.get("timestamp")),
        )

    async def _attach_media(self, event: MessageEvent, attachments: Any) -> None:
        if not isinstance(attachments, list):
            return
        first_kind = ""
        notes: List[str] = []
        for attachment in attachments:
            if not isinstance(attachment, dict):
                continue
            kind = str(attachment.get("type") or "")
            payload = attachment.get("payload") if isinstance(attachment.get("payload"), dict) else {}
            if kind == "location":
                latitude = attachment.get("latitude")
                longitude = attachment.get("longitude")
                notes.append(f"[Геолокация MAX: {latitude}, {longitude}]")
                continue
            if kind == "contact":
                display = payload.get("vcf_info") or payload.get("vcf_phone") or "контакт"
                notes.append(f"[Контакт MAX: {display}]")
                continue
            if kind not in {"image", "video", "audio", "file"}:
                continue
            url = str(payload.get("url") or "")
            if not url:
                continue
            filename = str(attachment.get("filename") or Path(urlparse(url).path).name or f"max-{kind}")
            try:
                data, mime_type = await self._download(url)
                cached = cache_media_bytes(
                    data,
                    filename=filename,
                    mime_type=mime_type,
                    default_kind={"file": "document"}.get(kind, kind),
                )
                if cached is None:
                    continue
                event.media_urls.append(cached.path)
                event.media_types.append(cached.media_type)
                notes.append(cached.context_note())
                first_kind = first_kind or cached.kind
            except Exception as exc:
                logger.warning("[%s] Could not cache inbound %s: %s", self.name, kind, exc)
                notes.append(f"[Вложение MAX '{filename}' не удалось загрузить]")
        if notes:
            event.text = "\n".join([part for part in [event.text, *notes] if part]).strip()
        event.message_type = {
            "image": MessageType.PHOTO,
            "video": MessageType.VIDEO,
            "audio": MessageType.AUDIO,
            "document": MessageType.DOCUMENT,
        }.get(first_kind, event.message_type)

    async def _download(self, url: str) -> tuple[bytes, str]:
        await self._api.open()
        assert self._api.client is not None
        chunks: List[bytes] = []
        size = 0
        async with self._api.client.stream("GET", url, timeout=60.0) as response:
            response.raise_for_status()
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > self._inbound_max_bytes:
                raise ValueError("attachment exceeds MAX_INBOUND_MAX_MB")
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > self._inbound_max_bytes:
                    raise ValueError("attachment exceeds MAX_INBOUND_MAX_MB")
                chunks.append(chunk)
            return b"".join(chunks), response.headers.get("Content-Type", "").split(";", 1)[0]

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        body: Dict[str, Any] = {"text": content, "notify": True, "format": "markdown"}
        if reply_to:
            body["link"] = {"type": "reply", "mid": str(reply_to)}
        try:
            data = await self._send_body(chat_id, body)
            return SendResult(success=True, message_id=_response_message_id(data), raw_response=data)
        except MaxApiError as exc:
            if exc.status == 400 and body.get("format"):
                body.pop("format", None)
                try:
                    data = await self._send_body(chat_id, body)
                    return SendResult(success=True, message_id=_response_message_id(data), raw_response=data)
                except MaxApiError as fallback_exc:
                    exc = fallback_exc
            return SendResult(
                success=False,
                error=f"MAX API {exc.status}: {exc}",
                retryable=exc.retryable,
                retry_after=exc.retry_after,
            )
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=True)

    async def _send_interactive(
        self,
        chat_id: str,
        content: str,
        rows: List[List[Dict[str, str]]],
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        body: Dict[str, Any] = {
            "text": content,
            "notify": True,
            "format": "markdown",
            "attachments": [_inline_keyboard(rows)],
        }
        reply_to = (metadata or {}).get("reply_to_message_id")
        if reply_to:
            body["link"] = {"type": "reply", "mid": str(reply_to)}
        try:
            data = await self._send_body(chat_id, body)
            return SendResult(
                success=True,
                message_id=_response_message_id(data),
                raw_response=data,
            )
        except MaxApiError as exc:
            return SendResult(
                success=False,
                error=f"MAX API {exc.status}: {exc}",
                retryable=exc.retryable,
                retry_after=exc.retry_after,
            )
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=True)

    async def send_exec_approval(
        self,
        chat_id: str,
        command: str,
        session_key: str,
        description: str = "dangerous command",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        approval_id = uuid.uuid4().hex[:12]
        command_preview = command if len(command) <= 800 else f"{command[:800]}..."
        content = (
            "⚠️ **Требуется подтверждение команды**\n\n"
            f"```\n{command_preview}\n```\n\n"
            f"Причина: {description}"
        )
        rows = [
            [
                _callback_button("✅ Один раз", f"appr:{approval_id}:once", "positive"),
                _callback_button("🧩 На сессию", f"appr:{approval_id}:session"),
            ],
            [
                _callback_button("♾️ Всегда", f"appr:{approval_id}:always", "positive"),
                _callback_button("❌ Отказать", f"appr:{approval_id}:deny", "negative"),
            ],
        ]
        result = await self._send_interactive(chat_id, content, rows, metadata)
        if result.success:
            self._bounded_put(self._exec_approval_state, approval_id, session_key)
        return result

    async def send_slash_confirm(
        self,
        chat_id: str,
        title: str,
        message: str,
        session_key: str,
        confirm_id: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        rows = [
            [
                _callback_button("✅ Один раз", f"sc:once:{confirm_id}", "positive"),
                _callback_button("♾️ Всегда", f"sc:always:{confirm_id}", "positive"),
            ],
            [_callback_button("❌ Отмена", f"sc:cancel:{confirm_id}", "negative")],
        ]
        result = await self._send_interactive(
            chat_id,
            f"**{title}**\n\n{message}",
            rows,
            metadata,
        )
        if result.success:
            self._bounded_put(self._slash_confirm_state, confirm_id, session_key)
        return result

    async def send_clarify(
        self,
        chat_id: str,
        question: str,
        choices: Optional[list],
        clarify_id: str,
        session_key: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        if not choices:
            return await super().send_clarify(
                chat_id,
                question,
                choices,
                clarify_id,
                session_key,
                metadata,
            )
        normalized_choices = [str(choice) for choice in choices]
        rows = [
            [_callback_button(choice, f"cl:{clarify_id}:{index}")]
            for index, choice in enumerate(normalized_choices)
        ]
        rows.append([_callback_button("✍️ Другой ответ", f"cl:{clarify_id}:other")])
        result = await self._send_interactive(chat_id, f"❓ {question}", rows, metadata)
        if result.success:
            self._bounded_put(
                self._clarify_state,
                clarify_id,
                (session_key, normalized_choices),
            )
        return result

    async def _send_body(self, chat_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        return await self._api.request("POST", "/messages", params={"chat_id": chat_id}, body=body)

    async def edit_message(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        finalize: bool = False,
    ) -> SendResult:
        del chat_id, finalize
        try:
            data = await self._api.request(
                "PUT",
                "/messages",
                params={"message_id": message_id},
                body={"text": content, "format": "markdown"},
            )
            return SendResult(success=True, message_id=message_id, raw_response=data)
        except MaxApiError as exc:
            return SendResult(success=False, error=f"MAX API {exc.status}: {exc}", retryable=exc.retryable)
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=True)

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        del chat_id
        try:
            await self._api.request("DELETE", "/messages", params={"message_id": message_id})
            return True
        except Exception:
            return False

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        del metadata
        try:
            await self._api.request(
                "POST", f"/chats/{chat_id}/actions", body={"action": "typing_on"}
            )
        except Exception:
            logger.debug("[%s] MAX typing action failed", self.name, exc_info=True)

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        try:
            data = await self._api.request("GET", f"/chats/{chat_id}")
            return {
                "name": str(data.get("title") or chat_id),
                "type": _mapped_chat_type(data.get("type")),
                "chat_id": str(chat_id),
            }
        except Exception:
            return {"name": str(chat_id), "type": "dm", "chat_id": str(chat_id)}

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        del metadata
        attachment = {"type": "image", "payload": {"url": image_url}}
        return await self._send_attachment(chat_id, attachment, caption, reply_to)

    async def send_animation(self, chat_id: str, animation_url: str, caption=None, reply_to=None, metadata=None):
        return await self.send_image(chat_id, animation_url, caption, reply_to, metadata)

    async def send_image_file(self, chat_id: str, image_path: str, caption=None, reply_to=None, metadata=None, **kwargs):
        del metadata, kwargs
        return await self._upload_and_send(chat_id, image_path, "image", caption, reply_to)

    async def send_voice(self, chat_id: str, audio_path: str, caption=None, reply_to=None, metadata=None, **kwargs):
        del metadata, kwargs
        return await self._upload_and_send(chat_id, audio_path, "audio", caption, reply_to)

    async def send_video(self, chat_id: str, video_path: str, caption=None, reply_to=None, metadata=None, **kwargs):
        del metadata, kwargs
        return await self._upload_and_send(chat_id, video_path, "video", caption, reply_to)

    async def send_document(self, chat_id: str, file_path: str, caption=None, file_name=None, reply_to=None, metadata=None, **kwargs):
        del file_name, metadata, kwargs
        return await self._upload_and_send(chat_id, file_path, "file", caption, reply_to)

    async def _upload_and_send(self, chat_id: str, path: str, upload_type: str, caption, reply_to) -> SendResult:
        try:
            token = await self._api.upload(path, upload_type)
            return await self._send_attachment(
                chat_id,
                {"type": upload_type, "payload": {"token": token}},
                caption,
                reply_to,
            )
        except MaxApiError as exc:
            return SendResult(success=False, error=f"MAX API {exc.status}: {exc}", retryable=exc.retryable)
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=True)

    async def _send_attachment(self, chat_id: str, attachment: Dict[str, Any], caption, reply_to) -> SendResult:
        body: Dict[str, Any] = {"attachments": [attachment], "notify": True}
        if caption:
            body.update({"text": caption, "format": "markdown"})
        if reply_to:
            body["link"] = {"type": "reply", "mid": str(reply_to)}
        try:
            data = await self._send_body(chat_id, body)
            return SendResult(success=True, message_id=_response_message_id(data), raw_response=data)
        except MaxApiError as exc:
            return SendResult(success=False, error=f"MAX API {exc.status}: {exc}", retryable=exc.retryable)
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=True)

    @staticmethod
    def _timestamp(value: Any) -> datetime:
        try:
            numeric = float(value)
            if numeric > 10_000_000_000:
                numeric /= 1000.0
            return datetime.fromtimestamp(numeric, tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            return datetime.now(tz=timezone.utc)

    def _open_state(self) -> None:
        self._db = sqlite3.connect(_state_dir() / "state.db")
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS processed (dedup_key TEXT PRIMARY KEY, seen_at REAL NOT NULL)"
        )
        self._db.commit()

    def _load_marker(self) -> Optional[int]:
        if self._db is None:
            return None
        row = self._db.execute("SELECT value FROM state WHERE key='marker'").fetchone()
        try:
            return int(row[0]) if row else None
        except (TypeError, ValueError):
            return None

    def _store_marker(self, marker: int) -> None:
        if self._db is None:
            return
        self._db.execute(
            "INSERT INTO state(key,value) VALUES('marker',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(marker),),
        )
        self._db.commit()

    @staticmethod
    def _dedup_key(update: Dict[str, Any]) -> str:
        update_type = str(update.get("update_type") or "unknown")
        if update_type == "message_created":
            mid = ((update.get("message") or {}).get("body") or {}).get("mid")
            if mid:
                return f"message:{mid}"
        if update_type == "message_callback":
            callback_id = (update.get("callback") or {}).get("callback_id")
            if callback_id:
                return f"callback:{callback_id}"
        payload = json.dumps(update, ensure_ascii=False, sort_keys=True, default=str)
        return f"{update_type}:{hashlib.sha256(payload.encode()).hexdigest()}"

    def _was_processed(self, key: str) -> bool:
        if self._db is None:
            return False
        return self._db.execute(
            "SELECT 1 FROM processed WHERE dedup_key=?", (key,)
        ).fetchone() is not None

    def _remember_processed(self, key: str) -> None:
        if self._db is None:
            return
        self._db.execute(
            "INSERT OR IGNORE INTO processed(dedup_key,seen_at) VALUES(?,?)",
            (key, time.time()),
        )
        self._db.commit()
        self._processed_since_prune += 1
        if self._processed_since_prune >= 100:
            self._db.execute("DELETE FROM processed WHERE seen_at < ?", (time.time() - 7 * 86400,))
            self._db.commit()
            self._processed_since_prune = 0


def check_requirements() -> bool:
    return HTTPX_AVAILABLE and Path(__file__).with_name("russiantrustedca.pem").is_file()


def validate_config(config) -> bool:
    extra = getattr(config, "extra", {}) or {}
    return bool(os.getenv("MAX_BOT_TOKEN") or extra.get("token"))


def is_connected(config) -> bool:
    return validate_config(config)


def _env_enablement() -> Optional[Dict[str, Any]]:
    token = os.getenv("MAX_BOT_TOKEN", "").strip()
    if not token:
        return None
    seed: Dict[str, Any] = {
        "token": token,
        "api_base": os.getenv("MAX_API_BASE_URL", DEFAULT_API_BASE).rstrip("/"),
        "transport": os.getenv("MAX_TRANSPORT", "polling").strip().lower(),
    }
    home = os.getenv("MAX_HOME_CHANNEL", "").strip()
    if home:
        seed["home_channel"] = {
            "chat_id": home,
            "name": os.getenv("MAX_HOME_CHANNEL_NAME", "MAX"),
        }
    return seed


async def _standalone_send(
    pconfig,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,
    media_files: Optional[List[str]] = None,
    force_document: bool = False,
) -> Dict[str, Any]:
    del thread_id
    extra = getattr(pconfig, "extra", {}) or {}
    token = str(os.getenv("MAX_BOT_TOKEN") or extra.get("token") or "").strip()
    if not token:
        return {"error": "MAX_BOT_TOKEN is not configured"}
    api = MaxHttpClient(
        token,
        str(os.getenv("MAX_API_BASE_URL") or extra.get("api_base") or DEFAULT_API_BASE),
    )
    try:
        body: Dict[str, Any] = {"text": message, "format": "markdown", "notify": True}
        if media_files:
            attachments = []
            for file_path in media_files:
                mime = mimetypes.guess_type(file_path)[0] or ""
                upload_type = "file"
                if not force_document:
                    if mime.startswith("image/"):
                        upload_type = "image"
                    elif mime.startswith("video/"):
                        upload_type = "video"
                    elif mime.startswith("audio/"):
                        upload_type = "audio"
                token_value = await api.upload(file_path, upload_type)
                attachments.append({"type": upload_type, "payload": {"token": token_value}})
            body["attachments"] = attachments
        data = await api.request("POST", "/messages", params={"chat_id": chat_id}, body=body)
        return {
            "success": True,
            "platform": "max",
            "chat_id": str(chat_id),
            "message_id": _response_message_id(data),
        }
    except Exception as exc:
        return {"error": f"MAX standalone send failed: {exc}"}
    finally:
        await api.close()


def register(ctx) -> None:
    ctx.register_platform(
        name="max",
        label="MAX",
        adapter_factory=lambda cfg: MaxAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["MAX_BOT_TOKEN"],
        install_hint="httpx and aiohttp are bundled with Hermes; the MAX CA is bundled with this plugin",
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="MAX_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="MAX_ALLOWED_USERS",
        allow_all_env="MAX_ALLOW_ALL_USERS",
        max_message_length=MAX_MESSAGE_LENGTH,
        emoji="💬",
        pii_safe=True,
        allow_update_command=True,
        platform_hint=(
            "You are communicating through MAX messenger. Use concise Markdown. "
            "MAX supports replies, images, audio, video, documents, and inline links."
        ),
    )

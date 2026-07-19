from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))

from adapter import MaxAdapter, _mapped_chat_type, _response_message_id, _ssl_context
from gateway.config import PlatformConfig
from gateway.platform_registry import PlatformEntry, platform_registry
from gateway.platforms.base import MessageType


class MaxAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.env = patch.dict(
            os.environ,
            {
                "HERMES_HOME": self.temp_dir.name,
                "MAX_BOT_TOKEN": "test-token",
                "MAX_REQUIRE_MENTION": "true",
            },
            clear=False,
        )
        self.env.start()
        self._previous_entry = platform_registry.get("max")
        platform_registry.register(
            PlatformEntry(
                name="max",
                label="MAX",
                adapter_factory=lambda config: MaxAdapter(config),
                check_fn=lambda: True,
            )
        )
        self.adapter = MaxAdapter(PlatformConfig(enabled=True, extra={}))
        self.adapter._bot_id = "999"
        self.adapter._bot_username = "hermes_bot"

    def tearDown(self):
        if self.adapter._db is not None:
            self.adapter._db.close()
            self.adapter._db = None
        self.env.stop()
        if self._previous_entry is None:
            platform_registry.unregister("max")
        else:
            platform_registry.register(self._previous_entry)
        self.temp_dir.cleanup()

    def test_helpers(self):
        self.assertEqual(_mapped_chat_type("dialog"), "dm")
        self.assertEqual(_mapped_chat_type("chat"), "group")
        self.assertEqual(
            _response_message_id({"message": {"body": {"mid": "mid.1"}}}), "mid.1"
        )
        self.assertIsNotNone(_ssl_context())

    async def test_dm_message_is_normalized(self):
        update = {
            "update_type": "message_created",
            "timestamp": 1_780_000_000_000,
            "message": {
                "sender": {"user_id": 123, "name": "Ivan", "is_bot": False},
                "recipient": {"chat_id": 456, "chat_type": "dialog"},
                "body": {"mid": "m1", "text": "hello", "attachments": []},
            },
        }
        event = await self.adapter._message_created_event(update)
        self.assertIsNotNone(event)
        self.assertEqual(event.text, "hello")
        self.assertEqual(event.source.platform.value, "max")
        self.assertEqual(event.source.user_id, "123")
        self.assertEqual(event.source.chat_type, "dm")

    async def test_group_requires_mention_or_reply(self):
        base = {
            "update_type": "message_created",
            "timestamp": 1_780_000_000_000,
            "message": {
                "sender": {"user_id": 123, "name": "Ivan", "is_bot": False},
                "recipient": {"chat_id": 456, "chat_type": "chat"},
                "body": {"mid": "m2", "text": "hello", "attachments": []},
            },
        }
        self.assertIsNone(await self.adapter._message_created_event(base))
        base["message"]["body"]["text"] = "@hermes_bot hello"
        event = await self.adapter._message_created_event(base)
        self.assertEqual(event.text, "hello")

    async def test_bot_started_becomes_start_command(self):
        event = self.adapter._bot_started_event(
            {
                "update_type": "bot_started",
                "timestamp": 123,
                "chat_id": 5,
                "user": {"user_id": 7, "name": "Ivan"},
                "payload": "ref42",
            }
        )
        self.assertEqual(event.text, "/start ref42")
        self.assertEqual(event.message_type, MessageType.COMMAND)

    async def test_send_uses_api_v2_shape(self):
        self.adapter._api.request = AsyncMock(
            return_value={"message": {"body": {"mid": "sent.1"}}}
        )
        result = await self.adapter.send("42", "**hello**", reply_to="old.1")
        self.assertTrue(result.success)
        self.assertEqual(result.message_id, "sent.1")
        self.adapter._api.request.assert_awaited_once_with(
            "POST",
            "/messages",
            params={"chat_id": "42"},
            body={
                "text": "**hello**",
                "notify": True,
                "format": "markdown",
                "link": {"type": "reply", "mid": "old.1"},
            },
        )

    async def test_exec_approval_sends_native_keyboard(self):
        self.adapter._api.request = AsyncMock(
            return_value={"message": {"body": {"mid": "approval.1"}}}
        )
        result = await self.adapter.send_exec_approval(
            "42",
            "sudo systemctl restart example",
            "agent:main:max:dm:42",
            "service restart",
        )
        self.assertTrue(result.success)
        request = self.adapter._api.request.await_args
        body = request.kwargs["body"]
        keyboard = body["attachments"][0]
        self.assertEqual(keyboard["type"], "inline_keyboard")
        buttons = [button for row in keyboard["payload"]["buttons"] for button in row]
        self.assertEqual(len(buttons), 4)
        self.assertEqual({button["type"] for button in buttons}, {"callback"})
        approval_id = buttons[0]["payload"].split(":")[1]
        self.assertEqual(
            self.adapter._exec_approval_state[approval_id],
            "agent:main:max:dm:42",
        )

    async def test_approval_callback_resolves_and_acknowledges(self):
        self.adapter.set_authorization_check(lambda *_args: True)
        self.adapter._exec_approval_state["approval1"] = "agent:main:max:dm:456"
        self.adapter._api.request = AsyncMock(return_value={"success": True})
        update = {
            "update_type": "message_callback",
            "callback": {
                "callback_id": "callback.1",
                "payload": "appr:approval1:session",
                "user": {"user_id": 123},
            },
            "message": {
                "recipient": {"chat_id": 456, "chat_type": "dialog"},
                "body": {"text": "Approval requested"},
            },
        }
        with patch("tools.approval.resolve_gateway_approval", return_value=1) as resolver:
            claimed = await self.adapter._dispatch_interaction_callback(update)
        self.assertTrue(claimed)
        resolver.assert_called_once_with("agent:main:max:dm:456", "session")
        request = self.adapter._api.request.await_args
        self.assertEqual(request.args[:2], ("POST", "/answers"))
        self.assertEqual(request.kwargs["params"], {"callback_id": "callback.1"})
        self.assertEqual(request.kwargs["body"]["message"]["attachments"], [])
        self.assertIn("Разрешено на сессию", request.kwargs["body"]["message"]["text"])

    async def test_unauthorized_approval_callback_is_rejected(self):
        self.adapter.set_authorization_check(lambda *_args: False)
        self.adapter._exec_approval_state["approval1"] = "agent:main:max:dm:456"
        self.adapter._api.request = AsyncMock(return_value={"success": True})
        update = {
            "update_type": "message_callback",
            "callback": {
                "callback_id": "callback.2",
                "payload": "appr:approval1:once",
                "user": {"user_id": 999},
            },
            "message": {
                "recipient": {"chat_id": 456, "chat_type": "dialog"},
                "body": {"text": "Approval requested"},
            },
        }
        with patch("tools.approval.resolve_gateway_approval") as resolver:
            claimed = await self.adapter._dispatch_interaction_callback(update)
        self.assertTrue(claimed)
        resolver.assert_not_called()
        self.assertEqual(
            self.adapter._api.request.await_args.kwargs["body"],
            {"notification": "Нет доступа"},
        )

    async def test_slash_confirm_sends_three_buttons(self):
        self.adapter._api.request = AsyncMock(
            return_value={"message": {"body": {"mid": "confirm.1"}}}
        )
        result = await self.adapter.send_slash_confirm(
            "42",
            "Reload MCP",
            "Reload providers?",
            "agent:main:max:dm:42",
            "confirm1",
        )
        self.assertTrue(result.success)
        keyboard = self.adapter._api.request.await_args.kwargs["body"]["attachments"][0]
        payloads = [
            button["payload"]
            for row in keyboard["payload"]["buttons"]
            for button in row
        ]
        self.assertEqual(
            payloads,
            ["sc:once:confirm1", "sc:always:confirm1", "sc:cancel:confirm1"],
        )

    async def test_slash_confirm_callback_resolves(self):
        self.adapter.set_authorization_check(lambda *_args: True)
        self.adapter._slash_confirm_state["confirm1"] = "agent:main:max:dm:456"
        self.adapter._api.request = AsyncMock(return_value={"success": True})
        update = {
            "update_type": "message_callback",
            "callback": {
                "callback_id": "callback.3",
                "payload": "sc:always:confirm1",
                "user": {"user_id": 123},
            },
            "message": {
                "recipient": {"chat_id": 456, "chat_type": "dialog"},
                "body": {"text": "Reload providers?"},
            },
        }
        resolver = AsyncMock(return_value=None)
        with patch("tools.slash_confirm.resolve", new=resolver):
            claimed = await self.adapter._dispatch_interaction_callback(update)
        self.assertTrue(claimed)
        resolver.assert_awaited_once_with(
            "agent:main:max:dm:456",
            "confirm1",
            "always",
        )

    async def test_clarify_sends_choice_buttons(self):
        self.adapter._api.request = AsyncMock(
            return_value={"message": {"body": {"mid": "clarify.1"}}}
        )
        result = await self.adapter.send_clarify(
            "42",
            "Choose mode",
            ["Safe", "Fast"],
            "clarify1",
            "agent:main:max:dm:42",
        )
        self.assertTrue(result.success)
        keyboard = self.adapter._api.request.await_args.kwargs["body"]["attachments"][0]
        payloads = [
            button["payload"]
            for row in keyboard["payload"]["buttons"]
            for button in row
        ]
        self.assertEqual(
            payloads,
            ["cl:clarify1:0", "cl:clarify1:1", "cl:clarify1:other"],
        )

    async def test_clarify_callback_resolves_choice(self):
        self.adapter.set_authorization_check(lambda *_args: True)
        self.adapter._clarify_state["clarify1"] = (
            "agent:main:max:dm:456",
            ["Safe", "Fast"],
        )
        self.adapter._api.request = AsyncMock(return_value={"success": True})
        update = {
            "update_type": "message_callback",
            "callback": {
                "callback_id": "callback.4",
                "payload": "cl:clarify1:1",
                "user": {"user_id": 123},
            },
            "message": {
                "recipient": {"chat_id": 456, "chat_type": "dialog"},
                "body": {"text": "Choose mode"},
            },
        }
        with patch("tools.clarify_gateway.resolve_gateway_clarify", return_value=True) as resolver:
            claimed = await self.adapter._dispatch_interaction_callback(update)
        self.assertTrue(claimed)
        resolver.assert_called_once_with("clarify1", "Fast")

    async def test_durable_marker_and_dedup(self):
        self.adapter._open_state()
        self.adapter._store_marker(1234)
        self.assertEqual(self.adapter._load_marker(), 1234)
        self.assertFalse(self.adapter._was_processed("message:m1"))
        self.adapter._remember_processed("message:m1")
        self.assertTrue(self.adapter._was_processed("message:m1"))


if __name__ == "__main__":
    unittest.main()

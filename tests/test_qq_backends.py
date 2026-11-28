"""Run with the MaiBot plugin SDK installed: python -m unittest discover -s tests."""

import asyncio
import importlib.util
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
from threading import Thread
import unittest
from unittest.mock import AsyncMock, patch

from maibot_sdk import PluginContext


root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("theater_under_test", root / "plugin.py", submodule_search_locations=[str(root)])
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
backend = sys.modules[spec.name + ".qq_backend"]


class BackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = package.create_plugin()
        self.calls = []
        self.replies = {"get_login_info": {"user_id": 76543210}}
        self.stream = {"stream_id": "s", "platform": "qq", "account_id": "76543210",
                       "group_id": "87654321", "user_id": ""}
        self.node = {"user_id": "12345678", "nickname": "甲", "segments": [{"type": "text", "data": "你好"}]}
        fixture = self

        class OneBot(BaseHTTPRequestHandler):
            def do_POST(self):
                name = self.path.lstrip("/")
                args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fixture.calls.append((name, args, self.headers.get("Authorization")))
                data = fixture.replies.get(name, {"message_id": 42})
                code = 302 if data == "redirect" else 200
                result = {"status": "failed", "retcode": 1404} if data == "fail" else {"status": "ok", "retcode": 0, "data": data}
                self.send_response(code)
                if code == 302:
                    self.send_header("Location", "/other")
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), OneBot)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        self.thread.start()
        self.bot._set_context(PluginContext("local.qq-dialogue-forward", rpc_call=self.rpc))
        self.select("onebot_http")
        self.token = patch.dict(os.environ, {"THEATER_DUMMY_TEST_TOKEN": "test-only"})
        self.token.start()

    def select(self, mode):
        cfg = self.bot.get_default_config()
        cfg["connection"].update(mode=mode, http_url=f"http://127.0.0.1:{self.server.server_port}",
                                 token_env="THEATER_DUMMY_TEST_TOKEN")
        self.bot.set_plugin_config(cfg)

    async def asyncTearDown(self):
        self.token.stop()
        await asyncio.to_thread(self.server.shutdown)
        self.server.server_close()
        self.thread.join()

    async def rpc(self, method, plugin_id, payload):
        self.assertEqual(method, "cap.call")
        self.assertEqual(payload["capability"], "chat.get_all_streams")
        return {"success": True, "streams": [self.stream]}

    async def send(self):
        return await self.bot.send_card([self.node], "s", self.bot.config.access)

    async def test_group_and_private_forward(self):
        self.node["segments"].append({"type": "emoji", "binary_data_base64": "YWJj"})
        for private in (False, True):
            if private:
                self.stream.update(group_id="", user_id="34567890")
            self.assertTrue(await self.send())
            action, params, auth = self.calls[-1]
            self.assertEqual(auth, "Bearer test-only")
            self.assertEqual(action, "send_private_forward_msg" if private else "send_group_forward_msg")
            self.assertEqual(params["user_id" if private else "group_id"], 34567890 if private else 87654321)
            [node] = params["messages"]
            self.assertEqual(node["data"]["nickname"], "甲")
            self.assertEqual(node["data"]["user_id"], "12345678")
            text, image = node["data"]["content"]
            self.assertEqual(text["data"]["text"], "你好")
            self.assertEqual(image["data"], {"file": "base64://YWJj", "sub_type": 1})

    async def test_wrong_account_does_not_send(self):
        self.replies["get_login_info"] = {"user_id": 11111111}
        with self.assertRaisesRegex(ValueError, "会话不一致"):
            await self.send()
        self.assertEqual([c[0] for c in self.calls], ["get_login_info"])

    async def test_failed_or_unconfirmed_write_not_replayed(self):
        for reply in ("fail", {}, "redirect"):
            self.calls.clear()
            self.replies["send_group_forward_msg"] = reply
            with self.assertRaises(ValueError):
                await self.send()
            self.assertEqual([c[0] for c in self.calls], ["get_login_info", "send_group_forward_msg"])

    async def test_protected_speaker_checked_before_http(self):
        self.bot.config.access.protected_users = ["12345678"]
        with self.assertRaises(package.ForwardPermissionError):
            await self.send()
        self.assertFalse(self.calls)

    async def test_reaction_targets_real_group_message(self):
        self.replies["get_msg"] = {"message_id": -3, "group_id": 87654321}
        response = await self.bot.react_to_message("-3", "赞", platform="qq", stream_id="s", group_id="87654321")
        self.assertTrue(response["success"], response)
        self.assertEqual(self.calls[-1][:2], ("set_msg_emoji_like", {"message_id": -3, "emoji_id": "76", "set": True}))

    async def test_repeater_calls_use_onebot_actions(self):
        self.replies["get_group_member_info"] = {"user_id": 12345678, "group_id": 87654321, "card": "原名"}
        g = self.bot.group_interactions
        self.assertEqual((await g.member("87654321", "12345678"))["card"], "原名")
        await g.action("group.set_group_card", params={"user_id": 12345678, "group_id": 87654321, "card": ""})
        await g.action("message.forward_group_single_msg", params={"group_id": 87654321, "message_id": -9})
        self.assertEqual([c[0] for c in self.calls], ["get_group_member_info", "set_group_card", "forward_group_single_msg"])
        self.assertEqual(self.calls[1][1]["card"], "")

    async def test_native_routing_and_ambiguity(self):
        for mode, namespace in backend.NAMESPACES.items():
            self.select(mode)
            with patch.object(self.bot.ctx.api, "call", new_callable=AsyncMock) as call:
                call.return_value = {"user_id": 12345678}
                await self.bot.group_interactions.api("system.get_login_info")
                call.assert_awaited_once_with(namespace + ".system.get_login_info")
                call.reset_mock()
                call.return_value = {"success": False, "error": "API 名称不唯一"}
                with self.assertRaisesRegex(RuntimeError, "不唯一"):
                    await self.bot.group_interactions.action("group.set_group_card", params={"card": "甲"})
                self.assertEqual(call.await_count, 1)

    async def test_connection_is_stable_during_account_operation(self):
        self.select("napcat")
        with backend.connection_scope(self.bot):
            self.select("snowluma")
            with patch.object(self.bot.ctx.api, "call", new_callable=AsyncMock) as call:
                await self.bot.group_interactions.api("system.get_login_info")
                call.assert_awaited_once_with("maibot-team.napcat-adapter.adapter.napcat.system.get_login_info")
        self.assertEqual(backend.connection(self.bot).mode, "snowluma")

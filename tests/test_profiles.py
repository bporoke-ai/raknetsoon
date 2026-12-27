"""Profile selection and Telegram flow, with no network or child processes."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.request import HTTPSHandler

import game_servers
import main
import rakbot


class ProfileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.servers = root / "servers.txt"
        self.fallback = root / "servers_fallback.txt"
        self.response = MagicMock()
        self.response.__enter__.return_value = self.response
        self.response.code = self.response.status = 200
        self.response.read.return_value = b"[]"
        self.https = Mock(return_value=self.response)
        self.context = SimpleNamespace(user_data={}, bot_data={})
        progress = SimpleNamespace(text="", edit_text=AsyncMock())
        self.update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1), callback_query=None,
            effective_chat=SimpleNamespace(type="private", send_message=AsyncMock(return_value=progress)),
        )
        self.launch = Mock(side_effect=self.fake_launch)
        for change in (
            patch.dict(os.environ, BOT_MAX="2", BOT_OWNER_ID="1"),
            patch.multiple(rakbot, ROOT=root, DATA=root / ".bbot", launch=self.launch),
            patch.object(main, "resource_snapshot", return_value=None),
            patch.object(main.asyncio, "to_thread", side_effect=lambda fn, *args: fn(*args)),
            patch.object(HTTPSHandler, "https_open", self.https),
        ):
            change.start()
            self.addCleanup(change.stop)

    @staticmethod
    def fake_launch(ip, port, nick, mode, password, proxy, tutorial):
        path = rakbot.get_profile(ip, port, nick, password)
        process = SimpleNamespace(poll=lambda: 0, returncode=0)
        return process, path.with_name("status.json")

    async def send(self, *values):
        for value in values:
            msg = SimpleNamespace(text=value, delete=AsyncMock())
            self.update.message = self.update.effective_message = msg
            await main.receive_text(self.update, self.context)
        if "launch_task" in self.context.bot_data:
            await self.context.bot_data["launch_task"]

    def test_build_telegram_application_with_environment_proxy(self):
        # Build the real HTTP clients but never start polling or open a socket.
        with (patch.dict(os.environ, {"BOT_TOKEN": "123:offline",
                                      "ALL_PROXY": "socks5://127.0.0.1:1080"}, clear=False),
              patch.object(main.Application, "run_polling", autospec=True) as polling):
            main.main()
            polling.assert_called_once()

    async def test_kiosk_button_only_queues_for_the_displayed_stage(self):
        status = self.servers.with_name("status.json")
        status.write_text(json.dumps({"state": "submitted", "tutorial_stage": 2}))
        entry = {"process": SimpleNamespace(poll=lambda: None), "status": status, "tutorial_enabled": True}
        self.context.bot_data.update(batch="abc", bots={1: entry})
        keyboard = main.bot_keyboard(self.context, 1, entry)
        buttons = {b.text: b.callback_data for row in keyboard.inline_keyboard for b in row}
        query = self.update.callback_query = SimpleNamespace(
            data=buttons["Повторить у ларька"], message=SimpleNamespace(),
            answer=AsyncMock(), edit_message_text=AsyncMock())
        await main.button_callback(self.update, self.context)
        request = status.with_name("control_request.json")
        job = json.loads(request.read_text())
        self.assertEqual((job["action"], job["value"]), ("tutorial_pickup", 2))
        request.unlink()
        status.write_text(json.dumps({"state": "submitted", "tutorial_stage": 4}))
        await main.button_callback(self.update, self.context)
        self.assertFalse(request.exists())
        self.assertIn("изменилось", query.edit_message_text.call_args.args[0])

    def test_servers_utf8_comments_whitespace_and_duplicates(self):
        self.assertEqual(game_servers.read_servers(self.servers), [])
        self.servers.write_text("\ufeff# тест\n\n1.1.1.1:1\n1.1.1.1 1 # повтор\n8.8.8.8 : 65535\n")
        self.assertEqual(game_servers.read_servers(self.servers), [("1.1.1.1", 1), ("8.8.8.8", 65535)])

    def test_invalid_line_stops_list(self):
        for value in ("127.0.0.1:80", "10.0.0.1:80", "224.1.2.3:80", "1.1.1.1:0",
                      "1.1.1.1:65536", "1.1.1.1:-1", "1.1.1.1", "1.1.1.1:80:80", "host:80"):
            with self.subTest(value=value):
                self.servers.write_text("1.1.1.1:1000\n" + value)
                with self.assertRaisesRegex(ValueError, "строку 2"):
                    game_servers.read_servers(self.servers)

    def test_bundled_fallback(self):
        path = Path(game_servers.__file__).with_name("servers_fallback.txt")
        self.assertEqual(len(game_servers.read_servers(path)), 94)

    async def test_api_filters_rows_and_duplicates(self):
        main.save_settings(tutorial=True)
        self.fallback.write_text("8.8.8.8:5678")
        self.response.read.return_value = json.dumps([
            {"ip": "1.1.1.1", "port": "1234"}, {"ip": "1.1.1.1", "port": 1234},
            {"ip": "8.8.4.4", "port": 1234}, {"ip": "127.0.0.1", "port": 1234},
            {"ip": "1.1.1.1", "port": 70000}, {"ip": 0x01010101, "port": 5678},
            None, {"port": "1234"}, {"ip": "1.1.1.1"}, {},
        ]).encode()
        await main.begin_mode(self.update, self.context, "auto")
        self.assertEqual(self.context.user_data["servers"], [("1.1.1.1", 1234), ("8.8.4.4", 1234)])
        self.https.assert_called_once()
        request = self.https.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.blackrussia.online/client/servers.json")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(request.timeout, 4)
        self.response.read.assert_called_once_with(game_servers.MAX_BYTES + 1)
        self.response.__exit__.assert_called_once()

    def test_https_proxy_from_environment(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.example:1234"}, clear=True):
            game_servers.fetch_servers()
        self.assertEqual(self.https.call_args.args[0].host, "proxy.example:1234")

    async def test_catalog_failure_uses_fallback_and_shows_warning(self):
        main.save_settings(tutorial=True)
        self.fallback.write_text("8.8.8.8:5678")
        for result in (TimeoutError(), b"broken", b"[]", b"{}", b"x" * (game_servers.MAX_BYTES + 1)):
            self.response.read.side_effect = [result]
            await main.begin_mode(self.update, self.context, "auto")
            self.assertEqual(self.context.user_data["servers"], [("8.8.8.8", 5678)])
            self.assertIn("резервную копию", self.update.effective_chat.send_message.call_args.args[0])

    async def test_redirect_is_not_followed(self):
        self.response.code = self.response.status = 302
        self.response.info.return_value = {"location": "https://example.com/redirected"}
        servers, _ = await game_servers.tutorial_servers(rakbot.ROOT)
        self.assertFalse(servers)
        self.https.assert_called_once()
        self.response.read.assert_not_called()

    def test_server_and_digit_drawn_per_account(self):
        servers = [("1.1.1.1", 1000), ("8.8.8.8", 2000)]
        with patch.object(rakbot, "random_nick", side_effect=["Ivan_Petrov", "Max_Ivanov"]), \
                patch.object(main.secrets, "choice", side_effect=[servers[1], "0", servers[0], "9"]):
            accounts = main.auto_accounts(2, servers, True)
        self.assertEqual(accounts, [(*servers[1], "Ivan_Petrov", "000000"),
                                    (*servers[0], "Max_Ivanov", "999999")])

    async def test_tutorial_selects_before_launch_and_persists_profile(self):
        main.save_settings(tutorial=True)
        self.servers.write_text("1.1.1.1:1234")
        await main.begin_mode(self.update, self.context, "auto")
        self.https.assert_not_called()
        self.assertIn("10 вариантов", self.update.effective_chat.send_message.call_args.args[0])
        self.servers.write_text("8.8.8.8:5678")
        await self.send("3")
        self.launch.assert_not_called()
        await self.send("1")
        entry = self.context.bot_data["bots"][1]
        self.assertEqual(entry["endpoint"], "1.1.1.1:1234")
        self.assertTrue(entry["tutorial_enabled"])
        self.assertRegex(entry["nick"], r"^[A-Z][a-z]+_[A-Z][a-z]+$")
        profile = json.loads(entry["status"].with_name("account.json").read_text())
        self.assertRegex(profile["password"], r"^([0-9])\1{5}$")
        self.assertEqual(profile["nick"], entry["nick"])
        self.assertIn("Сервер: 1.1.1.1:1234", main.format_status(1, entry))
        self.assertNotIn("password", entry)

    async def test_empty_list_accepts_manual_address(self):
        main.save_settings(tutorial=True)
        self.servers.write_text("# пустой список\n")
        await main.begin_mode(self.update, self.context, "auto")
        await self.send("1", "1.1.1.1", "1234")
        ip, port, _, mode, password, _, enabled = self.launch.call_args.args
        self.assertEqual((ip, port, mode, enabled), ("1.1.1.1", 1234, "auto", True))
        self.assertRegex(password, r"^([0-9])\1{5}$")

    async def test_invalid_server_never_starts_queue(self):
        main.save_settings(tutorial=True)
        self.servers.write_text("invalid")
        await main.begin_mode(self.update, self.context, "auto")
        self.assertIn("строку 1", self.update.effective_chat.send_message.call_args.args[0])
        self.assertFalse(self.context.user_data)
        self.launch.assert_not_called()
        self.https.assert_not_called()

    async def test_normal_auto_uses_original_password_generator(self):
        self.servers.write_text("invalid")
        await main.begin_mode(self.update, self.context, "auto")
        await self.send("1", "8.8.8.8", "5678")
        self.https.assert_not_called()
        ip, port, _, mode, password, _, enabled = self.launch.call_args.args
        self.assertEqual((ip, port, mode, password, enabled), ("8.8.8.8", 5678, "auto", None, False))

    async def test_existing_account_ignores_tutorial(self):
        main.save_settings(tutorial=True)
        self.servers.write_text("invalid")
        await main.begin_mode(self.update, self.context, "existing")
        await self.send("8.8.8.8", "5678", "Ivan_Petrov", "previous")
        self.https.assert_not_called()
        self.launch.assert_called_once_with("8.8.8.8", 5678, "Ivan_Petrov", "existing", "previous", None, False)

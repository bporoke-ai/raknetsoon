"""Telegram callbacks for the dedicated story mode. No connections or subprocesses."""

import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import main


class StoryMenuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = SimpleNamespace(user_data={}, bot_data={})
        progress = SimpleNamespace(text="", edit_text=AsyncMock())
        self.update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(type="private", send_message=AsyncMock(return_value=progress)),
        )
        self.screen = AsyncMock()
        self.launch = Mock(return_value=(SimpleNamespace(poll=lambda: 0), None))
        self.servers = AsyncMock(return_value=([("1.1.1.1", 5001)], "Тестовый список."))
        self.profile = Mock()
        self.profile.is_file.return_value = False
        self.profile.exists.return_value = False
        self.settings = {"tutorial": False}
        for change in (
            patch.dict(os.environ, BOT_OWNER_ID="1", BOT_MAX="1"),
            patch.object(main, "show_screen", self.screen),
            patch.object(main, "load_settings", return_value=self.settings),
            patch.object(main, "tutorial_servers", self.servers),
            patch.object(main, "resource_snapshot", return_value=None),
            patch.object(main.rakbot, "launch", self.launch),
            patch.object(main.rakbot, "profile_path", return_value=self.profile),
            patch.object(main.asyncio, "to_thread", side_effect=lambda fn, *args: fn(*args)),
        ):
            change.start()
            self.addCleanup(change.stop)

    def buttons(self):
        rows = self.screen.call_args.kwargs["reply_markup"].inline_keyboard
        return {button.text: button.callback_data for row in rows for button in row}

    async def press(self, label):
        self.update.callback_query = SimpleNamespace(data=self.buttons()[label], answer=AsyncMock())
        await main.button_callback(self.update, self.context)

    async def send(self, *values):
        self.update.callback_query = None
        for value in values:
            self.update.message = self.update.effective_message = SimpleNamespace(text=value, delete=AsyncMock())
            await main.receive_text(self.update, self.context)

    async def open_story(self):
        await main.start(self.update, self.context)
        await self.press("📚 Дядя Слава")
        for phrase in ("игровую валюту", "Статус", "паузу", "шести одинаковых цифр"):
            self.assertIn(phrase, self.screen.call_args.args[1])
        self.launch.assert_not_called()
        self.servers.assert_not_awaited()

    async def test_story_new_profile(self):
        await self.open_story()
        await self.press("Новый персонаж")
        await self.send("2")
        self.launch.assert_not_called()
        await self.send("1")
        await self.context.bot_data["launch_task"]
        self.servers.assert_awaited_once()
        ip, port, nick, mode, password, proxy, tutorial = self.launch.call_args.args
        self.assertEqual((ip, port, mode, proxy, tutorial), ("1.1.1.1", 5001, "auto", None, True))
        self.assertRegex(nick, r"^[A-Z][a-z]+_[A-Z][a-z]+$")
        self.assertRegex(password, r"^([0-9])\1{5}$")
        self.assertTrue(self.context.bot_data["bots"][1]["tutorial_enabled"])

    async def test_story_existing_account(self):
        await self.open_story()
        await self.press("Продолжить на аккаунте")
        await self.send("8.8.8.8", "5125", "Ivan_Petrov", "existing-password")
        await self.context.bot_data["launch_task"]
        self.launch.assert_called_once_with("8.8.8.8", 5125, "Ivan_Petrov", "existing", "existing-password", None, True)
        self.servers.assert_not_awaited()
        self.update.effective_message.delete.assert_awaited_once()

    async def test_story_saved_password(self):
        self.profile.is_file.return_value = True
        await self.open_story()
        await self.press("Продолжить на аккаунте")
        await self.send("8.8.8.8", "5125", "Ivan_Petrov")
        await self.press("Использовать сохранённый пароль")
        await self.context.bot_data["launch_task"]
        self.launch.assert_called_once_with("8.8.8.8", 5125, "Ivan_Petrov", "existing", None, None, True)
        self.servers.assert_not_awaited()

    async def test_cancel_does_not_enable_tutorial_for_normal_login(self):
        await self.open_story()
        await self.press("Продолжить на аккаунте")
        await self.press("↩ Отмена")
        await self.press("↩ Назад")
        await self.press("👤 Существующий аккаунт")
        await self.send("8.8.8.8", "5125", "Ivan_Petrov", "existing-password")
        await self.context.bot_data["launch_task"]
        self.launch.assert_called_once_with("8.8.8.8", 5125, "Ivan_Petrov", "existing", "existing-password", None, False)

    def test_waiting_reason_displayed_only_when_story_is_active(self):
        reason = "Жду появления учебной машины"
        status = {"tutorial": "waiting_car", "tutorial_stage": 5, "tutorial_waiting": reason}
        summary = main.tutorial_summary(status, True)
        self.assertIn("Этап 5 из 30", summary)
        self.assertIn(reason, summary)
        self.assertNotIn(reason, main.tutorial_summary(status, False))
        self.assertNotIn(reason, main.tutorial_summary(dict(status, tutorial_paused=True), True))
        self.assertNotIn(reason, main.tutorial_summary(dict(status, tutorial="completed"), True))

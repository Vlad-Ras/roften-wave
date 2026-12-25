"""Only Telegram API traffic opts into the private proxy."""
import asyncio
import unittest
from unittest.mock import patch

from roften_wave.config import load_config
from roften_wave import telegram_bot


class ProxyConfigTests(unittest.TestCase):
    def test_default_is_direct(self):
        with patch.dict("os.environ", {}, clear=True):
            cfg = load_config()
            self.assertEqual(cfg.telegram_proxy_url, "")
        with patch.object(telegram_bot, "Bot") as bot, patch.object(telegram_bot, "AiohttpSession") as session:
            telegram_bot.create_bot(cfg)
            bot.assert_called_once_with(cfg.telegram_token)
            session.assert_not_called()

    def test_proxy_is_only_passed_to_bot_session(self):
        proxy = "http://test:example@telegram-proxy:10809"
        with patch.dict("os.environ", {"TELEGRAM_PROXY_URL": proxy}, clear=True):
            cfg = load_config()
            self.assertEqual(cfg.telegram_proxy_url, proxy)
            self.assertNotIn(proxy, repr(cfg))
        with patch.object(telegram_bot, "Bot") as bot, patch.object(telegram_bot, "AiohttpSession") as session:
            telegram_bot.create_bot(cfg)
            session.assert_called_once_with(proxy=proxy)
            bot.assert_called_once_with(cfg.telegram_token, session=session.return_value)

    def test_real_connector_configures_http_proxy(self):
        async def run():
            from aiogram.client.session.aiohttp import AiohttpSession
            proxy = "http://test:example@telegram-proxy:10809"
            with patch.dict("os.environ", {"TELEGRAM_PROXY_URL": proxy, "TELEGRAM_BOT_TOKEN": "100:example"}, clear=True):
                bot = telegram_bot.create_bot(load_config())
            self.assertIsInstance(bot.session, AiohttpSession)
            self.assertEqual(bot.session.proxy, proxy)
            await bot.session.close()
        asyncio.run(run())

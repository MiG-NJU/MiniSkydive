import unittest
from unittest.mock import MagicMock, patch

from windows import account_usage
from windows.native_pet import PET_MODELS, KEYBOARDS, NativePet


class SettingsTests(unittest.TestCase):
    def test_catalog(self):
        self.assertEqual(set(PET_MODELS), {"black", "ragdoll", "orange-tabby", "calico",
                                           "tuxedo", "siamese", "dafeiyu"})
        self.assertEqual(set(KEYBOARDS), {"65", "98", "108", "macbook"})
        self.assertIsNone(NativePet.launch("unknown"))
        self.assertIsNone(NativePet.launch("black", "unknown"))

    def test_balance(self):
        for currency, expected in (("CNY", "¥110.00"), ("USD", "$110.00"), ("other", "—")):
            data = {"balance_infos": [{"currency": currency, "total_balance": "110.00"}]}
            self.assertEqual(account_usage.balance(data), expected)

    @patch.object(account_usage, "build_opener")
    def test_official_only(self, build):
        import os
        import tempfile
        import sys
        from pathlib import Path
        for url in ("https://example.org", "https://api.deepseek.com@host", "http://api.deepseek.com"):
            self.assertIsNone(account_usage.fetch_usage({"url": url, "token": "test"}))
        build.assert_not_called()
        response = build.return_value.open.return_value.__enter__.return_value
        response.read.return_value = b'{"balance_infos":[{"currency":"CNY","total_balance":"1.20"}]}'
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, LOCALAPPDATA=folder), \
                patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "src"), *sys.path]):
            from skydive_agent.deepseek_usage import record, totals
            record("test", {"total_tokens": 128})
            record("test", {"total_tokens": 10})
            self.assertEqual(totals("other"), (0, 0))
            settings = {"url": "https://api.deepseek.com/v1", "token": "test"}
            self.assertEqual(account_usage.fetch_usage(settings), ("¥1.20", "2", "138"))
            request = build.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.deepseek.com/user/balance")
            build.return_value.open.side_effect = TimeoutError
            self.assertEqual(account_usage.fetch_usage(settings), ("—", "2", "138"))
        self.assertIsNone(account_usage.NoRedirect().redirect_request(None))

    def test_keyboard_changes(self):
        from windows.companion import Companion
        view = MagicMock(saving=False, keyboard="65", appearance="dafeiyu")
        Companion.choose_keyboard(view, "108")
        view.switch_appearance.assert_called_once_with("dafeiyu", remember=False, reload=True)
        view.save_keyboard.assert_called_once_with("108")
        Companion.choose_keyboard(view, "invalid")
        self.assertEqual(view.keyboard, "108")

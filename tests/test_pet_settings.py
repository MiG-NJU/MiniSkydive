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

    def test_snapshot(self):
        today = {"requests": 3673, "total_tokens": 416000000}
        self.assertEqual(account_usage.snapshot({"balance": 69.27, "usage": {"today": today}}),
                         ("$69.27", "3,673", "4.16亿"))
        self.assertEqual(account_usage.snapshot({"data": {"balance": 0, "today": {"requests": 0}}}),
                         ("$0.00", "0", "—"))
        self.assertEqual(account_usage.snapshot({"remaining": 99}), ("—", "—", "—"))

    @patch.object(account_usage, "build_opener")
    def test_same_origin(self, build):
        for url in ("http://example.org", "https://name@host", "https://host?target=bad"):
            self.assertIsNone(account_usage.fetch_usage({"url": url, "token": "test"}))
        build.assert_not_called()
        response = build.return_value.open.return_value.__enter__.return_value
        response.read.return_value = b'{"balance": 2}'
        for path in ("/api", "/api/v1/"):
            result = account_usage.fetch_usage({"url": "https://example.org" + path, "token": "test"})
            self.assertEqual(result[0], "$2.00")
            request = build.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://example.org/api/v1/usage")
            self.assertEqual(request.get_header("Authorization"), "Bearer test")
        self.assertIsNone(account_usage.NoRedirect().redirect_request(None))

    def test_keyboard_changes(self):
        from windows.companion import Companion
        view = MagicMock(saving=False, keyboard="65", appearance="dafeiyu")
        Companion.choose_keyboard(view, "108")
        view.switch_appearance.assert_called_once_with("dafeiyu", remember=False, reload=True)
        view.save_keyboard.assert_called_once_with("108")
        Companion.choose_keyboard(view, "invalid")
        self.assertEqual(view.keyboard, "108")

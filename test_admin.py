import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import admin


class AdminTests(unittest.TestCase):
    def test_group_pairing_requires_intended_user_and_terminal_confirmation(self):
        def updates(token, method, data):
            code = "hook_code"
            self.assertEqual(method, "getUpdates")
            return [
                {"update_id": index, "message": {
                    "from": {"id": sender}, "chat": {"id": -100123, "type": "supergroup", "title": "Ops"},
                    "text": f"/pair@hook_bot {code}",
                }}
                for index, sender in [(1, 21), (2, 42)]
            ]

        with patch.object(admin, "bot_api", side_effect=updates), \
                patch.object(admin.secrets, "token_urlsafe", return_value="code"), \
                patch("builtins.input", return_value="y") as confirm, contextlib.redirect_stdout(io.StringIO()):
            binding = admin.pair_bot("fake", {"username": "hook_bot"}, group=True, owner=42)
        confirm.assert_called_once()
        self.assertEqual(binding, {"chat_id": -100123, "owner": 42, "offset": 3})

    def test_release_can_upgrade_legacy_launcher(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            installed, launcher, unit = root / "share/telegram-hook", root / "bin/th", root / "systemd/hook.service"
            launcher.parent.mkdir()
            launcher.write_text('#!/bin/sh\nexec python3 "$HOME/telegram-hook/telegram_hook.py" attach "$@"\n')
            with patch.multiple(admin, INSTALL=installed, LAUNCHER=launcher, UNIT=unit), \
                    patch.object(admin, "systemctl") as systemctl:
                admin.write_release()
                admin.write_release()
            self.assertEqual(launcher.resolve(), installed / "th")
            self.assertTrue((installed / "admin.py").is_file())
            self.assertIn("%h/.local/share/telegram-hook/telegram_hook.py", unit.read_text())
            self.assertEqual(systemctl.call_count, 2)

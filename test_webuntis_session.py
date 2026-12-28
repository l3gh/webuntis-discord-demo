import unittest
from unittest.mock import patch

import discord_bot as app
import legacy_bot as untis


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.logins = self.enterContext(patch.object(app, "webuntis_login", side_effect=[
            ("school", "endpoint", "first", {}), ("school", "endpoint", "second", {})]))
        self.rpc = self.enterContext(patch.object(untis, "rpc"))
        self.enterContext(patch.object(app, "_session", None))

    def test_live_login_is_reused(self):
        self.assertIs(app.webuntis_connection(), app.webuntis_connection())
        self.assertEqual(self.logins.call_count, 1)

    def test_expired_login_is_replaced(self):
        app.webuntis_connection()
        self.rpc.side_effect = untis.WebUntisApiError(-8520, "not authenticated", "getLatestImportTime")
        self.assertEqual(app.webuntis_connection()[2], "second")

    def test_unreachable_server_does_not_trigger_a_login(self):
        app.webuntis_connection()
        self.rpc.side_effect = RuntimeError("Could not reach WebUntis")
        with self.assertRaisesRegex(RuntimeError, "Could not reach"):
            app.webuntis_connection()
        self.assertEqual(self.logins.call_count, 1)

    def test_keepalive_never_logs_in_or_raises(self):
        app.keep_session_alive()
        self.rpc.assert_not_called()
        session = app.webuntis_connection()
        self.rpc.side_effect = RuntimeError("Could not reach WebUntis")
        app.keep_session_alive()
        self.rpc.assert_called_once_with("first", "endpoint", "getLatestImportTime", {})
        self.assertIs(app._session, session)
        self.assertEqual(self.logins.call_count, 1)

    def test_shutdown_logs_out_even_after_an_error(self):
        app.webuntis_connection()
        with patch.object(untis, "load_config", return_value={"DISCORD_BOT_TOKEN": "x"}), \
             patch.object(app.signal, "signal"), \
             patch.object(app.bot, "run", side_effect=RuntimeError("crash")), \
             self.assertRaisesRegex(RuntimeError, "crash"):
            app.main()
        self.rpc.assert_called_once_with("first", "endpoint", "logout", {})


if __name__ == "__main__":
    unittest.main()

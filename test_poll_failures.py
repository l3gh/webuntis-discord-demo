import http.client
import io
import json
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord_bot as app
import legacy_bot as untis


def api_error(code=-32000, method="getTimetable"):
    return untis.WebUntisApiError(code, "private\ndetail", method)


class RpcErrorTests(unittest.TestCase):
    def test_error_names_the_failing_request(self):
        response = Mock()
        response.__enter__ = Mock(return_value=io.BytesIO(json.dumps(
            {"error": {"code": -8504, "message": "bad credentials"}}).encode()))
        response.__exit__ = Mock(return_value=False)
        opener = SimpleNamespace(open=Mock(return_value=response))
        with self.assertRaises(untis.WebUntisApiError) as caught:
            untis.rpc(opener, "https://example.invalid", "authenticate", {"password": "hunter2"})
        self.assertEqual((caught.exception.code, caught.exception.method), ("-8504", "authenticate"))
        self.assertNotIn("hunter2", str(caught.exception))
        self.assertEqual(app.command_error_detail(caught.exception), "WebUntis API error -8504 from authenticate")

    def test_unreachable_error_names_the_failing_request(self):
        opener = SimpleNamespace(open=Mock(side_effect=TimeoutError("timed out")))
        with self.assertRaisesRegex(RuntimeError, r"Could not reach WebUntis \(getTimetable\): timed out"):
            untis.rpc(opener, "https://example.invalid", "getTimetable", {})


class FetchRetryTests(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, *results, retry=True):
        self.err = io.StringIO()
        with patch.object(app, "fetch_snapshot", side_effect=results) as self.fetches, \
             patch.object(app.asyncio, "sleep", AsyncMock()) as self.sleep, redirect_stderr(self.err):
            return await app.fetch_snapshot_with_retry(False, retry=retry)

    async def test_recovers_after_one_retry_and_records_the_error(self):
        self.assertEqual(await self.fetch(api_error(), {"ok": True}), {"ok": True})
        self.sleep.assert_awaited_once_with(app.POLL_RETRY_SECONDS)
        self.assertIn("API error -32000", self.err.getvalue())
        self.assertIn("from getTimetable", self.err.getvalue())
        self.assertEqual(self.err.getvalue().count("\n"), 1)

    async def test_retries_only_once(self):
        with self.assertRaises(untis.WebUntisApiError):
            await self.fetch(api_error(), api_error())
        self.assertEqual(self.fetches.call_count, 2)

    async def test_rejected_login_and_manual_checks_are_not_retried(self):
        for error, retry in ((api_error(-8504, "authenticate"), True), (api_error(), False)):
            with self.subTest(code=error.code), self.assertRaises(untis.WebUntisApiError):
                await self.fetch(error, retry=retry)
            self.assertEqual(self.fetches.call_count, 1)
            self.sleep.assert_not_awaited()


class PollAlertTests(unittest.IsolatedAsyncioTestCase):
    async def run_polls(self, results):
        scheduler = SimpleNamespace(wake=Mock(), get=Mock(return_value={"enabled": True}), next_poll=None)
        bot = SimpleNamespace(scheduler=scheduler, wait_until_ready=AsyncMock(), last_error=None,
                              is_closed=Mock(side_effect=[False] * len(results) + [True]),
                              poll_once=AsyncMock(side_effect=results))
        self.err = io.StringIO()
        with patch.object(app, "log_event", AsyncMock()) as log, redirect_stderr(self.err), \
             patch.object(app.schedules, "interval", return_value=0):
            await app.UntisDiscordBot.poll_forever(bot)
        bot.poll_once.assert_awaited_with(retry=True)
        return log

    async def test_posts_from_the_third_failure_without_private_detail(self):
        log = await self.run_polls([api_error()] * 3)
        log.assert_awaited_once()
        self.assertIn("WebUntis API error -32000 from getTimetable", log.await_args.args[1])
        self.assertIn("3 scheduled checks", log.await_args.args[1])
        self.assertNotIn("private", log.await_args.args[1])
        self.assertEqual(self.err.getvalue().count("WebUntis check failed"), 3)

    async def test_success_resets_the_count(self):
        log = await self.run_polls([api_error(), api_error(), {}, api_error(), api_error()])
        log.assert_not_awaited()
        self.assertEqual(self.err.getvalue().count("WebUntis check failed"), 4)


class NetworkRetryTests(unittest.TestCase):
    def open(self, *results):
        self.raw = Mock(side_effect=results)
        with patch.object(app.time, "sleep"):
            return app._with_retries(SimpleNamespace(open=self.raw)).open("url", timeout=25)

    def test_dropped_connections_are_retried(self):
        reset = urllib.error.URLError(ConnectionResetError())
        self.assertEqual(self.open(reset, http.client.RemoteDisconnected(), "ok"), "ok")
        self.assertEqual(self.raw.call_count, 3)
        self.raw.assert_called_with("url", timeout=25)

    def test_timeouts_are_retried_only_once(self):
        for error in (TimeoutError(), urllib.error.URLError(TimeoutError())):
            with self.subTest(error=error), self.assertRaises(type(error)):
                self.open(*[error] * 8)
            self.assertEqual(self.raw.call_count, 2)

    def test_http_errors_are_not_retried(self):
        error = urllib.error.HTTPError("url", 503, "down", {}, None)
        self.addCleanup(error.close)
        with self.assertRaises(urllib.error.HTTPError):
            self.open(error, "ok")
        self.assertEqual(self.raw.call_count, 1)


class PlanMarkerTests(unittest.TestCase):
    def fetch(self, homework, exams):
        opener = SimpleNamespace(open=Mock(side_effect=[
            item if isinstance(item, Exception) else io.BytesIO(item) for item in (homework, exams)]))
        with redirect_stdout(io.StringIO()):
            return untis.fetch_plan_markers("school", date(2026, 11, 16), date(2026, 11, 20), opener)

    def test_failed_request_differs_from_an_empty_list(self):
        homework, exams = b'{"data": {"homeworks": []}}', b'{"data": {"exams": []}}'
        self.assertEqual(self.fetch(homework, exams), ([], []))
        for failure in (TimeoutError(), http.client.IncompleteRead(b""), b"<html>", b'{"error": "down"}', b'{"data": {}}'):
            with self.subTest(failure=failure):
                self.assertEqual(self.fetch(failure, exams), (None, []))
                self.assertEqual(self.fetch(homework, failure), ([], None))

    def test_homework_command_reports_a_failed_request(self):
        with patch.object(app, "webuntis_connection", return_value=("school", "endpoint", object(), {})), \
             patch.object(untis, "load_entity_names", return_value={}), \
             patch.object(untis, "fetch_plan_markers", return_value=(None, [])), \
             self.assertRaisesRegex(RuntimeError, "did not return homework"):
            app.fetch_homework_range(4)


class SnapshotFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_command_needing_failed_data_fails(self):
        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()))
        with patch.object(app.bot, "snapshot", None), \
             patch.object(app, "fetch_snapshot", return_value={"homework": None, "exams": [1]}):
            self.assertEqual(await app.get_snapshot(interaction), {"homework": [], "exams": [1]})
            await app.get_snapshot(interaction, "exams")
            with self.assertRaisesRegex(RuntimeError, "did not return homework"):
                await app.get_snapshot(interaction, "homework")


if __name__ == "__main__":
    unittest.main()

import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord_bot as bot


class HomeworkHelpTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_option_points_to_help(self):
        message = SimpleNamespace(author=SimpleNamespace(bot=False), guild=object(), content=".hw wrong:value", channel=SimpleNamespace(send=AsyncMock()))
        with patch.object(bot, "log_event", new_callable=AsyncMock):
            await bot.bot.on_message(message)
        self.assertEqual(message.channel.send.await_args.args[0], "Invalid option. Use `.hw help` for available options.")

    async def test_help_sends_public_embed_without_fetching(self):
        message = SimpleNamespace(author=SimpleNamespace(bot=False), guild=object(), content=".hw help", channel=SimpleNamespace(send=AsyncMock()))
        with patch.object(bot, "fetch_homework_range") as fetch, patch.object(bot, "log_event", new_callable=AsyncMock):
            await bot.bot.on_message(message)
        fetch.assert_not_called()
        message.channel.send.assert_awaited_once()
        kwargs = message.channel.send.await_args.kwargs
        self.assertNotIn("ephemeral", kwargs)
        self.assertIsNone(kwargs["embed"].title)
        self.assertEqual(kwargs["embed"].colour.value, 0xFF6033)
        self.assertTrue(kwargs["embed"].description.startswith("Defaults:\n`.hw class:all time:4 past:false future:true`\n\n"))
        self.assertIn("`due:yest`, `due:tdy`, `due:tmrw`", kwargs["embed"].description)
        self.assertIn("`range:`", kwargs["embed"].description)


class HomeworkCommandTests(unittest.TestCase):
    def test_embed_shows_assignment_details_and_status(self):
        items = [{"subject": "Maths", "dueDate": "20261106", "date": "20261103",
                  "_teacher_id": 1, "text": "Exercises 110a-f", "completed": False},
                 {"subject": "French", "dueDate": "20261110", "text": "Read page 63", "completed": True}]
        embeds = bot.homework_embeds(items, {"te": {"1": "Kaller"}}, "All subjects", date(2026, 11, 5), date(2026, 12, 3))
        self.assertEqual(len(embeds), 1)
        self.assertIn("**Maths** · due **06.11.2026**", embeds[0].description)
        self.assertIn("Assigned 03.11.2026 · Kaller", embeds[0].description)
        self.assertIn("**French**", embeds[0].description)
        self.assertIn("Not completed", embeds[0].description)
        self.assertIn("-# Completed", embeds[0].description)
        self.assertEqual(embeds[0].colour.value, 0xFF6033)
        self.assertIn("Exercises 110a-f", embeds[0].description)
        self.assertIn("2 assignments", embeds[0].footer.text)

    def test_long_homework_is_paginated_without_losing_text(self):
        detail = "x" * 8000
        embeds = bot.homework_embeds([{"text": detail}], {}, "All subjects", date(2026, 11, 5), date(2026, 12, 3))
        self.assertGreater(len(embeds), 1)
        self.assertTrue(all(len(embed.description) <= 3500 for embed in embeds))
        self.assertEqual(sum(embed.description.count("x") for embed in embeds), len(detail))

    def test_empty_results(self):
        embeds = bot.homework_embeds([], {}, "All subjects", date(2026, 11, 5), date(2026, 12, 3))
        self.assertEqual(embeds[0].description, "No matching homework in this range.")
        self.assertIn("0 assignments", embeds[0].footer.text)

    def test_defaults_and_options(self):
        self.assertEqual(bot.parse_homework_options([]), ("all", 4, False, True))
        self.assertEqual(bot.parse_homework_options(["class:maths", "time:2", "past:false"]), ("maths", 2, False, True))
        self.assertEqual(bot.parse_homework_options(["past:true"]), ("all", 4, True, True))
        self.assertEqual(bot.parse_homework_options(["past:true", "future:false", "range:3"]), ("all", 3, True, False))
        self.assertEqual(bot.parse_homework_options(["past:true", "future:false", "due:3"]), ("all", 3, True, False))

    def test_single_day_ranges(self):
        with patch.object(bot, "datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 1, tzinfo=bot.SCHOOL_TZ)
            days = (date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2))
            items = [{"dueDate": bot.untis.normal_date(day)} for day in days]
            with patch.object(bot, "webuntis_connection", return_value=("school", "endpoint", object(), {})), patch.object(bot.untis, "fetch_plan_markers", return_value=(items, [])) as fetch, patch.object(bot.untis, "load_entity_names", return_value={}):
                for prefix in ("range", "due"):
                    for alias, day, item in zip(("yest", "tdy", "tmrw"), days, items):
                        with self.subTest(prefix=prefix, alias=alias):
                            subject, weeks, past, future = bot.parse_homework_options([f"{prefix}:{alias}"])
                            self.assertEqual((subject, weeks, past, future), ("all", alias, False, True))
                            _, start, end, result, _ = bot.fetch_homework_range(weeks, past, future)
                            self.assertEqual((start, end), (day, day))
                            self.assertEqual(fetch.call_args.args[1:3], (day, day))
                            self.assertEqual(result, [item])

    def test_invalid_options(self):
        for tokens in (["time:0"], ["time:53"], ["time:no"], ["due:0"], ["due:53"], ["due:no"], ["past:no"], ["past:false", "future:false"], ["future:false"], ["class:"], ["time:1", "range:1"], ["time:1", "due:1"], ["range:1", "due:1"], ["due:1", "due:2"], ["unknown:1"]):
            with self.subTest(tokens=tokens), self.assertRaises(ValueError):
                bot.parse_homework_options(tokens)

    def test_date_windows_include_today(self):
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 5, tzinfo=tz)

        items = [{"dueDate": d} for d in ("20261021", "20261022", "20261105", "20261119", "20261120")]
        with patch.object(bot, "datetime", FixedDatetime), patch.object(bot, "webuntis_connection", return_value=("school", "endpoint", object(), {})), patch.object(bot.untis, "fetch_plan_markers", return_value=(items, [])), patch.object(bot.untis, "load_entity_names", return_value={}):
            for past, future, expected in ((True, True, items[1:4]), (False, True, items[2:4]), (True, False, items[1:3])):
                with self.subTest(past=past, future=future):
                    today, start, end, result, _ = bot.fetch_homework_range(2, past, future)
                    self.assertEqual(today, date(2026, 11, 5))
                    self.assertEqual(result, expected)


if __name__ == "__main__":
    unittest.main()

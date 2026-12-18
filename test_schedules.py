import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

import discord_bot as app
from schedules import Scheduler, TZ, default_task, interval, next_slot
from schedule_ui import ScheduleView, Timing


class ScheduleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "schedules.json"
        self.now = datetime(2026, 11, 16, 18, 0, 15, tzinfo=TZ)
        self.channel = Mock(spec=discord.TextChannel)
        self.channel.id = 12
        self.channel.guild = SimpleNamespace(id=1, me=object())
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.channel.send = AsyncMock()
        self.bot = SimpleNamespace(get_channel=Mock(return_value=self.channel), poll_once=AsyncMock(),
                                   last_checked=self.now, snapshot={
                                       "homework": [{"dueDate": "20261117", "text": "chapter 3"}],
                                       "exams": [{"date": "20261117"}], "entity_names": {}})
        self.scheduler = self.load()

    def load(self):
        return Scheduler(self.bot, self.path, 9, {(1, 12), (2, 22)}, app.save_json,
                         {"homework": app.homework_description, "exams": app.exam_description}, app.split_message)

    def interaction(self, user=8, guild=1, manage=True):
        return SimpleNamespace(user=SimpleNamespace(id=user), guild_id=guild, channel_id=12,
                               permissions=SimpleNamespace(manage_guild=manage),
                               response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock())

    async def test_access_rechecked_on_components_and_modal(self):
        view = ScheduleView(self.scheduler, 1, 8, "homework")
        self.assertTrue(await view.interaction_check(self.interaction()))
        for interaction in [self.interaction(user=7), self.interaction(guild=2),
                            self.interaction(manage=False), self.interaction(guild=None)]:
            self.assertFalse(await view.interaction_check(interaction))
        revoked = self.interaction(manage=False)
        await Timing(view).on_submit(revoked)
        revoked.response.edit_message.assert_not_awaited()
        self.assertFalse(await ScheduleView(self.scheduler, 1, 8, "collection").interaction_check(self.interaction()))
        self.assertNotIn("Global", ScheduleView(self.scheduler, 1, 8).build())
        owner = ScheduleView(self.scheduler, None, 9)
        self.assertTrue(await owner.interaction_check(self.interaction(9, None, False)))
        self.assertIn("Global", owner.build())
        self.assertNotIn("Homework", owner.build())
        self.scheduler.pairs.clear()
        self.assertFalse(await view.interaction_check(self.interaction()))

    async def test_check_denied_before_collection(self):
        interaction = self.interaction()
        with patch.object(app, "report_slash_failure", AsyncMock()), patch.object(app.bot, "poll_once") as poll:
            await app.check_command.callback(interaction)
            poll.assert_not_awaited()
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

    async def test_private_preview_then_save(self):
        task = default_task("homework", 12)
        view = ScheduleView(self.scheduler, 1, 8, "homework", task)
        view.build()
        await view.save(self.interaction())
        self.assertFalse(self.path.exists())
        interaction = self.interaction()
        with patch("schedule_ui.datetime") as clock:
            clock.now.return_value = self.now.replace(hour=17)
            await view.preview(interaction)
        preview = interaction.followup.send.await_args.kwargs
        self.assertTrue(preview["ephemeral"])
        self.assertIn("chapter 3", preview["content"])
        self.assertIn("Collected", preview["content"])
        self.channel.send.assert_not_awaited()
        await view.save(self.interaction())
        self.assertEqual(self.load().get(1, "homework"), task)
        self.assertFalse(self.load().get(2, "homework")["enabled"])
        await self.scheduler.tick(self.now)
        self.assertEqual(preview["content"], self.channel.send.await_args.kwargs["content"])
        self.bot.poll_once.assert_not_awaited()

    async def test_isolation_and_send_time_permissions(self):
        task = default_task("homework", 12)
        self.assertIsNone(self.scheduler.destination(2, task))
        self.assertIsNone(self.scheduler.destination(2, dict(task, channel=22)))
        self.scheduler.put(1, "homework", task)
        self.channel.permissions_for.return_value = discord.Permissions.none()
        await self.scheduler.tick(self.now)
        self.channel.send.assert_not_awaited()
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.scheduler.pairs.clear()
        await self.scheduler.tick(self.now)
        self.channel.send.assert_not_awaited()

    async def test_legacy_combined_and_once_across_restart(self):
        await self.scheduler.tick(self.now)
        self.channel.send.assert_not_awaited()
        self.scheduler.bind_legacy(self.channel)
        await self.scheduler.tick(self.now.astimezone(timezone.utc))
        content = self.channel.send.await_args.kwargs["content"]
        self.assertIn("Homework", content)
        self.assertIn("Exams", content)
        restarted = self.load()
        restarted.bind_legacy(self.channel)
        await restarted.tick(self.now)
        self.channel.send.assert_awaited_once()
        self.bot.poll_once.assert_not_awaited()

    async def test_changes_survive_restart_and_pause(self):
        task = default_task("changes", 12)
        self.scheduler.put(1, "changes", task)
        self.scheduler.queue_changes([("Moved", "Room 1")], self.now)
        restarted = self.load()
        await restarted.tick(self.now)
        self.assertIn("Room 1", self.channel.send.await_args.kwargs["content"])
        restarted.put(1, "changes", dict(task, enabled=False))
        restarted.queue_changes([("Removed", "Room 2")], self.now)
        await self.load().tick(self.now)
        self.channel.send.assert_awaited_once()

    async def test_digest_waits_for_selected_weekday_and_time(self):
        task = dict(default_task("changes", 12), days=[1], time="18:00")
        self.scheduler.put(1, "changes", task)
        self.scheduler.queue_changes([("Cancelled", "Math")], self.now.replace(hour=13))
        self.scheduler.queue_changes([("Moved", "Room 1")], self.now.replace(hour=15))
        await self.scheduler.tick(self.now.replace(hour=17))
        self.channel.send.assert_not_awaited()
        await self.scheduler.tick(self.now)
        post = self.channel.send.await_args.kwargs["content"]
        self.assertIn("Math", post)
        self.assertIn("Room 1", post)
        self.scheduler.queue_changes([("Moved", "Room 2")], self.now)
        await self.scheduler.tick(self.now)
        await self.scheduler.tick(self.now.replace(day=17))
        self.channel.send.assert_awaited_once()

    async def test_week_images_and_mentions(self):
        self.bot.snapshot.update(today=self.now.date(), end=self.now.date(), timetable=[])
        task = dict(default_task("week"), channel=12, days=[1], enabled=True, images=["dark", "light"])
        self.scheduler.put(1, "week", task)
        with patch.object(app.untis, "timetable_png", return_value=b"png") as render:
            await self.scheduler.tick(self.now)
        post = self.channel.send.await_args.kwargs
        self.assertEqual(render.call_count, 2)
        self.assertEqual([f.filename for f in post["files"]], ["week-dark.png", "week-light.png"])
        self.assertFalse(post["allowed_mentions"].users)
        for file in post["files"]:
            file.close()

    async def test_paused_collection_persists_until_owner_resumes(self):
        task = dict(default_task("collection"), enabled=False, minutes=45)
        self.scheduler.put(None, "collection", task)
        restarted = self.load()
        self.assertEqual(restarted.get(None, "collection"), task)
        self.bot.scheduler = restarted
        self.bot.wait_until_ready = AsyncMock()
        self.bot.is_closed = Mock(side_effect=[False, False, True])
        async def resume():
            restarted.put(None, "collection", dict(task, enabled=True))
        restarted.wake.wait = resume
        await app.UntisDiscordBot.poll_forever(self.bot)
        self.bot.poll_once.assert_awaited_once()

    def test_calendar_and_auto_interval(self):
        task = dict(default_task("week"), time="02:30")
        spring = datetime(2026, 3, 29, 1, tzinfo=TZ)
        self.assertEqual(next_slot(task, spring).day, 5)
        fall = datetime(2026, 10, 25, 2, 30, tzinfo=TZ, fold=1)
        self.assertEqual(next_slot(task, fall).day, 1)
        self.assertEqual(interval({"minutes": None}, self.now), 900)
        self.assertEqual(interval({"minutes": None}, self.now.replace(hour=8)), 300)
        self.assertEqual(interval({"minutes": 33}, self.now), 1980)

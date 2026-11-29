import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

import discord_bot as bot


class DirectMessageSupportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        logging = patch.object(bot, "log_event", new_callable=AsyncMock)
        logging.start()
        self.addCleanup(logging.stop)

    def test_tree_allows_all_dm_contexts_and_both_install_types(self):
        contexts = bot.bot.tree.allowed_contexts
        self.assertTrue(contexts.guild)
        self.assertTrue(contexts.dm_channel)
        self.assertTrue(contexts.private_channel)
        installs = bot.bot.tree.allowed_installs
        self.assertTrue(installs.guild)
        self.assertTrue(installs.user)

    def test_commands_inherit_dm_context_and_install_types_in_payload(self):
        for command in bot.bot.tree.get_commands():
            with self.subTest(command=command.name):
                payload = command.to_dict(bot.bot.tree)
                self.assertEqual(sorted(payload["contexts"]), [0, 1, 2])  # guild, bot DM, other DMs
                self.assertEqual(sorted(payload["integration_types"]), [0, 1])  # guild and user installs

    async def test_personal_install_only_grants_owner_access_in_dms(self):
        for user_id, context, user_install, guild_install, allowed in (
            (bot.BOT_OWNER_ID, "bot_dm", True, False, True),
            (bot.BOT_OWNER_ID + 1, "bot_dm", True, False, False),
            (bot.BOT_OWNER_ID, "private_dm", True, False, True),
            (bot.BOT_OWNER_ID + 1, "private_dm", True, False, False),
            (bot.BOT_OWNER_ID, "private_dm", False, False, False),
            (bot.BOT_OWNER_ID, "guild", True, False, False),
            (bot.BOT_OWNER_ID + 1, "guild", True, True, True),
        ):
            with self.subTest(user_id=user_id, context=context, user_install=user_install, guild_install=guild_install):
                interaction = SimpleNamespace(
                    is_user_integration=lambda: user_install,
                    is_guild_integration=lambda: guild_install,
                    context=SimpleNamespace(dm_channel=context == "bot_dm", private_channel=context == "private_dm"),
                    user=SimpleNamespace(id=user_id),
                    response=SimpleNamespace(send_message=AsyncMock()),
                )
                self.assertEqual(await bot.bot.tree.interaction_check(interaction), allowed)
                self.assertEqual(interaction.response.send_message.await_count, int(not allowed))

    async def test_snapshot_deferral_is_private_in_other_dms(self):
        interaction = SimpleNamespace(
            guild=None, channel=None, context=SimpleNamespace(private_channel=True),
            response=SimpleNamespace(defer=AsyncMock()),
        )
        snapshot = {}
        with patch.object(bot.bot, "snapshot", None), \
                patch.object(bot.bot, "poll_once", AsyncMock(return_value={"snapshot": snapshot})):
            self.assertIs(await bot.get_snapshot(interaction), snapshot)
        interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)

    async def test_timetable_is_shared_in_other_dms_with_or_without_a_cached_snapshot(self):
        snapshot = {
            "today": date(2026, 11, 29), "end": date(2026, 12, 31),
            "timetable": [], "entity_names": {}, "homework": [], "exams": [],
        }
        for cached in (True, False):
            with self.subTest(cached=cached):
                interaction = SimpleNamespace(
                    guild=None, channel=None, context=SimpleNamespace(private_channel=True),
                    response=SimpleNamespace(
                        is_done=Mock(return_value=not cached), defer=AsyncMock(), send_message=AsyncMock(),
                    ),
                    followup=SimpleNamespace(send=AsyncMock()),
                )
                with patch.object(bot.bot, "snapshot", snapshot if cached else None), \
                        patch.object(bot.bot, "poll_once", AsyncMock(return_value={"snapshot": snapshot})), \
                        patch.object(bot.untis, "timetable_png", return_value=b"test timetable"):
                    await bot.timetable_command.callback(interaction)
                if cached:
                    interaction.response.defer.assert_not_awaited()
                    sender = interaction.response.send_message
                else:
                    interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
                    sender = interaction.followup.send
                sender.assert_awaited_once()
                self.assertFalse(sender.await_args.kwargs.get("ephemeral", False))
                sender.await_args.kwargs["file"].close()

    async def test_deferred_public_timetable_error_does_not_share_error_details(self):
        interaction = SimpleNamespace(
            command=bot.timetable_command, context=SimpleNamespace(private_channel=True),
            response=SimpleNamespace(is_done=Mock(return_value=True)),
            followup=SimpleNamespace(send=AsyncMock()),
            edit_original_response=AsyncMock(),
        )
        with patch.object(bot, "log_slash_command", new_callable=AsyncMock):
            await bot.command_error(interaction, RuntimeError("WebUntis account details"))
        interaction.edit_original_response.assert_awaited_once_with(content="Couldn't show the timetable.")
        interaction.followup.send.assert_not_awaited()

    def test_intents_include_dm_messages(self):
        self.assertTrue(bot.bot.intents.dm_messages)
        self.assertTrue(bot.bot.intents.message_content)

    async def test_owner_hw_message_in_dm_is_handled(self):
        message = SimpleNamespace(author=SimpleNamespace(bot=False, id=bot.BOT_OWNER_ID), guild=None, content=".hw",
                                  channel=SimpleNamespace(send=AsyncMock()))
        with patch.object(bot.bot, "_send_homework_response", AsyncMock(return_value=None)) as send, \
                patch.object(bot, "log_homework_command", AsyncMock()):
            await bot.bot.on_message(message)
        send.assert_awaited_once_with(message, [])

    async def test_non_owner_hw_message_in_dm_is_denied(self):
        message = SimpleNamespace(author=SimpleNamespace(bot=False, id=bot.BOT_OWNER_ID + 1), guild=None, content=".hw",
                                  channel=SimpleNamespace(send=AsyncMock()))
        with patch.object(bot.bot, "_send_homework_response", new_callable=AsyncMock) as send:
            await bot.bot.on_message(message)

        send.assert_not_awaited()
        message.channel.send.assert_awaited_once()
        self.assertIn("Only the configured bot owner", message.channel.send.await_args.args[0])

    async def test_remember_alert_channel_ignores_dm(self):
        interaction = SimpleNamespace(guild=None, channel=Mock(spec=discord.DMChannel))
        with patch.object(bot.bot, "alert_channel_id", 123), patch.object(bot, "save_json") as save:
            bot.bot.remember_alert_channel(interaction)
            self.assertEqual(bot.bot.alert_channel_id, 123)
        save.assert_not_called()
        interaction.channel.permissions_for.assert_not_called()

    async def test_check_message_from_dm_mentions_server_alert_channel(self):
        interaction = SimpleNamespace(
            guild=None, channel=None, user=None, command=None,
            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        poll = AsyncMock(return_value={"initial": False, "changes": 2})
        with patch.object(bot.bot, "remember_alert_channel"), patch.object(bot.bot, "poll_once", poll):
            await bot.check_command.callback(interaction)
        self.assertIn("server alert channel", interaction.followup.send.await_args.kwargs["embed"].description)


if __name__ == "__main__":
    unittest.main()

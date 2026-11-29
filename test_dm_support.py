import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

import discord_bot as bot


class DirectMessageSupportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        logging = patch.object(bot, "log_event", new_callable=AsyncMock)
        logging.start()
        self.addCleanup(logging.stop)

    def test_tree_allows_dm_context_and_guild_install_only(self):
        contexts = bot.bot.tree.allowed_contexts
        self.assertTrue(contexts.guild)
        self.assertTrue(contexts.dm_channel)
        self.assertFalse(contexts.private_channel)
        installs = bot.bot.tree.allowed_installs
        self.assertTrue(installs.guild)
        self.assertFalse(installs.user)

    def test_commands_inherit_dm_context_and_guild_install_in_payload(self):
        for command in bot.bot.tree.get_commands():
            with self.subTest(command=command.name):
                payload = command.to_dict(bot.bot.tree)
                self.assertEqual(sorted(payload["contexts"]), [0, 1])  # guild, bot DM
                self.assertEqual(payload["integration_types"], [0])  # guild install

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

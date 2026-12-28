import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord_bot as app


class AnnouncementLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_keeps_checking_every_five_minutes(self):
        bot = SimpleNamespace(wait_until_ready=AsyncMock(), post_announcements=AsyncMock(),
                              is_closed=Mock(side_effect=[False, False, True]))
        with patch.object(app.untis, "load_config", return_value={app.ANNOUNCEMENT_CHANNEL_SETTING: "1"}), \
             patch.object(app.asyncio, "sleep", AsyncMock()) as sleep:
            await app.UntisDiscordBot.announcements_forever(bot)
        self.assertEqual(bot.post_announcements.await_count, 2)
        sleep.assert_awaited_with(300)


if __name__ == "__main__":
    unittest.main()

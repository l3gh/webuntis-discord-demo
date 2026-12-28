# WebUntis Discord bot

A Python bot that brings your WebUntis timetable into Discord. If a lesson gets cancelled or changes rooms, it posts the change in your server. You can also pull up your timetable, homework and exams without opening WebUntis.

`/timetable` sends the week's timetable as an image. `/homework` shows what's due, and `/exams` lists upcoming exams. By default, at 18:00 in the saved alert channel, the bot posts homework and exams due tomorrow and pings the owner if there's anything to report.

It runs on your own computer or server and uses one WebUntis account. Everyone in the channel sees that account's school data, so use a private server or a channel you're happy to share it with. Members who share a server with the bot can also use slash commands in DMs under the same access rules. Only the configured bot owner can use `.hw` in DMs. Separate accounts for individual Discord members are not supported.

## Try it without an account

With Python 3 installed, run this from the project directory:

```sh
python3 legacy_bot.py --demo
```

This prints an added lesson and a room change using made-up data. It runs in your terminal without a login or network connection. To get messages in Discord, follow the setup below.

## Run your own Discord bot

You'll need a WebUntis account with a supported username/password login, a Discord bot token, and a computer or server that stays running to check for changes.

### 1. Connect WebUntis

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python legacy_bot.py --setup
```

On Windows, activate the environment with `.venv\Scripts\activate` instead.

Setup asks for your WebUntis subdomain, school name, username and password, plus an optional Discord webhook. Skip the webhook if you're using the Discord bot. Setup saves your credentials in `.env`. Keep that file private.

### 2. Connect Discord

1. Create a bot in the [Discord Developer Portal](https://discord.com/developers/applications) and add its token to `.env`:

   ```dotenv
   DISCORD_BOT_TOKEN="your-bot-token"
   ```

2. Enable Message Content Intent in the bot's developer settings. The `.hw` message command needs it, including in DMs.
3. Invite the bot to your server with the `bot` and `applications.commands` scopes. Give it permission to view the intended channel, send messages, embed links and attach files.
4. Set `BOT_OWNER_ID` in [discord_bot.py](discord_bot.py) to your own Discord user ID. This controls who can use `/restart` and who gets pinged by evening reminders.

### 3. Start it

```sh
python discord_bot.py
```

The first successful collection saves a baseline. If there is no saved alert channel, the bot owner can initialize the original alerts and reminders by running `/check` in the intended private text channel. Existing destinations stay pinned. Commands in other channels or DMs cannot move them. The bot never chooses another writable channel automatically.

To use slash commands in DMs with other people or in group DMs, enable User Install with the `applications.commands` scope in the Developer Portal. The configured owner can then choose **Add to My Apps** from the app's install link. A personal install grants the owner access in the bot's DM, other DMs, and group DMs. In chats with other people, `/status`, `/check`, and `/restart` reply only to the owner. The other slash commands share their results with everyone in the chat, including absence records and timetable lookups.

Leave the process running for automatic checks and reminders. Choose either the Discord bot or the standalone webhook watcher. They share the same saved timetable.

Timetable alerts name the change, such as a cancellation, teacher substitution, room change or moved lesson. Each alert shows the previous and new values for every changed field. If several things change in one lesson, all labels appear together above its details. A lesson disappearing from the timetable is labelled "Removed from timetable"; cancellations require an explicit WebUntis cancellation status. When WebUntis supplies a unique lesson ID, moving the lesson produces one alert instead of a removal and addition.

## Configure schedules

Run one bot process per private installation directory. Each installation uses one WebUntis account. Confirm that `BOT_OWNER_ID` in the Discord bot matches its owner. Keep the saved state with that account. The bot stores settings, queued changes and delivery progress in `schedules.json` and the last successful collection in `plan_state.json`. Protect both files like the credentials.

1. Approve only text channels whose entire audience may see this account's data. In the process environment or private `.env`, set `WEBUNTIS_SCHEDULE_CHANNELS=111:222,111:333,444:555` using real `guild_id:channel_id` pairs. Restart the bot to reload approvals and sync commands. Adding a pair alone schedules no posts. Give the bot View Channel and Send Messages, plus Attach Files for images.
2. Run `/schedules` in an approved channel with **Manage Server** or as the bot owner. Each server manages its own tasks. The owner can also manage an existing legacy destination. The channel picker may show other channels, but the bot checks approval, guild and permissions before accepting a destination and again before posting. The approval list covers scheduling only. Keep the bot in trusted servers because existing interactive school commands still share account data.
3. Choose homework or exams due tomorrow, timetable changes, or a weekly image of the following Monday's week. Set **Timing** in Vienna time using comma-separated weekdays (Monday 1 through Sunday 7). Changes can post on detection (`instant`) or accumulate for a scheduled digest. Choose light and/or dark timetable images and optionally ping the bot owner. Reminder images cover the week containing tomorrow. Empty reminders are skipped.
4. Choose **Resume**, then **Preview** and **Save**. The private preview uses the next scheduled date or queued changes (falling back to the last detected change). It suppresses pings and shows the collection timestamp when there is content. Edits require a fresh preview before enabling. **Pause** takes effect on Save and discards queued changes for that task. **Back** discards edits.

Existing reminders stay combined at 18:00 daily until customized. Legacy homework and exam change alerts continue in the original destination. Customizing timetable changes replaces that server's legacy timetable alerts. New tasks start paused. To revoke access, pause the task and remove its approval. The original saved channel remains trusted independently, so retire it separately when changing accounts or audiences.

Only the owner sees **Global collection**, including in DMs. Auto checks every five minutes on weekdays from 06:00 to 15:00 Vienna time and every 15 minutes otherwise. Set a fixed 5–1440 minute interval or use `auto`. **Run now** and `/check` can collect even while automatic polling is paused. Scheduled posts continue using the last saved data during a pause or outage. No preview, server setting or reminder starts collection.

Timed posts run during the selected local minute, once per task per date. Missed minutes and nonexistent spring clock times are skipped. The repeated autumn hour uses its first occurrence. Queued changes survive restarts. A crash between Discord accepting a message and the local delivery record being saved can still repeat it.

## Commands

| Command | What you get |
| --- | --- |
| `/timetable` | This week's timetable image; choose a later week or a light/dark theme. |
| `/homework` | A homework overview image, with a light/dark theme option. |
| `/exams` | Upcoming exams from the linked account. |
| `/announcements` | Today's public school announcements, visible only to you. |
| `/absences` | The linked student's absences. Owner-only and private. Defaults to the last 30 days. |
| `/timetable-lookup` | Look up a student by full name or a class by its WebUntis name. Owner-only and private. |
| `.hw` | Homework due from today through the next four weeks. |
| `.hw help` | Options for subject and date filters. |
| `/status` | Last successful check and latest error, visible only to you. |
| `/schedules` | Private server settings for authorized managers and the owner. |
| `/check` | Owner only. Collect now and route changes to configured destinations. |
| `/restart` | Restart the bot; restricted to the configured owner. |

For `/timetable-lookup`, supply `class_name` to look up a class directly or alongside `student` as a fallback. Individual student lookup requires the linked account to have permission to list students and view their timetables. Other Discord users do not need to provide a WebUntis login.

### Filter homework

```text
.hw class:maths time:2
```

Shows maths homework due from today through the next two weeks. `class:` filters by subject; `time:` sets the window to between 1 and 52 weeks.

```text
.hw class:maths time:2 past:true future:false
```

Shows maths homework with due dates in the past two weeks through today. `past:true` includes past dates; `future:false` excludes future dates. At least one direction must be enabled. `range:` and `due:` are also accepted as aliases for weeks.

Use `.hw due:yest`, `.hw due:tdy`, or `.hw due:tmrw` (or `range:` instead of `due:`) for homework due on a single day in the school timezone. Subject filters still apply. These ranges override the date direction flags, though at least one flag must remain true.

## Webhook watcher

You can run `legacy_bot.py` on its own and send changes through a Discord webhook. It uses WebUntis's legacy JSON-RPC API and doesn't need a Discord bot token.

```sh
python legacy_bot.py --once   # Check once
python legacy_bot.py          # Keep checking
```

Set a Discord webhook during setup to deliver its alerts to a channel. Use `--help` for options including `--interval`, `--days`, `--status`, `--send-timetable` and `--send-homework`.

To try the iCal watcher's simulated data, run `python3 bot.py --demo`. For a real feed, set `WEBUNTIS_ICAL_URL` in the process environment to your private iCal subscription URL; optionally set `DISCORD_WEBHOOK_URL` for delivery, then run `python3 bot.py`.

## Optional configuration

Copy [display_names.example.json](display_names.example.json) to `display_names.json` to customize subject, teacher and room labels. Keep mappings private if they identify people.

Set `WEBUNTIS_LOG_WEBHOOK_URL` in `.env` to send summaries to a separate Discord webhook. Logs record startup, detected changes, reminders and command outcomes. Each command entry includes the caller's display name, username, and ID, plus the server and channel when available. Command choices appear directly, and typed options, including student names and `.hw` arguments, appear behind Discord spoilers. Anyone who can read the log can reveal those values. The process environment variable takes precedence over `.env`. The bot keeps one WebUntis login open with a small request every two minutes, and signs in again when WebUntis ends it or it can't be checked. A scheduled check that fails while fetching from WebUntis is retried once after 30 seconds, unless WebUntis rejected the login. The log channel hears about failures from the third failed check in a row; every failure is printed locally with its error code and request. A failed log delivery is printed locally and does not stop the bot.

Set `WEBUNTIS_ANNOUNCEMENT_CHANNEL_ID` in `.env` or the process environment to post new public school announcements in that Discord channel. The bot checks every five minutes and remembers which announcements it has posted across restarts. `/announcements` reads the same feed without posting to the channel.

## Limitations and privacy

This is a proof of concept, not an official WebUntis integration. Login and API behavior vary by school; SSO and other authentication methods may not work. Ask your school administrator whether API use is permitted.

The bot uses the `Europe/Vienna` timezone. It checks for changes periodically, so alerts are not instant. It only catches changes within the date range it checks.

Your `.env` contains credentials. Local state files can contain timetable, homework and Discord information. These files and personal display-name mappings are excluded by `.gitignore`; review files before committing or sharing them, especially if you change the ignore rules.

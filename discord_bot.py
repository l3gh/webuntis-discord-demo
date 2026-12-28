#!/usr/bin/env python3
"""Private Discord bot for a personal WebUntis timetable."""
import asyncio
import calendar
import hashlib
import http.client
import http.cookiejar
import json
import os
import re
import shlex
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands

import legacy_bot as untis
import school_info
import schedules
from schedule_ui import ScheduleView

ROOT = Path(__file__).resolve().parent
PLAN_STATE = ROOT / "plan_state.json"
CHANNEL_STATE = ROOT / "discord_channel.json"
REMINDER_STATE = ROOT / "reminder_state.json"
ANNOUNCEMENT_STATE = ROOT / "announcement_state.json"
ANNOUNCEMENT_CHANNEL_SETTING = "WEBUNTIS_ANNOUNCEMENT_CHANNEL_ID"
ANNOUNCEMENT_POLL_SECONDS = 300
LOOKAHEAD_DAYS = 21
TIMETABLE_LOOKAHEAD_DAYS = 35
NORMAL_CHECK_DAYS = 21
POLL_RETRY_SECONDS = 30
POLL_FAILURES_BEFORE_ALERT = 3
# WebUntis ends a session after about five idle minutes. This allows one missed ping.
SESSION_KEEPALIVE_SECONDS = 120
# Missing or bad credentials, and a blocked user. Retrying could lock the account.
LOGIN_REJECTED_CODES = {"-8502", "-8504", "-8998"}
HW_COMMAND_DEFAULT_WEEKS = 4
HW_COMMAND_MAX_WEEKS = 52
HW_DAY_OFFSETS = {"yest": -1, "tdy": 0, "tmrw": 1}
BOT_OWNER_ID = 976444034266583041
SCHOOL_TZ = ZoneInfo("Europe/Vienna")
FAVICON_COLOR = 0xFF6033
_session = None
_session_lock = threading.Lock()


async def log_event(title, description, *, error=False):
    """Send a best-effort event summary without interrupting the bot."""
    try:
        config = untis.load_config() or {}
        url = os.environ.get("WEBUNTIS_LOG_WEBHOOK_URL") or config.get("WEBUNTIS_LOG_WEBHOOK_URL", "")
        if not url:
            return
        embed = discord.Embed(title=title[:256], description=description[:4096],
                              color=discord.Color.red() if error else FAVICON_COLOR,
                              timestamp=datetime.now(timezone.utc))
        webhook = discord.Webhook.from_url(url, client=bot)
        await asyncio.wait_for(webhook.send(
            embed=embed, username="WebUntis Logs",
            allowed_mentions=discord.AllowedMentions.none(),
        ), timeout=10)
    except Exception as exc:
        print(f"Webhook logging failed: {type(exc).__name__}", file=sys.stderr)


def log_text(value, limit=100):
    value = str(value)
    if len(value) > limit:
        value = value[:limit] + "…"
    value = value.replace("\r", "\\r").replace("\n", "\\n")
    return discord.utils.escape_markdown(discord.utils.escape_mentions(value), ignore_links=False)


def log_location(guild, channel, user):
    def place(obj, fallback):
        name = log_text(getattr(obj, "name", None) or fallback)
        snowflake = getattr(obj, "id", None)
        return f"**{name}** (`{snowflake}`)" if snowflake is not None else f"**{name}**"

    username = getattr(user, "name", None)
    display_name = getattr(user, "display_name", None) or username or "Unknown"
    account = f"@{log_text(username)}, " if username else ""
    return (f"Server: {place(guild, 'Direct message')}\n"
            f"Channel: {place(channel, 'Unknown')}\n"
            f"User: **{log_text(display_name)}** ({account}`{getattr(user, 'id', 'unknown')}`)")


async def log_command(command, guild, channel, user, *, options=(), error=None):
    status = "✅" if error is None else f"❌ {log_text(error, limit=300)}"
    description = "\n".join([f"`{command}`", log_location(guild, channel, user), *options, status])
    await log_event("Command used", description, error=error is not None)


async def log_slash_command(interaction, *, error=None):
    data = interaction.data or {}
    command = interaction.command
    parameters = {p.display_name: p for p in command.parameters} if isinstance(command, app_commands.Command) else {}
    submitted = data.get("options", [])
    while submitted and submitted[0]["type"] in (1, 2):  # Subcommand or subcommand group.
        submitted = submitted[0].get("options", [])
    options = []
    for option in submitted:
        name = option["name"]
        value = option["value"]
        parameter = parameters.get(name)
        choices = {choice.value: choice.name for choice in parameter.choices} if parameter else {}
        if value in choices:
            shown = log_text(choices[value])
        elif isinstance(value, bool):
            shown = str(value).lower()
        else:
            shown = f"||{log_text(value, limit=350)}||" if value != "" else "||[empty]||"
        options.append(f"{log_text(name)}: {shown}")
    name = log_text(command.qualified_name if command else data.get("name", "unknown"))
    await log_command(f"/{name}", interaction.guild, interaction.channel, interaction.user, options=options, error=error)


async def log_homework_command(message, *, error=None):
    parts = message.content.split(maxsplit=1)
    options = [f"Options: ||{log_text(parts[1], limit=1000)}||"] if len(parts) == 2 else []
    await log_command(".hw", message.guild, message.channel, message.author, options=options, error=error)


def command_error_detail(error):
    error = getattr(error, "original", error)
    if isinstance(error, school_info.SchoolInfoUnavailable):
        return str(error)
    if isinstance(error, untis.WebUntisApiError) and re.fullmatch(r"-?\d+", error.code):
        source = f" from {error.method}" if error.method else ""
        return f"WebUntis API error {error.code}{source}"
    if isinstance(error, (discord.HTTPException, urllib.error.HTTPError)):
        return f"{type(error).__name__} (HTTP {error.status})"
    return type(error).__name__


async def report_slash_failure(interaction, error):
    interaction.command_failed = True
    await log_slash_command(interaction, error=error)


def add_months(day, months):
    month_index = day.month - 1 + months
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    return day.replace(year=year, month=month, day=min(day.day, calendar.monthrange(year, month)[1]))


def save_json(path, value):
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(path)


def _is_transient_network_error(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, (ConnectionResetError, http.client.RemoteDisconnected, TimeoutError)):
        return True
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, (ConnectionResetError, TimeoutError, OSError))
    return False


def _with_retries(opener, attempts=8, delay=0.15):
    raw_open = opener.open

    def open_with_retry(*args, **kwargs):
        for attempt in range(attempts):
            try:
                return raw_open(*args, **kwargs)
            except Exception as exc:
                # Timeouts already took up to 25 seconds, so retry those only once.
                timed_out = isinstance(getattr(exc, "reason", exc), TimeoutError)
                if attempt + 1 >= (2 if timed_out else attempts) or not _is_transient_network_error(exc):
                    raise
                time.sleep(delay * (attempt + 1))

    opener.open = open_with_retry
    return opener


def webuntis_opener(config):
    prefix = config.get("WEBUNTIS_SUBDOMAIN", "").strip()
    school = config.get("WEBUNTIS_SCHOOL", "").strip()
    if not (prefix and school):
        raise RuntimeError("WebUntis settings are missing from .env. Run legacy_bot.py --setup first.")

    base_url = f"https://{prefix}.webuntis.com/WebUntis/"
    query = urllib.parse.urlencode({"school": school})
    opener = _with_retries(
        urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    )
    with opener.open(f"{base_url}?{query}", timeout=25):
        pass
    return prefix, base_url, query, opener


def webuntis_login():
    config = untis.load_config() or {}
    username = config.get("WEBUNTIS_USERNAME", "").strip()
    password = config.get("WEBUNTIS_PASSWORD", "")
    if not (username and password):
        raise RuntimeError("WebUntis settings are missing from .env. Run legacy_bot.py --setup first.")
    prefix, base_url, query, opener = webuntis_opener(config)
    endpoint = f"{base_url}jsonrpc.do?{query}"
    auth = untis.rpc(opener, endpoint, "authenticate", {
        "user": username, "password": password, "client": "PersonalTimetableDiscordBot"
    })
    if not isinstance(auth, dict) or not auth.get("personId"):
        raise RuntimeError("WebUntis login did not return a person ID.")
    return prefix, endpoint, opener, auth


def webuntis_connection():
    """Return the shared login, signing in only when WebUntis no longer accepts it."""
    global _session
    with _session_lock:
        session, _session = _session, None
        if session:
            try:
                # The homework, exam and absence pages answer HTTP 200 after a
                # session ends, so ask the API before using it. Any failure drops
                # the session, so a broken one can't fail every later check.
                untis.rpc(session[2], session[1], "getLatestImportTime", {})
            except untis.WebUntisApiError:
                session = None
        _session = session or webuntis_login()
        return _session


def keep_session_alive():
    session = _session
    if session:
        try:
            untis.rpc(session[2], session[1], "getLatestImportTime", {})
        except Exception:
            pass  # webuntis_connection checks the session again before using it.


def webuntis_logout():
    global _session
    with _session_lock:
        session, _session = _session, None
    if session:
        try:
            untis.rpc(session[2], session[1], "logout", {})
        except Exception as error:
            print_check_error("WebUntis logout failed", error)


def fetch_snapshot(full=False):
    prefix, endpoint, opener, auth = webuntis_connection()
    today = datetime.now(SCHOOL_TZ).date()
    exam_end = add_months(today, 5)
    end = exam_end if full else today + timedelta(days=TIMETABLE_LOOKAHEAD_DAYS)
    plan_end = exam_end if full else today + timedelta(days=LOOKAHEAD_DAYS)
    week_start = today - timedelta(days=today.weekday())
    query_start = add_months(today, -1) if full else week_start
    timetable = school_info.fetch_timetable(
        opener, endpoint, auth["personId"], auth.get("personType", 5), query_start, end,
    )
    homework, exams = untis.fetch_plan_markers(prefix, query_start, exam_end, opener)
    if homework is not None:
        homework = [item for item in homework
                    if str(item.get("dueDate", "")) <= untis.normal_date(plan_end)]
    return {
        "today": today,
        "end": end,
        "plan_end": plan_end,
        "exam_end": exam_end,
        "timetable": sorted(timetable, key=untis.schedule_sort_key),
        "homework": homework,
        "exams": exams,
        "entity_names": untis.load_entity_names(opener, endpoint),
    }


def print_check_error(prefix, error):
    """Write the full error to the local journal on one line."""
    message = " ".join(str(error).split())[:500]
    print(f"{prefix}: {command_error_detail(error)} ({message})", file=sys.stderr)


async def fetch_snapshot_with_retry(full, *, retry):
    try:
        return await asyncio.to_thread(fetch_snapshot, full)
    except Exception as error:
        if not retry or getattr(error, "code", None) in LOGIN_REJECTED_CODES:
            raise
        print_check_error(f"WebUntis fetch failed, retrying in {POLL_RETRY_SECONDS}s", error)
    await asyncio.sleep(POLL_RETRY_SECONDS)
    return await asyncio.to_thread(fetch_snapshot, full)


def fetch_homework_range(weeks, past=True, future=True):
    prefix, endpoint, opener, _auth = webuntis_connection()
    today = datetime.now(SCHOOL_TZ).date()
    if weeks in HW_DAY_OFFSETS:
        start = end = today + timedelta(days=HW_DAY_OFFSETS[weeks])
    else:
        start = today - timedelta(weeks=weeks) if past else today
        end = today + timedelta(weeks=weeks) if future else today
    homework, _ = untis.fetch_plan_markers(prefix, start, end, opener)
    if homework is None:
        raise RuntimeError("WebUntis did not return homework. Try again later.")
    names = untis.load_entity_names(opener, endpoint)
    homework = [item for item in homework if item_in_window(item, "dueDate", start, end)]
    return today, start, end, homework, names


def parse_homework_options(tokens):
    options = {}
    for token in tokens:
        key, separator, value = token.partition(":")
        key = key.casefold()
        if not separator or key not in ("class", "time", "range", "due", "past", "future") or not value or key in options:
            raise ValueError("Invalid option.")
        options[key] = value
    if sum(key in options for key in ("time", "range", "due")) > 1:
        raise ValueError("Use time only once.")
    range_value = options.get("due", options.get("range", ""))
    weeks = range_value.casefold()
    if weeks not in HW_DAY_OFFSETS:
        try:
            weeks = int(options.get("time", range_value or str(HW_COMMAND_DEFAULT_WEEKS)))
        except ValueError:
            raise ValueError("Time must be a whole number of weeks.") from None
        if not 1 <= weeks <= HW_COMMAND_MAX_WEEKS:
            raise ValueError(f"Time must be 1–{HW_COMMAND_MAX_WEEKS} weeks.")
    flags = {}
    for key in ("past", "future"):
        value = options.get(key, "false" if key == "past" else "true").casefold()
        if value not in ("true", "false"):
            raise ValueError(f"{key} must be true or false.")
        flags[key] = value == "true"
    if not any(flags.values()):
        raise ValueError("Past and future cannot both be false.")
    return options.get("class", "all"), weeks, flags["past"], flags["future"]

def stable_items(items):
    result = {}
    for index, item in enumerate(items):
        ident = item.get("id")
        # WebUntis returns exam records with id=0, which is a placeholder
        # shared by every exam. Treat missing/zero IDs as non-identifiers so
        # separate records cannot overwrite each other during comparisons.
        if ident in (None, 0, "", "0"):
            raw = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
            ident = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
        result[str(ident)] = item
    return result


def item_in_window(item, field, start, end):
    value = str(item.get(field) or "")
    return untis.normal_date(start) <= value <= untis.normal_date(end)


def merge_window(old_items, fresh_items, field, start, end):
    """Replace records in the checked window while retaining the rest of baseline."""
    outside = [item for item in old_items if not item_in_window(item, field, start, end)]
    inside = [item for item in fresh_items if item_in_window(item, field, start, end)]
    return outside + inside


def homework_subject(item, names):
    code = str(item.get("_lesson_subject") or item.get("subject") or "")
    subject_id = names.get("_subject_label_ids", {}).get(code.strip().casefold())
    return names.get("su", {}).get(str(subject_id), code or "Homework")


def homework_matches_class(item, requested, names):
    target = re.sub(r"[^a-z0-9]+", "", requested.casefold())
    if target == "all":
        return True
    aliases = [homework_subject(item, names), item.get("_lesson_subject"), item.get("subject")]
    for alias in aliases:
        normalized = re.sub(r"[^a-z0-9]+", "", str(alias or "").casefold())
        if normalized and target == normalized:
            return True
    return False


def homework_description(item, names):
    due = untis.date_label(item.get("dueDate")) or "date unknown"
    assigned = untis.date_label(item.get("date"))
    subject = homework_subject(item, names)
    teacher_id = item.get("_teacher_id")
    teacher = names.get("te", {}).get(str(teacher_id), "") if teacher_id is not None else ""
    status = "completed" if item.get("completed") else "not completed"
    detail = str(item.get("text") or "No assignment text provided.").strip()
    return f"Homework · {subject} · due {due} ({status})\nAssigned {assigned}" + (f" · {teacher}" if teacher else "") + f"\n{detail}"


def homework_embeds(items, names, label, start, end):
    """Build mobile-friendly pages without dropping long assignments."""
    sections = []
    for item in items:
        subject = discord.utils.escape_markdown(str(homework_subject(item, names)))
        due = untis.date_label(item.get("dueDate")) or "date unknown"
        assigned = untis.date_label(item.get("date"))
        teacher_id = item.get("_teacher_id")
        teacher = names.get("te", {}).get(str(teacher_id), "") if teacher_id is not None else ""
        metadata = " · ".join(part for part in (
            f"Assigned {assigned}" if assigned else "",
            discord.utils.escape_markdown(str(teacher)) if teacher else "",
            "Completed" if item.get("completed") else "Not completed",
        ) if part)
        detail = str(item.get("text") or "No assignment text provided.").strip()
        section = f"**{subject}** · due **{due}**\n"
        if metadata:
            section += f"-# {metadata}\n"
        sections.extend(split_message(section + detail, limit=3500))

    pages, current = [], ""
    for section in sections:
        if current and len(current) + len(section) + 2 > 3500:
            pages.append(current)
            current = ""
        current = f"{current}\n\n{section}" if current else section
    if current:
        pages.append(current)
    if not pages:
        pages = ["No matching homework in this range."]

    date_range = f"{untis.date_label(untis.normal_date(start))} – {untis.date_label(untis.normal_date(end))}"
    count = f"{len(items)} assignment{'s' if len(items) != 1 else ''}"
    embeds = []
    for index, page in enumerate(pages):
        embed = discord.Embed(title=f"{label[:230]} homework", description=page, color=FAVICON_COLOR)
        footer = f"{date_range} · {count}"
        if len(pages) > 1:
            footer += f" · {index + 1}/{len(pages)}"
        embed.set_footer(text=footer)
        embeds.append(embed)
    return embeds


def exam_title(item, names=None):
    title = item.get("name") or item.get("title") or item.get("text") or item.get("subject") or "Exam"
    if isinstance(title, dict):
        title = title.get("name") or title.get("shortName") or "Exam"
    title = str(title)
    names = names or {}
    for code, subject_id in names.get("_subject_label_ids", {}).items():
        label = names.get("su", {}).get(str(subject_id))
        if label and code and label.casefold() != code.casefold():
            title = re.sub(r"(?<!\w)" + re.escape(code) + r"(?!\w)", label, title, flags=re.IGNORECASE)
    subject = item.get("subject")
    if subject:
        subject_id = names.get("_subject_label_ids", {}).get(str(subject).strip().casefold())
        subject = names.get("su", {}).get(str(subject_id), subject) if subject_id is not None else subject
        if str(subject).casefold() not in title.casefold():
            title = f"{subject} · {title}"
    return title


def exam_description(item, names=None):
    exam_day = untis.date_label(item.get("examDate") or item.get("date")) or "date unknown"
    start = untis.time_label(item.get("startTime"))
    end = untis.time_label(item.get("endTime"))
    time_text = f" · {start}–{end}" if start and end else ""
    return f"Exam · {exam_day}{time_text} · {exam_title(item, names)}"


def exam_display_title(item, names):
    """Prefer the WebUntis subject; use the exam name when it is unavailable."""
    subject = item.get("subject")
    if isinstance(subject, dict):
        subject = subject.get("name") or subject.get("shortName")
    if subject and str(subject).strip():
        subject = str(subject).strip()
        subject_id = names.get("_subject_label_ids", {}).get(subject.casefold())
        return str(names.get("su", {}).get(str(subject_id)) or subject)
    return exam_title(item, names)


def exam_embeds(items, names, start, end):
    """Build mobile-friendly exam pages in the same style as homework."""
    sections = []
    for item in items:
        title = discord.utils.escape_markdown(exam_display_title(item, names))
        day = untis.date_label(item.get("examDate") or item.get("date")) or "date unknown"
        start_time = untis.time_label(item.get("startTime"))
        end_time = untis.time_label(item.get("endTime"))
        time = f"{start_time}–{end_time}" if start_time and end_time else start_time or end_time
        metadata = f"-# {discord.utils.escape_markdown(time)}" if time else ""
        section = f"**{title}** · **{day}**" + (f"\n{metadata}" if metadata else "")
        sections.extend(split_message(section, limit=3500))

    pages, current = [], ""
    for section in sections:
        if current and len(current) + len(section) + 2 > 3500:
            pages.append(current)
            current = ""
        current = f"{current}\n\n{section}" if current else section
    if current:
        pages.append(current)
    if not pages:
        pages = ["No exams are listed from this week through the next five months."]

    date_range = f"{untis.date_label(untis.normal_date(start))} – {untis.date_label(untis.normal_date(end))}"
    count = f"{len(items)} exam{'s' if len(items) != 1 else ''}"
    embeds = []
    for index, page in enumerate(pages):
        embed = discord.Embed(title="Upcoming exams", description=page, color=FAVICON_COLOR)
        footer = f"{date_range} · {count}"
        if len(pages) > 1:
            footer += f" · {index + 1}/{len(pages)}"
        embed.set_footer(text=footer)
        embeds.append(embed)
    return embeds


def change_lines(old, fresh, label, formatter):
    before, after = stable_items(old), stable_items(fresh)
    lines = []
    for key in after.keys() - before.keys():
        lines.append((f"{label} added", formatter(after[key])))
    for key in before.keys() - after.keys():
        lines.append((f"{label} removed", formatter(before[key])))
    for key in before.keys() & after.keys():
        if before[key] != after[key]:
            previous, current = before[key], after[key]
            if label == "Homework" and previous.get("completed") != current.get("completed"):
                kind = "Homework completed" if current.get("completed") else "Homework reopened"
            else:
                kind = f"{label} changed"
            lines.append((kind, formatter(current)))
    return lines


def split_message(text, limit=1850):
    chunks, current = [], ""
    for line in text.splitlines() or [""]:
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if current and len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


def fetch_announcements():
    _prefix, base_url, _query, opener = webuntis_opener(untis.load_config() or {})
    return school_info.web_records(opener, base_url, "public/news/newsWidgetData", {
        "date": untis.normal_date(untis.school_today()),
    }, "messagesOfDay")


def announcement_embeds(announcement):
    subject = school_info.announcement_text(announcement.get("subject")) or "School announcement"
    body = school_info.announcement_text(announcement.get("text"))
    safe_body = discord.utils.escape_markdown(body)
    pages = split_message(safe_body, limit=3500) or [None]
    return [discord.Embed(title=discord.utils.escape_markdown(subject)[:256], description=page,
                          color=FAVICON_COLOR).set_footer(text="WebUntis announcement")
            for page in pages]


def fetch_absences(start, end):
    prefix, _endpoint, opener, auth = webuntis_connection()
    return school_info.personal_absences(opener, f"https://{prefix}.webuntis.com/WebUntis/", auth, start, end)


def absence_description(item):
    start_date = untis.date_label(item.get("startDate"))
    end_date = untis.date_label(item.get("endDate"))
    start = " ".join(filter(None, (start_date, untis.time_label(item.get("startTime")))))
    end = " ".join(filter(None, (end_date, untis.time_label(item.get("endTime")))))
    when = f"{start} to {end}" if start and end and start != end else start or end or "Date unavailable"
    reason = str(item.get("reason") or "No reason listed")
    status = item.get("excuseStatus")
    if not status and item.get("isExcused") is not None:
        status = "Excused" if item["isExcused"] else "Not excused"
    details = " · ".join(discord.utils.escape_markdown(str(value)) for value in (reason, status) if value)
    return f"**{discord.utils.escape_markdown(when)}**\n{details}"


def render_timetable_lookup(student, class_name, monday):
    _prefix, endpoint, opener, _auth = webuntis_connection()
    label, periods, used_class = school_info.timetable_lookup(opener, endpoint, student, class_name, monday)
    names = untis.load_entity_names(opener, endpoint)
    return label, untis.timetable_png(periods, monday, names), used_class


class UntisCommandTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        context = interaction.context
        user_install = interaction.is_user_integration()
        if not context.private_channel and (not user_install or interaction.is_guild_integration()):
            return True
        if user_install and (context.dm_channel or context.private_channel) and interaction.user.id == BOT_OWNER_ID:
            return True
        await interaction.response.send_message(
            "Only the configured bot owner can use a personal install in DMs.",
            ephemeral=True,
        )
        return False


class UntisDiscordBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.dm_messages = True
        intents.message_content = True
        super().__init__(command_prefix=commands.when_mentioned, intents=intents,
                         allowed_mentions=discord.AllowedMentions.none(),
                         tree_cls=UntisCommandTree,
                         allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
                         allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
                         activity=discord.Activity(type=discord.ActivityType.watching, name="WebUntis"))
        self.alert_channel_id = None
        try:
            self.alert_channel_id = json.loads(CHANNEL_STATE.read_text("utf-8")).get("channel_id")
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
        self.snapshot = None
        self.last_checked = None
        self.last_error = None
        self.poll_task = None
        self.started = False
        self.poll_lock = asyncio.Lock()
        config = untis.load_config() or {}
        setting = "WEBUNTIS_SCHEDULE_CHANNELS"
        self.scheduler = schedules.Scheduler(
            self, ROOT / "schedules.json", BOT_OWNER_ID,
            schedules.allowed_pairs(os.getenv(setting, config.get(setting, ""))), save_json,
            {"homework": homework_description, "exams": exam_description}, split_message, log_event)

    def restore_snapshot(self):
        if PLAN_STATE.exists():
            plan = json.loads(PLAN_STATE.read_text("utf-8"))
            if "snapshot" in plan:
                self.snapshot = plan["snapshot"]
                for key in ("today", "end", "plan_end", "exam_end"):
                    self.snapshot[key] = datetime.fromisoformat(self.snapshot[key]).date()
                self.last_checked = datetime.fromisoformat(plan["checked_at"])

    async def setup_hook(self):
        synced = await self.tree.sync()
        print(f"Synced {len(synced)} slash command(s).")
        try:
            channel_state = json.loads(CHANNEL_STATE.read_text("utf-8"))
            guild_id = int(channel_state.get("guild_id", 0))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            guild_id = 0
        if guild_id:
            guild = discord.Object(id=guild_id)
            self.tree.clear_commands(guild=guild)
            guild_synced = await self.tree.sync(guild=guild)
            print(f"Cleared server commands for guild {guild_id}; {len(guild_synced)} remain.")
            channel_state.pop("guild_id", None)
            save_json(CHANNEL_STATE, channel_state)

    async def on_ready(self):
        asyncio.create_task(self.refresh_presence())
        if not self.started:
            self.started = True
            print("Discord bot connected; slash commands and .hw work in the server and in DMs with the bot; change alerts are posted in the server channel.")
            self.restore_snapshot()
            self.scheduler.bind_legacy(self.get_channel(self.alert_channel_id) if self.alert_channel_id else None)
            if REMINDER_STATE.exists() and "sent" not in self.scheduler.data:
                last = json.loads(REMINDER_STATE.read_text("utf-8")).get("last_sent_for")
                if last:
                    self.scheduler.data["sent"] = {f"{gid}/{key}": last for gid in self.scheduler.legacy
                                                   for key in ("homework", "exams")}
                    self.scheduler.persist()
            self.poll_task = asyncio.create_task(self.poll_forever())
            self.reminder_task = asyncio.create_task(self.reminder_forever())
            self.session_task = asyncio.create_task(self.keep_session_forever())
            self.announcement_task = asyncio.create_task(self.announcements_forever())
            await log_event("WebUntis bot started", "Connected to Discord and started polling.")

    async def on_app_command_completion(self, interaction, command):
        await log_slash_command(interaction)

    async def on_message(self, message):
        if message.author.bot:
            return
        try:
            tokens = shlex.split(message.content)
        except ValueError:
            parts = message.content.split(maxsplit=1)
            if parts and parts[0].strip("'\"").casefold() == ".hw":
                await log_homework_command(message, error="Invalid quoting.")
            return
        if not tokens or tokens[0].casefold() != ".hw":
            return

        if message.guild is None and message.author.id != BOT_OWNER_ID:
            await message.channel.send(
                "Only the configured bot owner can use `.hw` in direct messages.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        error = None
        try:
            error = await self._send_homework_response(message, tokens[1:])
        except Exception as exc:
            error = command_error_detail(exc)
            await message.channel.send(
                f"Could not load WebUntis homework: {str(exc)[:1000]}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        finally:
            await log_homework_command(message, error=error)

    @staticmethod
    async def _send_homework_response(message, options):
        if len(options) == 1 and options[0].casefold() == "help":
            embed = discord.Embed(description=(
                "Defaults:\n"
                f"`.hw class:all time:{HW_COMMAND_DEFAULT_WEEKS} past:false future:true`\n\n"
                "`class:` Filter by subject; `all` includes every subject.\n"
                f"`time:` Window in weeks (1–{HW_COMMAND_MAX_WEEKS}); `range:` or `due:` also work.\n"
                "`due:yest`, `due:tdy`, `due:tmrw` (or `range:...`) Show homework due yesterday, today, or tomorrow.\n"
                "`past:` Include past dates; `future:` include future dates. "
                "Week ranges include today. At least one flag must be true."
            ), color=FAVICON_COLOR)
            await message.channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            return

        try:
            class_name, weeks, past, future = parse_homework_options(options)
        except ValueError as exc:
            await message.channel.send(
                f"{exc} Use `.hw help` for available options.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return str(exc)

        today, start, end, homework, names = await asyncio.to_thread(fetch_homework_range, weeks, past, future)
        matches = [item for item in homework if homework_matches_class(item, class_name, names)]
        matches.sort(key=lambda item: str(item.get("dueDate", "")))
        label = "All subjects" if class_name.casefold() == "all" else (homework_subject(matches[0], names) if matches else class_name.title())
        for embed in homework_embeds(matches, names, label, start, end):
            await message.channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def refresh_presence(self):
        await asyncio.sleep(5)
        await self.change_presence(activity=discord.Activity(
            type=discord.ActivityType.watching, name="WebUntis"
        ))
        print("Sent Discord activity: Watching WebUntis.")

    def remember_alert_channel(self, interaction):
        channel = interaction.channel
        guild = interaction.guild
        # Commands run in a DM must never move alerts out of the server channel.
        if guild is None or channel is None or isinstance(channel, discord.DMChannel):
            return
        if interaction.user.id != BOT_OWNER_ID or self.alert_channel_id or not isinstance(channel, discord.TextChannel):
            return
        if not guild.me or not channel.permissions_for(guild.me).send_messages:
            return
        self.alert_channel_id = channel.id
        self.scheduler.bind_legacy(channel)
        save_json(CHANNEL_STATE, {"channel_id": channel.id})

    async def get_alert_channel(self):
        if self.alert_channel_id:
            channel = self.get_channel(int(self.alert_channel_id))
            if isinstance(channel, discord.TextChannel) and channel.guild.me and channel.permissions_for(channel.guild.me).send_messages:
                return channel
        return None

    async def poll_once(self, notify=True, length="normal", retry=False):
        async with self.poll_lock:
            return await self._collect(notify, length, retry)

    async def _collect(self, notify, length, retry):
        full = length == "full"
        fresh = await fetch_snapshot_with_retry(full, retry=retry)
        old_timetable = json.loads(untis.STATE.read_text("utf-8")) if untis.STATE.exists() else None
        old_plan = json.loads(PLAN_STATE.read_text("utf-8")) if PLAN_STATE.exists() else None
        # A failed homework or exam request (None) keeps the last known data. The
        # saved baseline stays None until that kind has loaded once.
        failed = {kind for kind in ("homework", "exams") if fresh[kind] is None}
        for kind in failed:
            known = old_plan or {}
            fresh[kind] = known.get("snapshot", known).get(kind) or []
        old_status = json.loads(untis.STATUS.read_text("utf-8")) if untis.STATUS.exists() else {}
        old_timetable_end = fresh["today"] + timedelta(days=int(old_status.get("timetable_days", old_status.get("days", LOOKAHEAD_DAYS))))
        old_plan_end = fresh["today"] + timedelta(days=int(old_status.get("plan_days", LOOKAHEAD_DAYS)))
        window_start = add_months(fresh["today"], -1) if full else fresh["today"]
        window_end = fresh["exam_end"] if full else fresh["today"] + timedelta(days=NORMAL_CHECK_DAYS)
        checked_days = (window_end - fresh["today"]).days
        lines = []
        initial = old_timetable is None
        if initial:
            lines.append(("Initial timetable snapshot", f"Saved {len(fresh['timetable'])} upcoming lessons."))
        else:
            old_timetable_window = [item for item in old_timetable
                                    if item_in_window(item, "date", window_start, window_end)]
            fresh_timetable_window = [item for item in fresh["timetable"]
                                      if item_in_window(item, "date", window_start, window_end)]
            known_timetable_start = str(old_status.get("timetable_start") or min(
                (str(item.get("date", "")) for item in old_timetable if item.get("date")),
                default=untis.normal_date(fresh["today"]),
            ))
            if full and untis.normal_date(window_start) < known_timetable_start:
                old_keys = {untis.record_key(item, index) for index, item in enumerate(old_timetable_window)}
                fresh_timetable_window = [item for index, item in enumerate(fresh_timetable_window)
                                          if str(item.get("date", "")) >= known_timetable_start
                                          or untis.record_key(item, index) in old_keys]
            for change in untis.diff(old_timetable_window, fresh_timetable_window):
                item = change.record
                item_day = None
                try:
                    item_day = datetime.strptime(str(item.get("date", "")), "%Y%m%d").date()
                except (ValueError, TypeError):
                    pass
                if change.kind == "Added" and item_day is not None and item_day > old_timetable_end:
                    # A first full scan widens the known baseline. Don't report
                    # newly visible lessons as changes until a full baseline exists.
                    continue
                lines.append(untis.format_change(
                    change, fresh["entity_names"],
                    escape=lambda value: discord.utils.escape_markdown(discord.utils.escape_mentions(str(value))),
                ))

        timetable_lines = lines.copy()
        if old_plan is None:
            initial = True
        else:
            # Let past homework age out silently. Otherwise its normal
            # disappearance after the due date looks like a removal.
            homework_before = [item for item in old_plan.get("homework") or []
                               if item_in_window(item, "dueDate", fresh["today"], window_end)]
            homework_for_compare = [item for item in fresh["homework"]
                                    if item_in_window(item, "dueDate", fresh["today"], window_end)]
            if full and old_plan_end < window_end:
                known_homework = set(stable_items(homework_before))
                homework_for_compare = [item for item in homework_for_compare
                                        if (str(item.get("dueDate", "")) <= untis.normal_date(old_plan_end)
                                            or next(iter(stable_items([item])), "") in known_homework)]
            if "homework" not in failed and old_plan.get("homework") is not None:
                lines.extend(change_lines(homework_before, homework_for_compare, "Homework",
                                         lambda item: homework_description(item, fresh["entity_names"])))
            if "exams" in failed or old_plan.get("exams") is None:
                pass
            elif old_plan.get("exam_identity_version", 0) >= 2:
                exams_before = [item for item in old_plan.get("exams", [])
                                if item_in_window(item, "examDate" if item.get("examDate") else "date", window_start, window_end)]
                exams_for_compare = [item for item in fresh["exams"]
                                     if item_in_window(item, "examDate" if item.get("examDate") else "date", window_start, window_end)]
                known_exam_start = str(old_status.get("exam_start") or min(
                    (str(item.get("examDate") or item.get("date") or "") for item in old_plan.get("exams", [])),
                    default=untis.normal_date(fresh["today"]),
                ))
                if full and untis.normal_date(window_start) < known_exam_start:
                    old_exam_keys = set(stable_items(exams_before))
                    exams_for_compare = [item for item in exams_for_compare
                                         if str(item.get("examDate") or item.get("date") or "") >= known_exam_start
                                         or next(iter(stable_items([item])), "") in old_exam_keys]
                lines.extend(change_lines(exams_before, exams_for_compare, "Exam", exam_description))
            else:
                # The previous comparator collapsed all id=0 exams into one
                # row. Re-key once without reporting the migration as additions.
                print("Initialized collision-free exam baseline; suppressed migration alerts.")
        # Persist only after public channel notifications succeed, so a temporary
        # Discord failure does not silently discard changes before the next poll.
        if notify and not initial and lines:
            channel = await self.get_alert_channel()
            legacy_lines = lines
            if channel:
                gid = getattr(getattr(channel, "guild", None), "id", None)
                if "changes" in self.scheduler.data.get(str(gid), {}):
                    legacy_lines = lines[len(timetable_lines):]
            if channel and legacy_lines:
                message = f"<@{BOT_OWNER_ID}> **WebUntis update**\n" + "\n\n".join(
                    f"**{kind}**\n{detail}" for kind, detail in legacy_lines)
                for chunk in split_message(message):
                    await channel.send(chunk, allowed_mentions=discord.AllowedMentions(
                        everyone=False, roles=False, replied_user=False, users=[discord.Object(id=BOT_OWNER_ID)]))

        if old_timetable is None:
            timetable_state = fresh["timetable"]
        else:
            timetable_state = merge_window(old_timetable, fresh["timetable"], "date", window_start, window_end)
        save_json(untis.STATE, sorted(timetable_state, key=untis.schedule_sort_key))
        plan = old_plan or {}
        homework_state, exam_state = plan.get("homework"), plan.get("exams")
        if "homework" not in failed:
            homework_state = (fresh["homework"] if homework_state is None else
                              merge_window(homework_state, fresh["homework"], "dueDate", fresh["today"], window_end))
        if "exams" not in failed:
            exam_state = (fresh["exams"] if exam_state is None else
                          merge_window(exam_state, fresh["exams"], "examDate", window_start, window_end))
        checked = datetime.now(timezone.utc)
        saved = dict(fresh)
        for key in ("today", "end", "plan_end", "exam_end"):
            saved[key] = fresh[key].isoformat()
        save_json(PLAN_STATE, {
            "snapshot": saved, "checked_at": checked.isoformat(),
            "homework": homework_state, "exams": exam_state,
            "exam_identity_version": plan.get("exam_identity_version", 0) if "exams" in failed else 2,
        })
        save_json(untis.STATUS, {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "entries": len(timetable_state), "days": max(checked_days, int(old_status.get("days", 0))),
            "timetable_days": max(checked_days, int(old_status.get("timetable_days", old_status.get("days", TIMETABLE_LOOKAHEAD_DAYS)))),
            # Only a successful load widens the range the baseline covers.
            "plan_days": max(0 if "homework" in failed else checked_days, int(old_status.get("plan_days", LOOKAHEAD_DAYS))),
            "timetable_start": min(str(old_status.get("timetable_start") or untis.normal_date(window_start)), untis.normal_date(window_start)),
            "exam_start": old_status.get("exam_start") if "exams" in failed else min(str(old_status.get("exam_start") or untis.normal_date(window_start)), untis.normal_date(window_start)),
            "homework": len(fresh["homework"]), "exams": len(fresh["exams"]),
        })
        self.snapshot = fresh
        self.last_checked = checked
        if notify and not initial and timetable_lines:
            self.scheduler.queue_changes(timetable_lines, checked)
        self.last_error = None
        if initial or lines:
            await log_event("WebUntis check", f"{'Initial snapshot saved' if initial else 'Changes detected'}: {len(lines)} change(s).")
        return {"initial": initial, "changes": len(lines), "snapshot": fresh}

    async def poll_forever(self):
        await self.wait_until_ready()
        scheduler = self.scheduler
        previous = None
        failures = 0
        while not self.is_closed():
            scheduler.wake.clear()
            task = scheduler.get(None, "collection")
            if not task["enabled"]:
                scheduler.next_poll = previous = None
                await scheduler.wake.wait()
                continue
            if previous:
                scheduler.next_poll = previous + timedelta(seconds=schedules.interval(task, previous))
                delay = (scheduler.next_poll - datetime.now(timezone.utc)).total_seconds()
                if delay > 0:
                    try:
                        await asyncio.wait_for(scheduler.wake.wait(), delay)
                        continue
                    except asyncio.TimeoutError:
                        pass
            scheduler.next_poll = None
            try:
                await self.poll_once(retry=True)
                failures = 0
            except Exception as exc:
                failures += 1
                self.last_error = str(exc)
                print_check_error("WebUntis check failed", exc)
                if failures >= POLL_FAILURES_BEFORE_ALERT:
                    await log_event("WebUntis check failed",
                                    f"{failures} scheduled checks in a row failed.\n"
                                    f"Error: `{command_error_detail(exc)}`", error=True)
            previous = datetime.now(timezone.utc)

    async def post_announcements(self, channel_id):
        announcements = await asyncio.to_thread(fetch_announcements)
        if not announcements:
            return
        try:
            sent = set(json.loads(ANNOUNCEMENT_STATE.read_text("utf-8")))
        except FileNotFoundError:
            sent = set()

        for announcement in announcements:
            embeds = announcement_embeds(announcement)
            identity = json.dumps([
                channel_id, announcement.get("id"), [embed.to_dict() for embed in embeds],
            ], sort_keys=True)
            fingerprint = hashlib.sha256(identity.encode("utf-8")).hexdigest()
            pending = [(f"{fingerprint}:{index}", embed) for index, embed in enumerate(embeds)
                       if f"{fingerprint}:{index}" not in sent]
            if not pending:
                continue
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
            for key, embed in pending:
                await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                sent.add(key)
                save_json(ANNOUNCEMENT_STATE, sorted(sent))

    async def announcements_forever(self):
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                config = untis.load_config() or {}
                channel_id = os.environ.get(ANNOUNCEMENT_CHANNEL_SETTING) or config.get(ANNOUNCEMENT_CHANNEL_SETTING)
                if channel_id:
                    await self.post_announcements(int(channel_id))
            except Exception as error:
                print(f"School announcement check failed: {type(error).__name__}", file=sys.stderr)
            await asyncio.sleep(ANNOUNCEMENT_POLL_SECONDS)

    async def keep_session_forever(self):
        while not self.is_closed():
            await asyncio.sleep(SESSION_KEEPALIVE_SECONDS)
            await asyncio.to_thread(keep_session_alive)

    async def reminder_forever(self):
        await self.wait_until_ready()
        while not self.is_closed():
            await self.scheduler.tick(datetime.now(SCHOOL_TZ))
            await asyncio.sleep(10)


bot = UntisDiscordBot()


@bot.tree.command(name="schedules", description="Manage scheduled WebUntis posts")
async def schedules_command(interaction: discord.Interaction):
    view = ScheduleView(bot.scheduler, interaction.guild_id, interaction.user.id)
    if await view.interaction_check(interaction):
        await interaction.response.send_message(view.build(), view=view, ephemeral=True)


@bot.tree.error
async def command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    name = interaction.command.name if interaction.command else None
    responded = interaction.response.is_done()
    sender = interaction.followup.send if responded else interaction.response.send_message
    try:
        if name in {"announcements", "absences", "timetable-lookup", "timetable", "homework", "exams"} and responded and interaction.context.private_channel:
            print(f"Shared command failed: {type(error).__name__}", file=sys.stderr)
            await sender("I couldn't load that from WebUntis. Try again in a moment.")
        elif name in {"announcements", "absences", "timetable-lookup"}:
            print(f"School command failed: {type(error).__name__}", file=sys.stderr)
            await sender(embed=discord.Embed(description="I couldn't load that from WebUntis. Try again in a moment.",
                                             color=FAVICON_COLOR), ephemeral=True)
        else:
            print(f"Slash command failed: {error}", file=sys.stderr)
            message = f"That command failed: {str(error)[:1200]}"
            if name in {"check", "status"}:
                await sender(embed=discord.Embed(description=message, color=FAVICON_COLOR), ephemeral=True)
            else:
                await sender(message, ephemeral=interaction.context.private_channel)
    finally:
        await log_slash_command(interaction, error=command_error_detail(error))


async def get_snapshot(interaction, required=None):
    if bot.snapshot is not None:
        return bot.snapshot
    await interaction.response.defer(thinking=True)
    snapshot = await asyncio.to_thread(fetch_snapshot)
    if required and snapshot[required] is None:
        raise RuntimeError(f"WebUntis did not return {required}. Try again later.")
    return {**snapshot, "homework": snapshot["homework"] or [], "exams": snapshot["exams"] or []}


@bot.tree.command(name="timetable", description="Show the linked WebUntis account's timetable week")
@app_commands.choices(week=[
    app_commands.Choice(name="1 · Next week", value=1),
    app_commands.Choice(name="2 · The week after", value=2),
    app_commands.Choice(name="3 · In three weeks", value=3),
    app_commands.Choice(name="4 · In four weeks", value=4),
])
@app_commands.choices(mode=[
    app_commands.Choice(name="Light", value="light"),
    app_commands.Choice(name="Dark", value="dark"),
])
async def timetable_command(
    interaction: discord.Interaction,
    week: app_commands.Choice[int] | None = None,
    mode: app_commands.Choice[str] | None = None,
):
    snapshot = await get_snapshot(interaction)
    today = snapshot["today"]
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=week.value if week else 0)
    image = await asyncio.to_thread(
        untis.timetable_png, snapshot["timetable"], monday, snapshot["entity_names"],
        today, snapshot["end"], snapshot["homework"], snapshot["exams"], None,
        mode.value if mode else "light", now=datetime.now(SCHOOL_TZ),
    )
    file = discord.File(BytesIO(image), filename=f"webuntis-week-{mode.value if mode else 'light'}.png")
    if interaction.response.is_done():
        await interaction.followup.send(file=file)
    else:
        await interaction.response.send_message(file=file)


@bot.tree.command(name="homework", description="Show homework due from the linked WebUntis account")
@app_commands.choices(mode=[
    app_commands.Choice(name="Light", value="light"),
    app_commands.Choice(name="Dark", value="dark"),
])
async def homework_command(interaction: discord.Interaction, mode: app_commands.Choice[str] | None = None):
    snapshot = await get_snapshot(interaction, "homework")
    image = await asyncio.to_thread(
        untis.homework_png, snapshot["homework"], snapshot["entity_names"],
        snapshot["today"], snapshot["plan_end"], mode.value if mode else "light",
    )
    file = discord.File(BytesIO(image), filename=f"webuntis-homework-{mode.value if mode else 'light'}.png")
    if interaction.response.is_done():
        await interaction.followup.send(file=file)
    else:
        await interaction.response.send_message(file=file)


@bot.tree.command(name="exams", description="List upcoming exams from the linked WebUntis account")
async def exams_command(interaction: discord.Interaction):
    snapshot = await get_snapshot(interaction, "exams")
    week_start = snapshot["today"] - timedelta(days=snapshot["today"].weekday())
    items = [item for item in snapshot["exams"]
             if untis.normal_date(week_start) <= str(item.get("examDate") or item.get("date") or "")
             <= untis.normal_date(snapshot["exam_end"])]
    items.sort(key=lambda item: str(item.get("examDate") or item.get("date") or ""))
    for index, embed in enumerate(exam_embeds(items, snapshot["entity_names"], week_start, snapshot["exam_end"])):
        if index == 0 and not interaction.response.is_done():
            await interaction.response.send_message(embed=embed)
        else:
            await interaction.followup.send(embed=embed)


@bot.tree.command(name="announcements", description="Read today's public WebUntis school announcements")
async def announcements_command(interaction: discord.Interaction):
    ephemeral = not interaction.context.private_channel
    await interaction.response.defer(thinking=True, ephemeral=ephemeral)
    announcements = await asyncio.to_thread(fetch_announcements)
    if not announcements:
        embed = discord.Embed(title="School announcements", description="No announcements today.", color=FAVICON_COLOR)
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)
        return
    for announcement in announcements:
        for embed in announcement_embeds(announcement):
            await interaction.followup.send(embed=embed, ephemeral=ephemeral, allowed_mentions=discord.AllowedMentions.none())


async def require_owner(interaction):
    if interaction.user.id == BOT_OWNER_ID:
        return True
    embed = discord.Embed(description="Only the configured bot owner can use this command.", color=FAVICON_COLOR)
    await interaction.response.send_message(embed=embed, ephemeral=True)
    await report_slash_failure(interaction, "Access denied. Bot owner only.")
    return False


@bot.tree.command(name="absences", description="View your own WebUntis absences")
@app_commands.describe(days="Number of days to look back, including today. Defaults to 30.")
async def absences_command(interaction: discord.Interaction, days: app_commands.Range[int, 1, 366] = 30):
    if not await require_owner(interaction):
        return
    ephemeral = not interaction.context.private_channel
    await interaction.response.defer(thinking=True, ephemeral=ephemeral)
    end = untis.school_today()
    start = end - timedelta(days=days - 1)
    try:
        absences = await asyncio.to_thread(fetch_absences, start, end)
    except school_info.SchoolInfoUnavailable as error:
        embed = discord.Embed(title="Absences", description=str(error), color=FAVICON_COLOR)
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)
        await report_slash_failure(interaction, command_error_detail(error))
        return
    absences.sort(key=lambda item: (
        str(item.get("startDate") or ""), str(item.get("startTime") or "").zfill(4),
    ), reverse=True)
    description = "\n\n".join(absence_description(item) for item in absences) or "No absences in this date range."
    for page in split_message(description, limit=3500):
        embed = discord.Embed(title="Absences", description=page, color=FAVICON_COLOR)
        embed.set_footer(text=f"{untis.date_label(untis.normal_date(start))} to {untis.date_label(untis.normal_date(end))}")
        await interaction.followup.send(embed=embed, ephemeral=ephemeral, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="timetable-lookup", description="Look up a student or class timetable in WebUntis")
@app_commands.describe(student="Student's full name as shown in WebUntis",
                       class_name="Exact class name, also used if the student timetable is unavailable",
                       week="Weeks ahead, where 0 is this week")
async def timetable_lookup_command(interaction: discord.Interaction, student: str | None = None,
                                   class_name: str | None = None, week: app_commands.Range[int, 0, 4] = 0):
    if not await require_owner(interaction):
        return
    ephemeral = not interaction.context.private_channel
    await interaction.response.defer(thinking=True, ephemeral=ephemeral)
    today = untis.school_today()
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=week)
    try:
        label, image, used_class = await asyncio.to_thread(render_timetable_lookup, student, class_name, monday)
    except school_info.SchoolInfoUnavailable as error:
        embed = discord.Embed(title="Timetable lookup", description=str(error), color=FAVICON_COLOR)
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)
        await report_slash_failure(interaction, command_error_detail(error))
        return
    filename = "webuntis-timetable.png"
    embed = discord.Embed(title=f"Timetable · {label}"[:256], color=FAVICON_COLOR)
    if used_class:
        embed.description = "The student timetable was unavailable. This is the class timetable."
    embed.set_image(url=f"attachment://{filename}")
    await interaction.followup.send(embed=embed, file=discord.File(BytesIO(image), filename=filename), ephemeral=ephemeral)


@bot.tree.command(name="status", description="Check when the bot last reached WebUntis")
async def status_command(interaction: discord.Interaction):
    checked = bot.last_checked.astimezone(SCHOOL_TZ).strftime("%d %b %Y %H:%M %Z") if bot.last_checked else "not yet"
    if bot.snapshot:
        counts = f"{len(bot.snapshot['timetable'])} lessons · {len(bot.snapshot['homework'])} homework · {len(bot.snapshot['exams'])} exams"
    else:
        counts = "No WebUntis snapshot yet"
    error = f"\nLatest error: {bot.last_error[:800]}" if bot.last_error else ""
    embed = discord.Embed(description=f"Last successful check: {checked}\n{counts}{error}", color=FAVICON_COLOR)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="restart", description="Restart the WebUntis bot")
async def restart_command(interaction: discord.Interaction):
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message("You can't use this command because you don't own this bot.", ephemeral=True)
        await report_slash_failure(interaction, "Access denied. Bot owner only.")
        return

    await interaction.response.send_message(
        "Restart requested. Use /status in a few seconds to check the bot.", ephemeral=True
    )
    await log_slash_command(interaction)
    await bot.close()
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])


@bot.tree.command(name="check", description="Check WebUntis now and post any changes in the alert channel")
@app_commands.choices(length=[
    app_commands.Choice(name="Normal · 3 weeks", value="normal"),
    app_commands.Choice(name="Full · 1 month back, 5 months ahead", value="full"),
])
async def check_command(interaction: discord.Interaction, length: app_commands.Choice[str] | None = None):
    if not await require_owner(interaction):
        return
    bot.remember_alert_channel(interaction)
    await interaction.response.defer(thinking=True, ephemeral=True)
    selected_length = length.value if length else "normal"
    range_label = "last month through the next 5 months" if selected_length == "full" else "the next 3 weeks"
    failure = None
    try:
        result = await bot.poll_once(notify=True, length=selected_length)
        if result["initial"]:
            message = f"Saved the first {range_label} WebUntis snapshot. Future changes will use configured destinations."
        elif result["changes"]:
            message = f"Found {result['changes']} change(s) within {range_label}. Using configured server alert channels."
        else:
            message = f"Checked the {range_label} window; nothing has changed."
    except Exception as exc:
        bot.last_error = str(exc)
        failure = command_error_detail(exc)
        message = f"Check failed: {str(exc)[:1500]}"
    await interaction.followup.send(embed=discord.Embed(description=message, color=FAVICON_COLOR), ephemeral=True)
    if failure is not None:
        await report_slash_failure(interaction, failure)


def main():
    config = untis.load_config() or {}
    token = str(config.get("DISCORD_BOT_TOKEN", "")).strip()
    if not token:
        print("Add DISCORD_BOT_TOKEN to the private .env file before starting the bot.", file=sys.stderr)
        return 2
    # systemd stops the service with SIGTERM. Treat it like Ctrl+C so cleanup runs.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        bot.run(token, log_handler=None)
    except discord.LoginFailure:
        print("Discord rejected the bot token. Replace it in .env and restart the service.", file=sys.stderr)
        return 1
    finally:
        webuntis_logout()
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)

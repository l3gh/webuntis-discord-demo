"""Per-installation scheduling. All mutations run on the Discord event loop."""
import asyncio
import json
from datetime import datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

import discord

import legacy_bot as untis

TZ = ZoneInfo("Europe/Vienna")
TASKS = {"homework": "Homework", "exams": "Exams", "changes": "Timetable changes",
         "week": "Weekly timetable", "collection": "Global collection"}
DAYS = "Mon Tue Wed Thu Fri Sat Sun".split()


def default_task(key, legacy=None):
    if key == "collection":
        return dict(enabled=True, minutes=None)
    inherited = legacy if key != "week" else None
    return dict(enabled=bool(inherited), channel=inherited, mention=bool(inherited),
                time=None if key == "changes" else "18:00", days=[7] if key == "week" else list(range(1, 8)),
                images=["light"] if key == "week" else [])


def next_slot(task, now, last=None):
    """First future Vienna wall time. Skip missing hours and use the first fold."""
    hour, minute = map(int, task["time"].split(":"))
    for offset in range(15):
        day = now.astimezone(TZ).date() + timedelta(days=offset)
        if day.isoweekday() not in task["days"] or day.isoformat() == last:
            continue
        slot = datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)
        if slot.timestamp() >= now.timestamp() and datetime.fromtimestamp(slot.timestamp(), TZ) == slot:
            return slot
    return None


def interval(task, now):
    if task["minutes"]:
        return task["minutes"] * 60
    local = now.astimezone(TZ)
    return 300 if local.weekday() < 5 and 6 <= local.hour < 15 else 900


def allowed_pairs(value):
    pairs = set()
    for entry in value.split(","):
        if entry.strip():
            guild, channel = entry.strip().split(":")
            pairs.add((int(guild), int(channel)))
    return pairs


class Scheduler:
    def __init__(self, bot, path, owner, pairs, save, describe, split, log=None):
        self.log = log
        self.bot, self.path, self.owner = bot, path, owner
        self.pairs, self.save, self.describe, self.split = pairs, save, describe, split
        self.data = json.loads(path.read_text()) if path.exists() else {}
        self.wake = asyncio.Event()
        self.next_poll = None
        self.legacy = {}
        self.delivery_lock = asyncio.Lock()

    def persist(self):
        self.save(self.path, self.data)

    def bind_legacy(self, channel):
        self.legacy = {channel.guild.id: channel.id} if channel else {}

    def get(self, guild, key):
        if key == "collection":
            return self.data.get(key, default_task(key))
        return self.data.get(str(guild), {}).get(key, default_task(key, self.legacy.get(guild)))

    def put(self, guild, key, task):
        if key == "collection":
            self.data[key] = task
            self.wake.set()
        else:
            self.data.setdefault(str(guild), {})[key] = task
            if key == "changes" and not task["enabled"]:
                self.data.get("pending", {}).pop(str(guild), None)
        self.persist()

    def destination(self, guild, task, member=None):
        cid = task["channel"]
        if not cid or ((guild, cid) not in self.pairs and self.legacy.get(guild) != cid):
            return None
        channel = self.bot.get_channel(cid)
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild or not channel.guild.me:
            return None
        perms = channel.permissions_for(channel.guild.me)
        if not perms.view_channel or not perms.send_messages or (task["images"] and not perms.attach_files):
            return None
        if member is not None and not channel.permissions_for(member).view_channel:
            return None
        return channel

    def last(self, guild, key):
        return self.data.get("sent", {}).get(f"{guild}/{key}")

    def queue_changes(self, lines, checked):
        self.data["latest"] = [checked.isoformat(), lines]
        if lines:
            for gid, settings in list(self.data.items()):
                if (gid.isdigit() and settings.get("changes", {}).get("enabled")
                        and ((int(gid), settings["changes"]["channel"]) in self.pairs
                             or self.legacy.get(int(gid)) == settings["changes"]["channel"])):
                    pending = self.data.setdefault("pending", {}).setdefault(gid, [])
                    pending.append([checked.isoformat(), lines])
        self.persist()

    async def render(self, keys, task, day, changes=None):
        snapshot = self.bot.snapshot
        checked = self.bot.last_checked
        if not snapshot or not checked:
            return []
        tomorrow = day + timedelta(days=1)
        date_key = untis.normal_date(tomorrow)
        sections = []
        if "changes" in keys:
            for stamp, lines in changes or []:
                sections.append(f"**Timetable changes · <t:{int(datetime.fromisoformat(stamp).timestamp())}:f>**")
                sections.extend(f"**{kind}**\n{detail}" for kind, detail in lines)
        elif "week" in keys:
            tomorrow = day + timedelta(days=7-day.weekday())
            sections.append(f"**Week of {tomorrow:%d %b %Y}**")
        else:
            for key in keys:
                items = [item for item in snapshot[key]
                         if (str(item.get("dueDate")) == date_key and not item.get("completed")
                             if key == "homework" else str(item.get("examDate") or item.get("date")) == date_key)]
                if items:
                    sections.append(f"**{TASKS[key]}**\n" + "\n".join(
                        "• " + self.describe[key](item, snapshot["entity_names"]) for item in items))
            if sections:
                sections.insert(0, f"⏰ **Due tomorrow · {untis.date_label(date_key)}**")
        if not sections:
            return []
        prefix = f"<@{self.owner}> " if task["mention"] else ""
        content = prefix + "\n\n".join(sections) + f"\nCollected <t:{int(checked.timestamp())}:f>"
        files = []
        monday = tomorrow - timedelta(days=tomorrow.weekday())
        for mode in task["images"]:
            image = await asyncio.to_thread(
                untis.timetable_png, snapshot["timetable"], monday, snapshot["entity_names"],
                snapshot["today"], snapshot["end"], snapshot["homework"], snapshot["exams"],
                None, mode, now=datetime.now(TZ))
            files.append(discord.File(BytesIO(image), filename=f"week-{mode}.png"))
        return [dict(content=chunk, files=[] if index else files)
                for index, chunk in enumerate(self.split(content))]

    async def tick(self, now):
        now = now.astimezone(TZ).replace(second=0, microsecond=0)
        async with self.delivery_lock:
            guilds = set(self.legacy) | {int(k) for k in self.data if k.isdigit()}
            for guild in guilds:
                groups = []
                for key in ("homework", "exams", "week", "changes"):
                    task = self.get(guild, key)
                    if not task["enabled"]:
                        continue
                    if key == "changes":
                        if not self.data.get("pending", {}).get(str(guild)):
                            continue
                    if task["time"] and next_slot(task, now, self.last(guild, key)) != now:
                        continue
                    inherited = self.data.get(str(guild), {})
                    if (key == "exams" and groups and groups[0][1] == task
                            and "homework" not in inherited and "exams" not in inherited):
                        groups[0][0].append(key)
                    else:
                        groups.append(([key], task))
                for keys, task in groups:
                    try:
                        await self.deliver(guild, keys, task, now.date())
                    except Exception as exc:
                        detail = f"{guild}/{keys}: {type(exc).__name__}"
                        print(f"Schedule delivery failed for {detail}")
                        if self.log:
                            await self.log("Schedule delivery failed", detail, error=True)

    async def deliver(self, guild, keys, task, day):
        if not self.destination(guild, task) or not self.bot.snapshot:
            return
        changes = self.data.get("pending", {}).get(str(guild), [])[:] if "changes" in keys else []
        posts = await self.render(keys, task, day, changes)
        progress = f"{guild}/{'/'.join(keys)}/{changes[0][0] if changes else day}"
        sent = self.data.setdefault("progress", {})
        for index, post in enumerate(posts):
            if index < sent.get(progress, 0):
                continue
            channel = self.destination(guild, task)
            if not channel or any(self.get(guild, key) != task for key in keys):
                return
            await channel.send(**post, allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, replied_user=False,
                users=[discord.Object(id=self.owner)] if task["mention"] else False))
            sent[progress] = index + 1
            self.persist()
        if changes:
            pending = self.data.get("pending", {}).get(str(guild), [])
            if pending[:len(changes)] == changes:
                del pending[:len(changes)]
        if task["time"]:
            for key in keys:
                self.data.setdefault("sent", {})[f"{guild}/{key}"] = day.isoformat()
        sent.pop(progress, None)
        self.persist()
        if posts and self.log:
            await self.log("Schedule delivered", f"{', '.join(keys)} in server {guild}")

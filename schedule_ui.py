"""Ephemeral schedule drafts, bound to one caller and one guild."""
import re
from datetime import datetime

import discord

from schedules import DAYS, TASKS, TZ, next_slot


class Timing(discord.ui.Modal, title="Timing"):
    def __init__(self, view):
        super().__init__(timeout=300)
        self.view = view
        task = view.draft
        if view.key == "collection":
            self.when = discord.ui.TextInput(label="Minutes (5–1440) or auto", default=str(task["minutes"] or "auto"))
        else:
            label = "Vienna HH:MM or instant" if view.key == "changes" else "Time in Europe/Vienna (HH:MM)"
            self.when = discord.ui.TextInput(label=label, default=task["time"] or "instant")
            self.days = discord.ui.TextInput(label="Weekdays (Monday=1 to Sunday=7)",
                                             default=",".join(map(str, task["days"])))
            self.add_item(self.days)
        self.add_item(self.when)

    async def on_submit(self, interaction):
        if not await self.view.interaction_check(interaction):
            return
        value = self.when.value.strip()
        try:
            if self.view.key == "collection":
                minutes = None if value == "auto" else int(value)
                if minutes is not None and not 5 <= minutes <= 1440:
                    raise ValueError
                await self.view.edit(interaction, minutes=minutes)
            elif self.view.key == "changes" and value == "instant":
                await self.view.edit(interaction, time=None)
            else:
                days = sorted({int(d) for d in self.days.value.split(",")})
                if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) or not 1 <= min(days) <= max(days) <= 7:
                    raise ValueError
                await self.view.edit(interaction, time=value, days=days)
        except ValueError:
            await interaction.response.send_message("Invalid timing. Check the format and range.", ephemeral=True)


class ScheduleView(discord.ui.View):
    def __init__(self, scheduler, guild, user, key=None, draft=None, original=None):
        super().__init__(timeout=300)
        self.scheduler, self.guild, self.user = scheduler, guild, user
        self.key = key
        self.original = original or (scheduler.get(guild, key) if key else None)
        self.draft = draft or self.original
        self.previewed = False

    @property
    def owner(self):
        return self.user == self.scheduler.owner

    async def interaction_check(self, interaction):
        valid = interaction.user.id == self.user and interaction.guild_id == self.guild
        if not self.owner:
            valid = (valid and self.guild is not None and self.key != "collection"
                     and interaction.permissions.manage_guild
                     and (self.guild, interaction.channel_id) in self.scheduler.pairs)
        if not valid:
            await interaction.response.send_message(
                "Use Manage Server in an approved schedule channel, or contact the bot owner.", ephemeral=True)
        return bool(valid)

    def button(self, label, action, row=0, disabled=False):
        button = discord.ui.Button(label=label, row=row, disabled=disabled)
        button.callback = action
        self.add_item(button)

    def summary(self, key, task):
        if not task["enabled"]:
            return "Paused"
        if key == "changes" and not task["time"]:
            return "Enabled · on the next detected change"
        if key == "collection":
            slot = self.scheduler.next_poll
        else:
            slot = next_slot(task, datetime.now(TZ), self.scheduler.last(self.guild, key))
        return f"Enabled · next <t:{int(slot.timestamp())}:f>" if slot else "Enabled · starting"

    def build(self):
        if not self.key:
            lines = ["**Schedules · Europe/Vienna**"]
            for key, title in TASKS.items():
                if key == "collection":
                    if not self.owner:
                        continue
                elif not self.guild or (self.guild not in self.scheduler.legacy and
                                        not any(g == self.guild for g, _ in self.scheduler.pairs)):
                    continue
                lines.append(f"{title} · {self.summary(key, self.scheduler.get(self.guild, key))}")
                self.button(title, self.open_task(key))
            return "\n".join(lines)
        task = self.draft
        lines = [f"**{TASKS[self.key]}** · {self.summary(self.key, task)}"]
        self.button("Timing", self.timing)
        if self.key == "collection":
            lines.append(f"Every {task['minutes']} minutes" if task["minutes"] else
                         "Auto · 5 minutes weekdays 06–15 Vienna, otherwise 15 minutes")
            self.button("Run now", self.run)
        else:
            if task["time"]:
                lines.append(f"{task['time']} Vienna · " + ", ".join(DAYS[d-1] for d in task["days"]))
            lines.append(f"<#{task['channel']}>" if task["channel"] else "Choose an approved channel")
            self.button("Mention owner: " + ("yes" if task["mention"] else "no"), self.mention)
            self.button("Preview", self.preview)
            images = discord.ui.Select(placeholder="Attachments · timetable images", row=1,
                                       min_values=int(self.key == "week"), max_values=2,
                                       options=[discord.SelectOption(label=f"Timetable · {mode}", value=mode,
                                                                     default=mode in task["images"])
                                                for mode in ("light", "dark")])
            async def select_images(interaction):
                await self.edit(interaction, images=list(images.values))
            images.callback = select_images
            self.add_item(images)
            picker = discord.ui.ChannelSelect(channel_types=[discord.ChannelType.text], row=2,
                                              placeholder="Channel")
            async def select_channel(interaction):
                updated = dict(task, channel=picker.values[0].id)
                if not self.destination(interaction, updated):
                    return await self.invalid(interaction)
                await self.edit(interaction, channel=updated["channel"])
            picker.callback = select_channel
            self.add_item(picker)
        self.button("Pause" if task["enabled"] else "Resume", self.toggle, 3)
        self.button("Save", self.save, 3, task["enabled"] and self.key != "collection" and not self.previewed)
        self.button("Back", self.back, 3)
        lines.append("Save applies edits. Back discards them.")
        return "\n".join(lines)

    def open_task(self, key):
        async def open_detail(interaction):
            await self.show(interaction, ScheduleView(self.scheduler, self.guild, self.user, key))
        return open_detail

    async def show(self, interaction, view):
        await interaction.response.edit_message(content=view.build(), view=view)

    async def back(self, interaction):
        await self.show(interaction, ScheduleView(self.scheduler, self.guild, self.user))

    async def edit(self, interaction, **changes):
        await self.show(interaction, ScheduleView(self.scheduler, self.guild, self.user, self.key,
                                                dict(self.draft, **changes), self.original))

    async def toggle(self, interaction):
        await self.edit(interaction, enabled=not self.draft["enabled"])

    async def mention(self, interaction):
        await self.edit(interaction, mention=not self.draft["mention"])

    async def timing(self, interaction):
        await interaction.response.send_modal(Timing(self))

    def destination(self, interaction, task):
        if not self.owner and (self.guild, task["channel"]) not in self.scheduler.pairs:
            return None
        return self.scheduler.destination(self.guild, task, None if self.owner else interaction.user)

    async def invalid(self, interaction):
        await interaction.response.send_message(
            "Choose a visible, approved channel with Send Messages and any needed Attach Files permission.",
            ephemeral=True)

    async def preview(self, interaction):
        if not await self.interaction_check(interaction):
            return
        if not self.destination(interaction, self.draft):
            return await self.invalid(interaction)
        await interaction.response.defer()
        now = datetime.now(TZ)
        day = now.date()
        changes = []
        if self.key == "changes":
            changes = self.scheduler.data.get("pending", {}).get(str(self.guild), [])
            if not changes and self.scheduler.data.get("latest"):
                changes = [self.scheduler.data["latest"]]
        else:
            slot = next_slot(self.draft, now, self.scheduler.last(self.guild, self.key))
            if slot:
                day = slot.date()
        posts = await self.scheduler.render([self.key], self.draft, day, changes)
        if not posts:
            await interaction.followup.send("No matching saved data. Nothing would be posted.", ephemeral=True)
        for post in posts:
            await interaction.followup.send(**post, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        self.previewed = True
        for button in self.children:
            if getattr(button, "label", None) == "Save":
                button.disabled = False
        await interaction.edit_original_response(view=self)

    async def save(self, interaction):
        if not await self.interaction_check(interaction):
            return
        if self.original != self.scheduler.get(self.guild, self.key):
            return await interaction.response.send_message("Schedule changed. Reopen it before saving.", ephemeral=True)
        if self.key != "collection":
            if self.draft["enabled"] and not self.previewed:
                return await interaction.response.send_message("Preview first.", ephemeral=True)
            check_channel = self.draft["enabled"] or self.draft["channel"] != self.original["channel"]
            if check_channel and not self.destination(interaction, self.draft):
                return await self.invalid(interaction)
        self.scheduler.put(self.guild, self.key, self.draft)
        await self.back(interaction)

    async def run(self, interaction):
        if not await self.interaction_check(interaction) or not self.owner:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await self.scheduler.bot.poll_once()
            message = f"Collected · {result['changes']} changes."
        except Exception:
            message = "Collection failed. Check the bot logs."
        await interaction.followup.send(message, ephemeral=True)

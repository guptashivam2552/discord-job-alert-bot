"""Slash commands: /watch (configure a channel), /jobs (search now), /botstatus."""

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Literal, Optional

import discord
from discord import app_commands

from .companies import MAX_COMPANIES_PER_WATCH, parse_companies
from .emails import MAX_EMAILS_PER_WATCH, is_clear_request, parse_emails
from .filters import build_query
from .formatting import EMBEDS_PER_MESSAGE, chunk_embeds, job_embed
from .models import Job
from .service import sort_jobs
from .store import DatabaseError
from .util import format_age, parse_since, utcnow

if TYPE_CHECKING:
    from .bot import JobBot

log = logging.getLogger(__name__)

MAX_WATCHES_PER_CHANNEL = 10
MAX_WATCHES_PER_GUILD = 50
MAX_RESULTS_SHOWN = 10 * EMBEDS_PER_MESSAGE  # 100 jobs, sent as 10 messages
MIN_SINCE = timedelta(minutes=10)
MAX_SINCE = timedelta(days=7)

# The dropdown for the work type. "any" means onsite, hybrid or remote.
Workplace = Literal["any", "onsite", "hybrid", "remote", "onsite+hybrid", "hybrid+remote", "onsite+remote"]
WORKPLACE_HELP = "Work type: any (default), onsite, hybrid, remote, or a mix like onsite+hybrid"

EMAILS_HELP = (
    f"Comma separated e-mail addresses (up to {MAX_EMAILS_PER_WATCH}) that also get each hourly update"
)

WATCH_PERMISSION_TEXT = "You need the **Manage Channels** permission to change a channel's job alerts."


def _bad_emails_text(bad: list[str]) -> str:
    shown = ", ".join(f"`{b[:60]}`" for b in bad[:5])
    return (
        f"These e-mail addresses were not accepted: {shown}. "
        f"Use valid addresses separated by commas, at most {MAX_EMAILS_PER_WATCH} per watch."
    )


def _emails_note(bot: "JobBot", count: int) -> str:
    noun = "address" if count == 1 else "addresses"
    text = f"E-mail: {count} {noun} will also get every hourly update (all new jobs in one e-mail)."
    if bot.emailer is None:
        text += " E-mail sending is not set up on this bot yet, so nothing is sent for now."
    return text


async def _db_guard(interaction: discord.Interaction, exc: Exception) -> None:
    log.error("database error in command: %s", exc)
    message = "The database is not reachable right now. Please try again in a few minutes."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


PERMISSION_LABELS = {"manage_channels": "Manage Channels", "manage_guild": "Manage Server"}


def has_bot_access(interaction: discord.Interaction, permission: str) -> bool:
    """True for anyone with the Discord permission, or holding the server's bot access role.

    Discord sends the member's role ids with every command, so no extra request is needed. The access
    role is read from memory."""
    perms = interaction.permissions
    if perms.administrator or getattr(perms, permission, False):
        return True
    role_id = interaction.client.store.access_role_id(interaction.guild_id)  # type: ignore[attr-defined]
    if role_id is None:
        return False
    return any(role.id == role_id for role in getattr(interaction.user, "roles", ()))


def staff_only(permission: str):
    """Command check: the Discord permission OR the server's bot access role (see /botaccess)."""

    async def predicate(interaction: discord.Interaction) -> bool:
        if has_bot_access(interaction, permission):
            return True
        raise app_commands.MissingPermissions([permission])

    return app_commands.check(predicate)


class WatchGroup(app_commands.Group):
    def __init__(self, bot: "JobBot") -> None:
        # No default_permissions: Discord would hide the commands from the bot access role. The
        # staff_only check on each command decides who may use them.
        super().__init__(
            name="watch",
            description="Set up hourly job alerts for this channel",
            guild_only=True,
        )
        self.bot = bot

    @app_commands.command(name="add", description="Post new matching jobs in this channel every hour")
    @app_commands.describe(
        role="Job title(s), e.g. 'software engineer' or 'backend engineer, sde' (comma separated)",
        yoe_min="Minimum years of experience",
        yoe_max="Maximum years of experience",
        location="Where, e.g. 'India', 'Bangalore, Hyderabad' or 'India or remote'",
        workplace=WORKPLACE_HELP,
        notify_role="Optional Discord role to ping when new jobs are posted",
        emails=EMAILS_HELP,
    )
    @staff_only("manage_channels")
    async def add(
        self,
        interaction: discord.Interaction,
        role: app_commands.Range[str, 2, 200],
        yoe_min: app_commands.Range[int, 0, 40] = 0,
        yoe_max: app_commands.Range[int, 0, 50] = 50,
        location: app_commands.Range[str, 2, 100] = "India",
        workplace: Workplace = "any",
        notify_role: Optional[discord.Role] = None,
        emails: Optional[app_commands.Range[str, 1, 1000]] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=False)
        store = self.bot.store
        if yoe_min > yoe_max:
            await interaction.followup.send(
                f"`yoe_min` ({yoe_min}) cannot be greater than `yoe_max` ({yoe_max}).", ephemeral=True
            )
            return
        query = build_query(role, yoe_min, yoe_max, location, workplace)
        if not query.roles:
            await interaction.followup.send("Please give at least one job title.", ephemeral=True)
            return
        email_list: list[str] = []
        if emails and not is_clear_request(emails):
            email_list, bad = parse_emails(emails)
            if bad:
                await interaction.followup.send(_bad_emails_text(bad), ephemeral=True)
                return
        if store.watch_count(channel_id=interaction.channel_id) >= MAX_WATCHES_PER_CHANNEL:
            await interaction.followup.send(
                f"This channel already has {MAX_WATCHES_PER_CHANNEL} watches. Remove one with `/watch remove`.",
                ephemeral=True,
            )
            return
        if store.watch_count(guild_id=interaction.guild_id) >= MAX_WATCHES_PER_GUILD:
            await interaction.followup.send(
                f"This server already has {MAX_WATCHES_PER_GUILD} watches.", ephemeral=True
            )
            return

        channel = interaction.channel
        me = interaction.guild.me if interaction.guild else None
        warnings: list[str] = []
        if channel is not None and me is not None:
            perms = channel.permissions_for(me)
            if not (perms.send_messages and perms.embed_links):
                await interaction.followup.send(
                    "I need the **Send Messages** and **Embed Links** permissions in this channel "
                    "before I can post jobs here.",
                    ephemeral=True,
                )
                return
            if notify_role and not (notify_role.mentionable or perms.mention_everyone):
                warnings.append(
                    f"{notify_role.mention} is not mentionable and I do not have **Mention Everyone**, "
                    "so it will not be pinged. Make the role mentionable to fix this."
                )
        try:
            watch = await store.add_watch(
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id,
                role=role.strip(),
                yoe_min=yoe_min,
                yoe_max=yoe_max,
                location=location.strip(),
                workplace=workplace,
                notify_role_id=notify_role.id if notify_role else None,
                created_by=interaction.user.id,
                emails=email_list,
            )
        except DatabaseError as exc:
            await _db_guard(interaction, exc)
            return
        text = (
            f"Watch **#{watch.id}** saved: `{watch.query.describe()}`.\n"
            "New jobs from the last hour are posted here every hour. "
            "Use `/jobs` to look back further."
        )
        if watch.emails:
            text += "\n" + _emails_note(self.bot, len(watch.emails))
        if warnings:
            text += "\n" + "\n".join(warnings)
        await interaction.followup.send(text, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="list", description="Show the job alerts set up in this channel")
    async def list_watches(self, interaction: discord.Interaction) -> None:
        watches = self.bot.store.watches_for_channel(interaction.channel_id)
        if not watches:
            await interaction.response.send_message(
                "No job alerts here yet. Add one with `/watch add`.", ephemeral=True
            )
            return
        lines = []
        for w in watches:
            state = "active" if w.enabled else "paused"
            ping = f" · pings <@&{w.notify_role_id}>" if w.notify_role_id else ""
            mail = f" · {len(w.emails)} e-mail{'s' if len(w.emails) != 1 else ''}" if w.emails else ""
            lines.append(f"**#{w.id}** `{w.query.describe()}` · {state}{ping}{mail}")
        await interaction.response.send_message(
            "\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @app_commands.command(
        name="edit", description="Change a job alert. Only the options you fill in are changed"
    )
    @app_commands.describe(
        watch_id="The number shown by /watch list",
        role="New job title(s), comma separated",
        yoe_min="New minimum years of experience",
        yoe_max="New maximum years of experience",
        location="New location, e.g. 'India', 'Bangalore, Hyderabad' or 'India or remote'",
        workplace=WORKPLACE_HELP,
        notify_role="Discord role to ping when new jobs are posted",
        clear_notify_role="Stop pinging any role",
        emails="E-mail addresses, comma separated. Replaces the list; 'none' removes all",
    )
    @staff_only("manage_channels")
    async def edit(
        self,
        interaction: discord.Interaction,
        watch_id: int,
        role: Optional[app_commands.Range[str, 2, 200]] = None,
        yoe_min: Optional[app_commands.Range[int, 0, 40]] = None,
        yoe_max: Optional[app_commands.Range[int, 0, 50]] = None,
        location: Optional[app_commands.Range[str, 2, 100]] = None,
        workplace: Optional[Workplace] = None,
        notify_role: Optional[discord.Role] = None,
        clear_notify_role: bool = False,
        emails: Optional[app_commands.Range[str, 1, 1000]] = None,
    ) -> None:
        store = self.bot.store
        watch = store.get_watch(watch_id)
        if watch is None or watch.guild_id != interaction.guild_id or watch.is_company_watch:
            await interaction.response.send_message(
                f"No channel watch #{watch_id} in this server. Company watches are edited with `/companywatch edit`.",
                ephemeral=True,
            )
            return
        if notify_role is not None and clear_notify_role:
            await interaction.response.send_message(
                "Use either `notify_role` or `clear_notify_role`, not both.", ephemeral=True
            )
            return

        changes: dict[str, object] = {}
        if role is not None:
            changes["role"] = role.strip()
        if yoe_min is not None:
            changes["yoe_min"] = float(yoe_min)
        if yoe_max is not None:
            changes["yoe_max"] = float(yoe_max)
        if location is not None:
            changes["location"] = location.strip()
        if workplace is not None:
            changes["workplace"] = workplace
        if notify_role is not None:
            changes["notify_role_id"] = notify_role.id
        elif clear_notify_role:
            changes["notify_role_id"] = None
        if emails is not None:
            if is_clear_request(emails):
                changes["emails"] = []
            else:
                email_list, bad = parse_emails(emails)
                if bad:
                    await interaction.response.send_message(_bad_emails_text(bad), ephemeral=True)
                    return
                changes["emails"] = email_list
        if not changes:
            await interaction.response.send_message(
                "Nothing to change: fill in at least one option.", ephemeral=True
            )
            return

        new_min = changes.get("yoe_min", watch.yoe_min)
        new_max = changes.get("yoe_max", watch.yoe_max)
        if new_min > new_max:  # type: ignore[operator]
            await interaction.response.send_message(
                f"The minimum years ({new_min:g}) cannot be greater than the maximum ({new_max:g}).",  # type: ignore[str-format]
                ephemeral=True,
            )
            return
        if any(k in changes for k in ("role", "yoe_min", "yoe_max", "location", "workplace")):
            query = build_query(
                str(changes.get("role", watch.role)), float(new_min), float(new_max),  # type: ignore[arg-type]
                str(changes.get("location", watch.location)), str(changes.get("workplace", watch.workplace)),
            )
            if not query.roles:
                await interaction.response.send_message("Please give at least one job title.", ephemeral=True)
                return

        await interaction.response.defer(ephemeral=True)
        try:
            updated = await store.update_watch(watch_id, **changes)
        except DatabaseError as exc:
            await _db_guard(interaction, exc)
            return
        if updated is None:
            await interaction.followup.send(f"Watch #{watch_id} no longer exists.", ephemeral=True)
            return

        lines = [f"Watch **#{updated.id}** updated: `{updated.query.describe()}`."]
        if "emails" in changes:
            lines.append(
                _emails_note(self.bot, len(updated.emails)) if updated.emails else "E-mail alerts are off for this watch."
            )
        if updated.notify_role_id:
            lines.append(f"Pings <@&{updated.notify_role_id}>.")
        if notify_role is not None:
            channel = interaction.guild.get_channel(updated.channel_id) if interaction.guild else None
            me = interaction.guild.me if interaction.guild else None
            if channel is not None and me is not None:
                perms = channel.permissions_for(me)
                if not (notify_role.mentionable or perms.mention_everyone):
                    lines.append(
                        f"{notify_role.mention} is not mentionable and I do not have **Mention Everyone**, "
                        "so it will not be pinged. Make the role mentionable to fix this."
                    )
        lines.append("Jobs that were already posted are not posted again.")
        await interaction.followup.send(
            "\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _change(
        self, interaction: discord.Interaction, watch_id: int, action: str
    ) -> None:
        store = self.bot.store
        watch = store.get_watch(watch_id)
        if watch is None or watch.guild_id != interaction.guild_id or watch.is_company_watch:
            await interaction.response.send_message(
                f"No channel watch #{watch_id} in this server. Company watches are managed with `/companywatch`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            if action == "remove":
                await store.remove_watch(watch_id)
                text = f"Watch #{watch_id} removed."
            elif action == "pause":
                await store.set_enabled(watch_id, False)
                text = f"Watch #{watch_id} paused."
            else:
                await store.set_enabled(watch_id, True)
                text = f"Watch #{watch_id} resumed."
        except DatabaseError as exc:
            await _db_guard(interaction, exc)
            return
        await interaction.followup.send(text, ephemeral=True)

    @app_commands.command(name="remove", description="Delete a job alert")
    @app_commands.describe(watch_id="The number shown by /watch list")
    @staff_only("manage_channels")
    async def remove(self, interaction: discord.Interaction, watch_id: int) -> None:
        await self._change(interaction, watch_id, "remove")

    @app_commands.command(name="pause", description="Stop posting for a job alert without deleting it")
    @app_commands.describe(watch_id="The number shown by /watch list")
    @staff_only("manage_channels")
    async def pause(self, interaction: discord.Interaction, watch_id: int) -> None:
        await self._change(interaction, watch_id, "pause")

    @app_commands.command(name="resume", description="Start posting again for a paused job alert")
    @app_commands.describe(watch_id="The number shown by /watch list")
    @staff_only("manage_channels")
    async def resume(self, interaction: discord.Interaction, watch_id: int) -> None:
        await self._change(interaction, watch_id, "resume")


def _since_label(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


DeliveryChoice = Literal["email", "discord", "both"]
DELIVERY_LABELS = {
    "email": "e-mail only",
    "discord": "Discord only",
    "both": "Discord and e-mail",
}
MAX_COMPANY_WATCHES_PER_GUILD = 10
COMPANIES_HELP = f"Companies, comma separated, e.g. 'Google, Stripe' (up to {MAX_COMPANIES_PER_WATCH})"
DELIVERY_HELP = "email (default), discord, or both"


def _companies_text(bad: list[str]) -> str:
    shown = ", ".join(f"`{b[:60]}`" for b in bad[:5]) or "none"
    return (
        f"These company names were not accepted: {shown}. Use 2-80 characters each, separated by commas, "
        f"at most {MAX_COMPANIES_PER_WATCH} companies."
    )


class CompanyWatchGroup(app_commands.Group):
    def __init__(self, bot: "JobBot") -> None:
        super().__init__(
            name="companywatch",
            description="Job alerts for specific companies, by e-mail and/or Discord",
            guild_only=True,
        )
        self.bot = bot

    @app_commands.command(name="add", description="Watch specific companies for matching jobs every hour")
    @app_commands.describe(
        companies=COMPANIES_HELP,
        delivery=DELIVERY_HELP,
        emails="E-mail addresses, comma separated (up to 10). Needed for email or both",
        notify_role="Discord role to ping (discord or both only)",
        notify_user="Discord user to ping (discord or both only)",
        role="Job title(s), comma separated (default: software engineer)",
        yoe_min="Minimum years of experience",
        yoe_max="Maximum years of experience",
        location="e.g. 'India' or 'India or remote'",
        workplace=WORKPLACE_HELP,
    )
    @staff_only("manage_guild")
    async def add(
        self,
        interaction: discord.Interaction,
        companies: app_commands.Range[str, 2, 600],
        delivery: DeliveryChoice = "email",
        emails: Optional[app_commands.Range[str, 1, 1000]] = None,
        notify_role: Optional[discord.Role] = None,
        notify_user: Optional[discord.User] = None,
        role: app_commands.Range[str, 2, 200] = "software engineer",
        yoe_min: app_commands.Range[int, 0, 40] = 0,
        yoe_max: app_commands.Range[int, 0, 50] = 50,
        location: app_commands.Range[str, 2, 100] = "India",
        workplace: Workplace = "any",
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        store = self.bot.store
        names, bad_names = parse_companies(companies)
        if bad_names or not names:
            await interaction.followup.send(_companies_text(bad_names), ephemeral=True)
            return
        if yoe_min > yoe_max:
            await interaction.followup.send("`yoe_min` cannot be greater than `yoe_max`.", ephemeral=True)
            return
        query = build_query(role, yoe_min, yoe_max, location, workplace)
        if not query.roles:
            await interaction.followup.send("Please give at least one job title.", ephemeral=True)
            return
        email_list: list[str] = []
        if emails and not is_clear_request(emails):
            email_list, bad_emails = parse_emails(emails)
            if bad_emails:
                await interaction.followup.send(_bad_emails_text(bad_emails), ephemeral=True)
                return
        if delivery in ("email", "both") and not email_list:
            await interaction.followup.send(
                "Add at least one e-mail address for e-mail delivery, or choose `discord`.", ephemeral=True
            )
            return
        if store.company_count(interaction.guild_id) >= MAX_COMPANY_WATCHES_PER_GUILD:
            await interaction.followup.send(
                f"This server already has {MAX_COMPANY_WATCHES_PER_GUILD} company watches. "
                "Remove one with `/companywatch remove`.",
                ephemeral=True,
            )
            return

        warnings: list[str] = []
        if delivery == "email" and (notify_role or notify_user):
            warnings.append("Mentions are only used with Discord delivery, so nobody will be pinged.")
        if delivery in ("discord", "both"):
            channel = interaction.channel
            me = interaction.guild.me if interaction.guild else None
            if channel is not None and me is not None:
                perms = channel.permissions_for(me)
                if not (perms.send_messages and perms.embed_links):
                    await interaction.followup.send(
                        "I need the **Send Messages** and **Embed Links** permissions in this channel "
                        "before I can post company jobs here.",
                        ephemeral=True,
                    )
                    return
                if notify_role and not (notify_role.mentionable or perms.mention_everyone):
                    warnings.append(
                        f"{notify_role.mention} is not mentionable and I do not have **Mention Everyone**, "
                        "so it will not be pinged."
                    )
        if delivery in ("email", "both") and self.bot.emailer is None:
            warnings.append("E-mail sending is not set up on this bot yet, so nothing is e-mailed until it is.")

        try:
            watch = await store.add_watch(
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id,
                role=role.strip(),
                yoe_min=yoe_min,
                yoe_max=yoe_max,
                location=location.strip(),
                workplace=workplace,
                notify_role_id=notify_role.id if notify_role else None,
                created_by=interaction.user.id,
                emails=email_list,
                companies=names,
                delivery=delivery,
                notify_user_id=notify_user.id if notify_user else None,
            )
        except DatabaseError as exc:
            await _db_guard(interaction, exc)
            return
        text = (
            f"Company watch **#{watch.id}** saved for {', '.join(names)}.\n"
            f"Search: `{watch.query.describe()}`\n"
            f"Delivery: {DELIVERY_LABELS[delivery]}. Matching jobs are checked every hour; "
            "nothing is sent when there are none."
        )
        if watch.delivers_by_email:
            text += "\n" + _emails_note(self.bot, len(watch.emails))
        if warnings:
            text += "\n" + "\n".join(warnings)
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="list", description="Show this server's company watches")
    async def list_watches(self, interaction: discord.Interaction) -> None:
        watches = self.bot.store.company_watches(interaction.guild_id or 0)
        if not watches:
            await interaction.response.send_message(
                "No company watches here yet. Add one with `/companywatch add`.", ephemeral=True
            )
            return
        lines = []
        for w in watches:
            parts = [
                f"**#{w.id}** {', '.join(w.companies)}",
                f"`{w.query.describe()}`",
                DELIVERY_LABELS.get(w.delivery, w.delivery),
                "active" if w.enabled else "paused",
            ]
            if w.delivers_to_discord:
                parts.append(f"posts in <#{w.channel_id}>")
            if w.notify_role_id:
                parts.append(f"pings <@&{w.notify_role_id}>")
            if w.notify_user_id:
                parts.append(f"pings <@{w.notify_user_id}>")
            if w.emails:
                parts.append(f"{len(w.emails)} e-mail address{'es' if len(w.emails) != 1 else ''}")
            lines.append(" · ".join(parts))
        await interaction.response.send_message(
            "\n".join(lines)[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @app_commands.command(name="edit", description="Change a company watch. Only the options you fill in change")
    @app_commands.describe(
        watch_id="The number shown by /companywatch list",
        companies=COMPANIES_HELP + ". Replaces the list",
        delivery=DELIVERY_HELP,
        emails="E-mail addresses, comma separated. Replaces the list; 'none' removes all",
        notify_role="Discord role to ping (discord or both only)",
        clear_notify_role="Stop pinging any role",
        notify_user="Discord user to ping (discord or both only)",
        clear_notify_user="Stop pinging any user",
        role="New job title(s), comma separated",
        yoe_min="New minimum years of experience",
        yoe_max="New maximum years of experience",
        location="New location, e.g. 'India' or 'India or remote'",
        workplace=WORKPLACE_HELP,
    )
    @staff_only("manage_guild")
    async def edit(
        self,
        interaction: discord.Interaction,
        watch_id: int,
        companies: Optional[app_commands.Range[str, 2, 600]] = None,
        delivery: Optional[DeliveryChoice] = None,
        emails: Optional[app_commands.Range[str, 1, 1000]] = None,
        notify_role: Optional[discord.Role] = None,
        clear_notify_role: bool = False,
        notify_user: Optional[discord.User] = None,
        clear_notify_user: bool = False,
        role: Optional[app_commands.Range[str, 2, 200]] = None,
        yoe_min: Optional[app_commands.Range[int, 0, 40]] = None,
        yoe_max: Optional[app_commands.Range[int, 0, 50]] = None,
        location: Optional[app_commands.Range[str, 2, 100]] = None,
        workplace: Optional[Workplace] = None,
    ) -> None:
        store = self.bot.store
        watch = store.get_watch(watch_id)
        if watch is None or watch.guild_id != interaction.guild_id or not watch.is_company_watch:
            await interaction.response.send_message(f"No company watch #{watch_id} in this server.", ephemeral=True)
            return
        if (notify_role is not None and clear_notify_role) or (notify_user is not None and clear_notify_user):
            await interaction.response.send_message(
                "Use either a new role/user or the matching `clear_` option, not both.", ephemeral=True
            )
            return

        changes: dict[str, object] = {}
        if companies is not None:
            names, bad_names = parse_companies(companies)
            if bad_names or not names:
                await interaction.response.send_message(_companies_text(bad_names), ephemeral=True)
                return
            changes["companies"] = names
        if delivery is not None:
            changes["delivery"] = delivery
        if emails is not None:
            if is_clear_request(emails):
                changes["emails"] = []
            else:
                email_list, bad_emails = parse_emails(emails)
                if bad_emails:
                    await interaction.response.send_message(_bad_emails_text(bad_emails), ephemeral=True)
                    return
                changes["emails"] = email_list
        if role is not None:
            changes["role"] = role.strip()
        if yoe_min is not None:
            changes["yoe_min"] = float(yoe_min)
        if yoe_max is not None:
            changes["yoe_max"] = float(yoe_max)
        if location is not None:
            changes["location"] = location.strip()
        if workplace is not None:
            changes["workplace"] = workplace
        if notify_role is not None:
            changes["notify_role_id"] = notify_role.id
        elif clear_notify_role:
            changes["notify_role_id"] = None
        if notify_user is not None:
            changes["notify_user_id"] = notify_user.id
        elif clear_notify_user:
            changes["notify_user_id"] = None
        if not changes:
            await interaction.response.send_message("Nothing to change: fill in at least one option.", ephemeral=True)
            return

        new_min = float(changes.get("yoe_min", watch.yoe_min))  # type: ignore[arg-type]
        new_max = float(changes.get("yoe_max", watch.yoe_max))  # type: ignore[arg-type]
        if new_min > new_max:
            await interaction.response.send_message(
                f"The minimum years ({new_min:g}) cannot be greater than the maximum ({new_max:g}).", ephemeral=True
            )
            return
        new_delivery = str(changes.get("delivery", watch.delivery))
        new_emails = list(changes.get("emails", watch.emails))  # type: ignore[arg-type]
        if new_delivery in ("email", "both") and not new_emails:
            await interaction.response.send_message(
                "E-mail delivery needs at least one address. Set `emails`, or choose `discord`.", ephemeral=True
            )
            return
        if any(k in changes for k in ("role", "yoe_min", "yoe_max", "location", "workplace")):
            query = build_query(
                str(changes.get("role", watch.role)), new_min, new_max,
                str(changes.get("location", watch.location)), str(changes.get("workplace", watch.workplace)),
            )
            if not query.roles:
                await interaction.response.send_message("Please give at least one job title.", ephemeral=True)
                return

        await interaction.response.defer(ephemeral=True)
        try:
            updated = await store.update_watch(watch_id, **changes)
        except DatabaseError as exc:
            await _db_guard(interaction, exc)
            return
        if updated is None:
            await interaction.followup.send(f"Company watch #{watch_id} no longer exists.", ephemeral=True)
            return
        lines = [
            f"Company watch **#{updated.id}** updated: {', '.join(updated.companies)}.",
            f"Search: `{updated.query.describe()}`",
            f"Delivery: {DELIVERY_LABELS.get(updated.delivery, updated.delivery)}.",
        ]
        if updated.delivers_by_email:
            lines.append(_emails_note(self.bot, len(updated.emails)))
        if updated.delivery == "email" and (updated.notify_role_id or updated.notify_user_id):
            lines.append("Mentions are only used with Discord delivery, so nobody is pinged for e-mail-only watches.")
        lines.append("Jobs that were already sent are not sent again.")
        await interaction.followup.send("\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def _change(self, interaction: discord.Interaction, watch_id: int, action: str) -> None:
        store = self.bot.store
        watch = store.get_watch(watch_id)
        if watch is None or watch.guild_id != interaction.guild_id or not watch.is_company_watch:
            await interaction.response.send_message(f"No company watch #{watch_id} in this server.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            if action == "remove":
                await store.remove_watch(watch_id)
                text = f"Company watch #{watch_id} removed."
            elif action == "pause":
                await store.set_enabled(watch_id, False)
                text = f"Company watch #{watch_id} paused."
            else:
                await store.set_enabled(watch_id, True)
                text = f"Company watch #{watch_id} resumed."
        except DatabaseError as exc:
            await _db_guard(interaction, exc)
            return
        await interaction.followup.send(text, ephemeral=True)

    @app_commands.command(name="remove", description="Delete a company watch")
    @app_commands.describe(watch_id="The number shown by /companywatch list")
    @staff_only("manage_guild")
    async def remove(self, interaction: discord.Interaction, watch_id: int) -> None:
        await self._change(interaction, watch_id, "remove")

    @app_commands.command(name="pause", description="Stop a company watch without deleting it")
    @app_commands.describe(watch_id="The number shown by /companywatch list")
    @staff_only("manage_guild")
    async def pause(self, interaction: discord.Interaction, watch_id: int) -> None:
        await self._change(interaction, watch_id, "pause")

    @app_commands.command(name="resume", description="Start a paused company watch again")
    @app_commands.describe(watch_id="The number shown by /companywatch list")
    @staff_only("manage_guild")
    async def resume(self, interaction: discord.Interaction, watch_id: int) -> None:
        await self._change(interaction, watch_id, "resume")


class BotAccessGroup(app_commands.Group):
    """Choose one role whose members may use the bot's commands. Changing it needs the real
    Manage Server permission, so role members cannot hand out access themselves."""

    def __init__(self, bot: "JobBot") -> None:
        super().__init__(
            name="botaccess",
            description="Choose a role that may use all of the job bot's commands",
            guild_only=True,
            default_permissions=discord.Permissions(manage_guild=True),
        )
        self.bot = bot

    @app_commands.command(name="set", description="Let everyone with this role use /watch, /companywatch and /botstatus")
    @app_commands.describe(role="The role to give access to")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def set_role(self, interaction: discord.Interaction, role: discord.Role) -> None:
        if role.is_default():
            await interaction.response.send_message(
                "`@everyone` cannot be the access role. Pick a specific role.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.bot.store.set_access_role(interaction.guild_id, role.id)
        except DatabaseError as exc:
            await _db_guard(interaction, exc)
            return
        await interaction.followup.send(
            f"Members with {role.mention} can now use `/watch`, `/companywatch` and `/botstatus` in any "
            "channel, whatever their other permissions.\n"
            "They still need Discord's **Use Application Commands** permission in the channel, and the bot "
            "needs **Send Messages** and **Embed Links** there to post jobs.\n"
            "Only people with **Manage Server** can change this setting.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="clear", description="Remove the access role. Only the usual permissions work again")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def clear_role(self, interaction: discord.Interaction) -> None:
        if self.bot.store.access_role_id(interaction.guild_id) is None:
            await interaction.response.send_message("No access role is set.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.bot.store.set_access_role(interaction.guild_id, None)
        except DatabaseError as exc:
            await _db_guard(interaction, exc)
            return
        await interaction.followup.send(
            "Access role removed. Only people with **Manage Channels** (`/watch`) or **Manage Server** "
            "(`/companywatch`, `/botstatus`) can use those commands now.",
            ephemeral=True,
        )

    @app_commands.command(name="show", description="Show which role has access to the job bot's commands")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def show_role(self, interaction: discord.Interaction) -> None:
        role_id = self.bot.store.access_role_id(interaction.guild_id)
        if role_id is None:
            text = "No access role is set. Use `/botaccess set` to choose one."
        else:
            role = interaction.guild.get_role(role_id) if interaction.guild else None
            if role is None:
                text = (
                    "The saved access role no longer exists in this server, so nobody has access through it. "
                    "Choose a new one with `/botaccess set`."
                )
            else:
                text = f"Access role: {role.mention}. Its members can use `/watch`, `/companywatch` and `/botstatus`."
        await interaction.response.send_message(
            text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )


def register_commands(bot: "JobBot") -> None:
    tree = bot.tree
    tree.add_command(WatchGroup(bot))
    tree.add_command(CompanyWatchGroup(bot))
    tree.add_command(BotAccessGroup(bot))

    @tree.command(name="jobs", description="Search for jobs now, e.g. what you missed while away")
    @app_commands.guild_only()
    @app_commands.describe(
        since="How far back to look: 1h, 6h, 24h, 3d, 7d (default 24h)",
        role="Job title(s). Leave empty to use this channel's watches",
        yoe_min="Minimum years of experience",
        yoe_max="Maximum years of experience",
        location="e.g. 'India', 'Bangalore' or 'India or remote'",
        workplace=WORKPLACE_HELP,
        private="Only show the results to you",
        include_undated="Also list Instahyre's current matches (it shows no posting date, so they may be older)",
    )
    @app_commands.checks.cooldown(1, 30.0, key=lambda i: (i.guild_id, i.user.id))
    async def jobs(
        interaction: discord.Interaction,
        since: str = "24h",
        role: Optional[app_commands.Range[str, 2, 200]] = None,
        yoe_min: app_commands.Range[int, 0, 40] = 0,
        yoe_max: app_commands.Range[int, 0, 50] = 50,
        location: app_commands.Range[str, 2, 100] = "India",
        workplace: Workplace = "any",
        private: bool = False,
        include_undated: bool = False,
    ) -> None:
        delta = parse_since(since)
        if delta is None or delta < MIN_SINCE or delta > MAX_SINCE:
            await interaction.response.send_message(
                "`since` must look like `30m`, `1h`, `6h`, `24h` or `3d`, between 10 minutes and 7 days.",
                ephemeral=True,
            )
            return
        if yoe_min > yoe_max:
            await interaction.response.send_message(
                "`yoe_min` cannot be greater than `yoe_max`.", ephemeral=True
            )
            return

        if role:
            queries = [build_query(role, yoe_min, yoe_max, location, workplace)]
        else:
            watches = bot.store.watches_for_channel(interaction.channel_id)
            queries = [w.query for w in watches if w.enabled] or [w.query for w in watches]
            if not queries:
                await interaction.response.send_message(
                    "This channel has no watches. Pass a `role`, or set one up with `/watch add`.",
                    ephemeral=True,
                )
                return
        await interaction.response.defer(ephemeral=private, thinking=True)

        label = _since_label(delta)
        found: dict[str, Job] = {}
        errors: dict[str, str] = {}
        async with bot.search_slots:
            for query in queries:
                jobs_found, source_errors = await bot.service.search(
                    query, delta, include_undated=include_undated
                )
                for job in jobs_found:
                    found.setdefault(job.uid, job)
                for name, err in source_errors.items():
                    errors[name] = str(err)
        results = sort_jobs(list(found.values()))
        now = utcnow()

        searched = " | ".join(q.describe() for q in queries)
        notes: list[str] = [f"Searched: `{searched[:300]}`"]
        if include_undated:
            if any(j.posted_at is None for j in results):
                notes.append(
                    "Instahyre does not show posting dates, so its results are the best current matches, "
                    "not necessarily posted within that window."
                )
        else:
            notes.append("Instahyre is left out (no posting dates). Add `include_undated:True` to include it.")
        if errors:
            notes.append("Unavailable right now: " + ", ".join(sorted(errors)) + ".")

        if not results:
            await interaction.followup.send(
                f"No jobs found in the last {label}.\n" + "\n".join(notes),
                ephemeral=private,
            )
            return

        shown = results[:MAX_RESULTS_SHOWN]
        hidden = len(results) - len(shown)
        header = f"**{len(results)} job{'s' if len(results) != 1 else ''}** in the last {label}"
        newest = next((j.posted_at for j in shown if j.posted_at), None)
        if newest:
            header += f" (newest {format_age(newest, now)})"
        if hidden:
            header += f"\nShowing the newest {len(shown)}. Narrow the search to see the rest."
        if notes:
            header += "\n" + "\n".join(notes)

        embeds = [job_embed(j) for j in shown]
        for index, group in enumerate(chunk_embeds(embeds)):
            await interaction.followup.send(
                content=header if index == 0 else None,
                embeds=group,
                ephemeral=private,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @tree.command(name="botstatus", description="Show source health and database usage")
    @app_commands.guild_only()
    @staff_only("manage_guild")
    async def botstatus(interaction: discord.Interaction) -> None:
        now = utcnow()
        lines = []
        for source in bot.service.sources:
            status = bot.store.status(source.name)
            if status.last_ok_at:
                text = f"ok {format_age(status.last_ok_at, now)}"
            else:
                text = "not run yet"
            if status.consecutive_failures:
                text += f" · {status.consecutive_failures} failed run(s): {status.last_error or 'error'}"
            lines.append(f"**{source.label}**: {text}")
        lines.append(
            f"\nWatches: {len(bot.store.enabled_watches())} active of {len(bot.store.all_watches())}"
            f" · database statements this session: {bot.store.ops}"
        )
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

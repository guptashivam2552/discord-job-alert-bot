from __future__ import annotations

import logging

import discord

from .formatting import chunk_embeds, job_embed
from .models import Job, Watch
from .store import Store

log = logging.getLogger(__name__)


class DiscordPublisher:
    """Sends hourly results to the channel a watch belongs to."""

    def __init__(self, client: discord.Client, store: Store) -> None:
        self.client = client
        self.store = store

    async def _channel(self, channel_id: int) -> discord.abc.Messageable | None:
        channel = self.client.get_channel(channel_id)
        if channel is None:
            channel = await self.client.fetch_channel(channel_id)
        return channel  # type: ignore[return-value]

    async def post_jobs(self, watch: Watch, jobs: list[Job]) -> bool:
        try:
            channel = await self._channel(watch.channel_id)
        except discord.NotFound:
            log.warning("channel %s is gone; pausing watch %s", watch.channel_id, watch.id)
            await self.store.set_enabled(watch.id, False)
            return True
        except discord.Forbidden:
            log.warning("no access to channel %s for watch %s", watch.channel_id, watch.id)
            return False
        except discord.HTTPException as exc:
            log.warning("could not load channel %s: %s", watch.channel_id, exc)
            return False
        if channel is None:
            return False

        ping = f"<@&{watch.notify_role_id}> " if watch.notify_role_id else ""
        noun = "job" if len(jobs) == 1 else "jobs"
        header = f"{ping}**{len(jobs)} new {noun}** for `{watch.query.describe()}` (watch #{watch.id})"
        mentions = discord.AllowedMentions(
            everyone=False,
            users=False,
            roles=[discord.Object(id=watch.notify_role_id)] if watch.notify_role_id else False,
        )
        embeds = [job_embed(j) for j in jobs]
        try:
            for index, group in enumerate(chunk_embeds(embeds)):
                await channel.send(
                    content=header if index == 0 else None,
                    embeds=group,
                    allowed_mentions=mentions,
                )
        except discord.Forbidden:
            log.warning("missing permission to post in channel %s", watch.channel_id)
            return False
        except discord.HTTPException as exc:
            log.warning("posting to channel %s failed: %s", watch.channel_id, exc)
            return False
        return True

    async def post_notice(self, channel_id: int, text: str) -> None:
        try:
            channel = await self._channel(channel_id)
            if channel is not None:
                await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("could not send notice to channel %s: %s", channel_id, exc)

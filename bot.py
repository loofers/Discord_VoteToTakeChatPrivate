import asyncio
import logging
import os
from collections.abc import Sequence
from contextlib import suppress
from datetime import timedelta
from urllib.parse import urlparse

import discord
from discord import app_commands

from admin import move_chat
from mover import (
    API_ERRORS,
    REQUIRED_BOT_PERMISSIONS,
    MoveRejected,
    move_to_thread,
    unchanged_messages,
    unsupported_reason,
)

RECENT_WINDOW = timedelta(minutes=5)
MAX_MESSAGES = 25
VOTE_SECONDS = 90
NO_MENTIONS = discord.AllowedMentions.none()
LOG = logging.getLogger(__name__)


def authors(messages: Sequence[discord.Message]) -> frozenset[int]:
    return frozenset(message.author.id for message in messages)


def range_problem(messages: Sequence[discord.Message], proposer_id: int) -> str | None:
    if discord.utils.utcnow() - messages[0].created_at > RECENT_WINDOW:
        return "The first message is older than five minutes. Start a new selection."
    voters = authors(messages)
    if len(voters) < 2:
        return "Choose a range with messages from at least two people."
    if proposer_id not in voters:
        return "Choose a range that includes a message you wrote."
    for index, message in enumerate(messages, start=1):
        if reason := unsupported_reason(message):
            return f"Message {index} in this range can’t be moved. {reason}"
    return None


def message_list(title: str, messages: Sequence[discord.Message], note: str = "") -> discord.Embed:
    links = [
        f"{discord.utils.format_dt(message.created_at, 'T')} · [Message {index}]({message.jump_url})"
        for index, message in enumerate(messages, start=1)
    ]
    description = "\n\n".join(part for part in (note, "\n".join(links)) if part)
    return discord.Embed(title=title, description=description)


class VoteView(discord.ui.View):
    def __init__(self, channel: discord.TextChannel, messages: Sequence[discord.Message]):
        super().__init__(timeout=None)
        self.channel = channel
        self.messages = tuple(messages)
        self.voters = authors(messages)
        self.needed = len(self.voters) // 2 + 1
        self.votes: dict[int, bool] = {}
        self.deadline = discord.utils.utcnow() + timedelta(seconds=VOTE_SECONDS)
        self.finished = asyncio.Event()
        self.tally_lock = asyncio.Lock()
        self.message: discord.Message

    @property
    def approvals(self) -> int:
        return sum(self.votes.values())

    def card(self, status: str | None = None) -> discord.Embed:
        start = discord.utils.format_dt(self.messages[0].created_at, "T")
        end = discord.utils.format_dt(self.messages[-1].created_at, "T")
        summary = (
            f"**{len(self.messages)} messages** · {start} to {end}\n"
            f"**{self.approvals}** move · **{len(self.votes) - self.approvals}** keep "
            f"· **{len(self.voters) - len(self.votes)}** unvoted\n"
            f"**{self.needed} of {len(self.voters)}** authors needed to move"
        )
        if status is None:
            deadline = discord.utils.format_dt(self.deadline, "R")
            status = (
                f"Vote closes {deadline}. Each author can cast one final vote. "
                "If it passes, every author is invited. Members with Manage Threads can also see it."
            )
        return discord.Embed(title="Take this chat private?", description=f"{summary}\n\n{status}")

    async def record(self, interaction: discord.Interaction, approving: bool) -> None:
        user_id = interaction.user.id
        recorded = False
        # Count the ballot before awaiting Discord, including the interaction acknowledgement.
        if user_id not in self.voters:
            reply = "Only authors in the selected range can vote."
        elif self.finished.is_set() or discord.utils.utcnow() >= self.deadline:
            reply = "This vote has closed."
        elif user_id in self.votes:
            reply = "You already cast your vote."
        else:
            self.votes[user_id] = approving
            remaining = len(self.voters) - len(self.votes)
            if self.approvals >= self.needed or self.approvals + remaining < self.needed:
                self.finished.set()
            recorded = True
            reply = "Vote recorded."

        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(reply, ephemeral=True)
        if recorded and not self.finished.is_set():
            async with self.tally_lock:
                if not self.finished.is_set():
                    with suppress(*API_ERRORS):
                        await self.message.edit(embed=self.card(), view=self)

    @discord.ui.button(label="Move to private thread", style=discord.ButtonStyle.primary)
    async def approve(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.record(interaction, True)

    @discord.ui.button(label="Keep here", style=discord.ButtonStyle.secondary)
    async def reject(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.record(interaction, False)

    @discord.ui.button(label="Review messages", style=discord.ButtonStyle.secondary)
    async def review(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if interaction.user.id not in self.voters:
            await interaction.response.send_message(
                "Only authors in the selected range can review this vote.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            embed=message_list("Messages in this vote", self.messages),
            allowed_mentions=NO_MENTIONS,
            ephemeral=True,
        )

    async def run(self) -> None:
        seconds_left = (self.deadline - discord.utils.utcnow()).total_seconds()
        with suppress(TimeoutError):
            await asyncio.wait_for(self.finished.wait(), timeout=seconds_left)
        self.finished.set()
        self.stop()
        passed = self.approvals >= self.needed

        # Wait for any in-flight tally edit so it cannot overwrite the final card.
        async with self.tally_lock:
            if not passed:
                with suppress(*API_ERRORS):
                    await self.message.edit(embed=self.card("Vote closed. The messages stay here."), view=None)
                return

            try:
                await self.message.edit(embed=self.card("Vote passed. Moving the messages…"), view=None)
            except API_ERRORS:
                # A removed vote post can no longer authorize a visible move.
                LOG.warning("Could not close vote %s before the move", self.message.id)
                return

        try:
            status = await move_to_thread(self.channel, self.messages, self.message.id)
        except Exception:
            LOG.exception("Unexpected failure during move for vote %s", self.message.id)
            status = "The move stopped unexpectedly. Check this channel and the private thread."
        with suppress(*API_ERRORS):
            await self.message.edit(embed=self.card(status), view=None)


class RangeEnd(discord.ui.Select):
    def __init__(self, candidates: Sequence[discord.Message]):
        options = []
        for index, message in enumerate(candidates[1:], start=1):
            preview = " ".join(message.content.split()) or "Attachment or other content"
            options.append(
                discord.SelectOption(
                    label=f"{index + 1}. {message.author.display_name}"[:100],
                    description=preview[:100],
                    value=str(index),
                )
            )
        super().__init__(placeholder="Choose the last message to include", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        draft = self.view
        assert isinstance(draft, DraftView)
        index = int(self.values[0])
        selected = draft.candidates[: index + 1]
        draft.selected = selected
        # A click on an older preview must never approve a different range.
        draft.start_vote.custom_id = f"take-private:{interaction.id}:{selected[-1].id}"
        for option in self.options:
            option.default = option.value == str(index)
        problem = range_problem(selected, draft.proposer_id)
        draft.start_vote.disabled = problem is not None
        await interaction.response.edit_message(
            embed=message_list(
                "Review the selected range",
                selected,
                problem or (
                    f"{len(authors(selected))} authors can vote on these {len(selected)} messages."
                ),
            ),
            view=draft,
            allowed_mentions=NO_MENTIONS,
        )


class DraftView(discord.ui.View):
    def __init__(
        self, channel: discord.TextChannel, proposer_id: int, candidates: Sequence[discord.Message]
    ):
        super().__init__(timeout=120)
        self.channel = channel
        self.proposer_id = proposer_id
        self.candidates = tuple(candidates)
        self.selected: tuple[discord.Message, ...] = ()
        self.add_item(RangeEnd(candidates))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.proposer_id

    @discord.ui.button(label="Start vote", style=discord.ButtonStyle.primary, disabled=True, row=1)
    async def start_vote(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        selected = self.selected
        selection_id = self.start_vote.custom_id
        await interaction.response.defer()
        if self.is_finished():
            await interaction.followup.send("This selection is closed.", ephemeral=True)
            return
        if not selected or (interaction.data or {}).get("custom_id") != selection_id:
            await interaction.followup.send(
                "Choose the last message and start the vote from its current preview.", ephemeral=True
            )
            return
        if problem := range_problem(selected, self.proposer_id):
            await interaction.followup.send(problem, ephemeral=True)
            return

        client = interaction.client
        assert isinstance(client, PrivateThreadBot)
        channel_id = self.channel.id
        if channel_id in client.active_channels:
            await interaction.followup.send("A vote or move is already underway here.", ephemeral=True)
            return
        client.active_channels.add(channel_id)
        try:
            try:
                messages = await unchanged_messages(self.channel, selected)
                if problem := range_problem(messages, self.proposer_id):
                    raise MoveRejected(problem)
                vote = VoteView(self.channel, messages)
                vote.message = await self.channel.send(embed=vote.card(), view=vote)
            except MoveRejected as error:
                await interaction.followup.send(str(error), ephemeral=True)
                return
            except API_ERRORS:
                await interaction.followup.send(
                    "I couldn’t check the selection or post the vote. Check my channel permissions.",
                    ephemeral=True,
                )
                return

            self.stop()
            with suppress(*API_ERRORS):
                await interaction.edit_original_response(
                    content=f"[Vote posted]({vote.message.jump_url})", embed=None, view=None
                )
            await vote.run()
        finally:
            client.active_channels.discard(channel_id)


@app_commands.context_menu(name="Take Chat Private")
@app_commands.guild_only()
async def propose(interaction: discord.Interaction, first: discord.Message) -> None:
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel) or channel.type != discord.ChannelType.text:
        await interaction.response.send_message(
            "Open this from a message in a server text channel.", ephemeral=True
        )
        return
    if not (interaction.permissions.view_channel and interaction.permissions.read_message_history):
        await interaction.response.send_message(
            "You need permission to read this channel’s history to select a range.", ephemeral=True
        )
        return
    missing = [
        label
        for name, label in REQUIRED_BOT_PERMISSIONS.items()
        if not getattr(interaction.app_permissions, name)
    ]
    if missing:
        await interaction.response.send_message(
            f"I need these permissions in this channel to move a chat: {', '.join(missing)}.",
            ephemeral=True,
        )
        return
    if discord.utils.utcnow() - first.created_at > RECENT_WINDOW:
        await interaction.response.send_message(
            "Choose a first message from the last five minutes.", ephemeral=True
        )
        return
    if first.author.bot or first.webhook_id is not None or first.is_system():
        await interaction.response.send_message("Choose a message written by a member.", ephemeral=True)
        return
    if reason := unsupported_reason(first):
        await interaction.response.send_message(reason, ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    candidates = [first]
    try:
        # Freeze the range at invocation, even if more messages arrive while choosing an end.
        async for message in channel.history(
            after=first,
            before=discord.Object(id=interaction.id),
            oldest_first=True,
            limit=100,
        ):
            if not (message.author.bot or message.webhook_id is not None or message.is_system()):
                candidates.append(message)
            if len(candidates) == MAX_MESSAGES:
                break
    except API_ERRORS:
        await interaction.edit_original_response(content="I couldn’t read the recent channel history.")
        return

    if len(candidates) < 2:
        await interaction.edit_original_response(content="There are no later messages in this selection.")
        return
    draft = DraftView(channel, interaction.user.id, candidates)
    await interaction.edit_original_response(
        embed=discord.Embed(
            title="Choose a range",
            description=(
                f"[First message]({first.jump_url})\n\n"
                f"Choose the last message to include. This picker shows up to {MAX_MESSAGES} member messages."
            ),
        ),
        view=draft,
    )


@app_commands.command(name="help", description="Learn how to vote or move a chat into a private thread.")
@app_commands.guild_only()
async def help_command(interaction: discord.Interaction) -> None:
    content = (
        "**Vote to move a chat**\n"
        "Right-click the first recent message → **Apps → Take Chat Private**. "
        "Choose the last message, review the range, and start the vote. "
        "A majority of the authors in the range must approve within 90 seconds.\n\n"
        "**Move a discussion as a moderator**\n"
        "With **Manage Messages** and **Manage Threads**, run **/move-chat** in the source channel. "
        "Supply two message links, select at least two participants, and confirm the preview. "
        "The reason is posted inside the private thread.\n\n"
        "**Setup**\n"
        "The bot needs these permissions in the source channel: "
        f"{', '.join(REQUIRED_BOT_PERMISSIONS.values())}. "
        "Participants need to view the channel, read its history, and send messages in threads."
    )
    privacy_url = getattr(interaction.client, "privacy_url", None)
    if privacy_url:
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Privacy policy", url=privacy_url))
        await interaction.response.send_message(content, view=view, ephemeral=True, allowed_mentions=NO_MENTIONS)
    else:
        await interaction.response.send_message(content, ephemeral=True, allowed_mentions=NO_MENTIONS)


class ServerCommandTree(app_commands.CommandTree["PrivateThreadBot"]):
    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        guild_id = self.client.guild_id
        if guild_id is None or interaction.guild_id == guild_id:
            return True
        await interaction.response.send_message(
            "This bot is configured for a different server.", ephemeral=True
        )
        return False


class PrivateThreadBot(discord.Client):
    def __init__(self, guild_id: int | None = None, privacy_url: str | None = None):
        intents = discord.Intents(guilds=True, message_content=True)
        super().__init__(intents=intents, allowed_mentions=NO_MENTIONS, max_messages=None)
        self.guild_id = guild_id
        self.privacy_url = privacy_url
        self.active_channels: set[int] = set()
        self.tree = ServerCommandTree(self)
        self.tree.add_command(propose)
        self.tree.add_command(help_command)
        self.tree.add_command(move_chat)

    async def setup_hook(self) -> None:
        if self.guild_id is None:
            registered = await self.tree.sync()
        else:
            guild = discord.Object(id=self.guild_id)
            self.tree.copy_global_to(guild=guild)
            registered = await self.tree.sync(guild=guild)
        LOG.info("Synced %d Discord command(s)", len(registered))

    async def on_ready(self) -> None:
        LOG.info("Connected as %s", self.user)


def main() -> None:
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise SystemExit("Set DISCORD_TOKEN to your Discord application’s bot token.")
    guild_id = os.environ.get("DISCORD_GUILD_ID")
    privacy_url = os.environ.get("DISCORD_PRIVACY_URL", "").strip() or None
    try:
        configured_guild = int(guild_id) if guild_id else None
    except ValueError:
        raise SystemExit("DISCORD_GUILD_ID must be a server ID.") from None
    if privacy_url:
        try:
            parsed = urlparse(privacy_url)
            valid = (
                parsed.scheme == "https"
                and parsed.hostname
                and parsed.username is None
                and parsed.password is None
                and not any(char.isspace() for char in privacy_url)
                and len(privacy_url) <= 512
            )
        except ValueError:
            valid = False
        if not valid:
            raise SystemExit("DISCORD_PRIVACY_URL must be a public HTTPS URL.")
    client = PrivateThreadBot(configured_guild, privacy_url=privacy_url)
    logging.basicConfig(level=logging.INFO)
    client.run(token, log_handler=None)


if __name__ == "__main__":
    main()

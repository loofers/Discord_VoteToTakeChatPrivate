import logging
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

import discord
from discord import app_commands

from mover import (
    API_ERRORS,
    BULK_DELETE_WINDOW,
    MAX_MODERATOR_NOTE_LENGTH,
    MAX_MOVE_MESSAGES,
    REQUIRED_BOT_PERMISSIONS,
    MoveRejected,
    move_to_thread,
    unsupported_reason,
)

if TYPE_CHECKING:
    from bot import PrivateThreadBot

LOG = logging.getLogger(__name__)
NO_MENTIONS = discord.AllowedMentions.none()
MAX_SCANNED_MESSAGES = 1_000
REVIEW_PAGE_SIZE = 20
MESSAGE_LINK = re.compile(
    r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/channels/"
    r"([0-9]{1,20})/([0-9]{1,20})/([0-9]{1,20})/?",
    re.ASCII,
)
REASONS = {
    "Off topic": "Please continue this side conversation here and keep the main channel on topic.",
    "Keep the channel focused": "This channel is reserved for its main topic. Please continue here.",
    "Give the discussion its own space": "This discussion has its own thread so everyone can follow it more easily.",
}


def moderator_allowed(permissions: discord.Permissions) -> bool:
    return (
        permissions.view_channel
        and permissions.read_message_history
        and permissions.manage_messages
        and permissions.manage_threads
    )


def parse_message_link(link: str, guild_id: int, channel_id: int) -> int:
    link = link.strip()
    if link.startswith("<") and link.endswith(">"):
        link = link[1:-1]
    match = MESSAGE_LINK.fullmatch(link)
    if not match:
        raise MoveRejected("Use Discord’s Copy Message Link for both endpoints.")
    source_guild, source_channel, message_id = map(int, match.groups())
    if (source_guild, source_channel) != (guild_id, channel_id):
        raise MoveRejected("Both message links must be from the text channel where you ran /move-chat.")
    if not 0 < message_id < 1 << 64:
        raise MoveRejected("One of the message links has an invalid message ID.")
    return message_id


def member_message(message: discord.Message) -> bool:
    return not (message.author.bot or message.webhook_id is not None or message.is_system())


def select_author_messages(
    messages: Sequence[discord.Message], author_ids: Collection[int]
) -> tuple[discord.Message, ...]:
    selected_ids = frozenset(author_ids)
    if len(selected_ids) < 2:
        raise MoveRejected("Choose at least two participants.")
    selected = tuple(m for m in messages if m.author.id in selected_ids and member_message(m))
    if {m.author.id for m in selected} != selected_ids:
        raise MoveRejected("Each selected participant must have written a message in the linked range.")
    if len(selected) > MAX_MOVE_MESSAGES:
        raise MoveRejected(f"Choose a shorter range. A move can include up to {MAX_MOVE_MESSAGES} messages.")
    for message in selected:
        if reason := unsupported_reason(message):
            raise MoveRejected(f"[A selected message]({message.jump_url}) can’t be moved. {reason}")
    return selected


async def read_range(
    channel: discord.TextChannel, first_id: int, last_id: int
) -> tuple[discord.Message, ...]:
    try:
        first = await channel.fetch_message(first_id)
        last = await channel.fetch_message(last_id)
    except discord.NotFound as exc:
        raise MoveRejected("One of the linked messages is no longer in this channel.") from exc

    posts = []
    async for message in channel.history(
        after=first, before=last, oldest_first=True, limit=MAX_SCANNED_MESSAGES + 1
    ):
        if len(posts) >= MAX_SCANNED_MESSAGES:
            raise MoveRejected("The linked range is too wide to review. Choose closer endpoints.")
        posts.append(message)
    return tuple(message for message in (first, *posts, last) if member_message(message))


@dataclass(frozen=True)
class ModeratorDraft:
    channel: discord.TextChannel
    moderator_id: int
    messages: tuple[discord.Message, ...]
    note: str
    first_url: str
    last_url: str
    active_channels: set[int]

    def picker_card(self) -> discord.Embed:
        return discord.Embed(
            title="Who should move to the private thread?",
            description=(
                f"[First message]({self.first_url}) · [Last message]({self.last_url})\n\n"
                "Choose at least two people who wrote messages in this range. "
                "Only their messages will move."
            ),
        )


class ModeratorView(discord.ui.View):
    def __init__(self, draft: ModeratorDraft):
        super().__init__(timeout=180)
        self.draft = draft

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (
            interaction.user.id == self.draft.moderator_id
            and interaction.channel_id == self.draft.channel.id
            and moderator_allowed(interaction.permissions)
        ):
            return True
        await interaction.response.send_message(
            "Only the moderator who opened this preview can continue, with Manage Messages and Manage Threads.",
            ephemeral=True,
        )
        return False


class ModeratorPicker(ModeratorView):
    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="Choose the conversation participants",
        min_values=2,
        max_values=25,
    )
    async def participants(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        if self.is_finished():
            await interaction.response.send_message("This participant picker is closed.", ephemeral=True)
            return
        try:
            selected = select_author_messages(self.draft.messages, [user.id for user in select.values])
        except MoveRejected as error:
            await interaction.response.send_message(str(error), ephemeral=True, allowed_mentions=NO_MENTIONS)
            return
        preview = ModeratorPreview(self.draft, selected)
        self.stop()
        await interaction.response.edit_message(embed=preview.card(), view=preview, allowed_mentions=NO_MENTIONS)


class ModeratorPreview(ModeratorView):
    def __init__(self, draft: ModeratorDraft, messages: tuple[discord.Message, ...]):
        super().__init__(draft)
        self.messages = messages

    def card(self) -> discord.Embed:
        people = ", ".join(f"<@{user_id}>" for user_id in dict.fromkeys(m.author.id for m in self.messages))
        first, last = self.messages[0], self.messages[-1]
        card = discord.Embed(
            title="Confirm moderator move",
            description=(
                f"**{len(self.messages)} messages** · [First selected]({first.jump_url})"
                f" · [Last selected]({last.jump_url})\n"
                f"**Participants** {people}\n\n"
                "The bot will invite these participants, verify the private copies, and remove the originals. "
                "People with Manage Threads can also access the thread."
            ),
        )
        card.add_field(name="Reason shown in the private thread", value=self.draft.note, inline=False)
        return card

    @discord.ui.button(label="Review messages", style=discord.ButtonStyle.secondary)
    async def review(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        pages = ModeratorReview(self.draft, self.messages)
        await interaction.response.send_message(
            embed=pages.card(), view=pages, ephemeral=True, allowed_mentions=NO_MENTIONS
        )

    @discord.ui.button(label="Change participants", style=discord.ButtonStyle.secondary)
    async def change_participants(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if self.is_finished():
            await interaction.response.send_message("This preview is closed.", ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(
            embed=self.draft.picker_card(), view=ModeratorPicker(self.draft), allowed_mentions=NO_MENTIONS
        )

    @discord.ui.button(label="Move and remove originals", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if self.is_finished():
            await interaction.response.send_message("This preview is closed.", ephemeral=True)
            return
        channel_id = self.draft.channel.id
        active = self.draft.active_channels
        if channel_id in active:
            await interaction.response.send_message(
                "A vote or move is already underway here. Try again when it finishes.", ephemeral=True
            )
            return

        active.add(channel_id)
        self.stop()
        try:
            await interaction.response.edit_message(content="Moving the selected messages…", embed=None, view=None)
            try:
                result = await move_to_thread(
                    self.draft.channel,
                    self.messages,
                    interaction.id,
                    moderator_id=self.draft.moderator_id,
                    moderator_note=self.draft.note,
                )
            except MoveRejected as error:
                result = str(error)
            except Exception:
                LOG.exception("Unexpected moderator move failure for interaction %s", interaction.id)
                result = "The move stopped unexpectedly. Check the source channel and destination before retrying."
            await interaction.edit_original_response(content=result, allowed_mentions=NO_MENTIONS)
        finally:
            active.discard(channel_id)


class ModeratorReview(ModeratorView):
    def __init__(self, draft: ModeratorDraft, messages: tuple[discord.Message, ...]):
        super().__init__(draft)
        self.messages = messages
        self.page = 0
        self.page_count = (len(messages) + REVIEW_PAGE_SIZE - 1) // REVIEW_PAGE_SIZE

    def card(self) -> discord.Embed:
        self.previous_page.disabled = self.page == 0
        self.next_page.disabled = self.page == self.page_count - 1
        offset = self.page * REVIEW_PAGE_SIZE
        links = [
            f"[Message {index}]({message.jump_url}) · <@{message.author.id}>"
            for index, message in enumerate(self.messages[offset:offset + REVIEW_PAGE_SIZE], offset + 1)
        ]
        return discord.Embed(
            title=f"Messages to move · {self.page + 1}/{self.page_count}", description="\n".join(links)
        )

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_page(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.page = max(0, self.page - 1)
        await interaction.response.edit_message(embed=self.card(), view=self, allowed_mentions=NO_MENTIONS)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.page = min(self.page_count - 1, self.page + 1)
        await interaction.response.edit_message(embed=self.card(), view=self, allowed_mentions=NO_MENTIONS)


@app_commands.command(name="move-chat", description="Move selected members’ messages into a private thread.")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True, manage_threads=True)
@app_commands.describe(
    first_message="Copy the link to the first message in this channel.",
    last_message="Copy the link to the last message in this channel.",
    reason="Choose a standard reason to show the participants.",
    custom_reason="Write your own reason. This overrides the preset.",
)
@app_commands.choices(reason=[app_commands.Choice(name=label, value=label) for label in REASONS])
async def move_chat(
    interaction: discord.Interaction,
    first_message: str,
    last_message: str,
    reason: app_commands.Choice[str] | None = None,
    custom_reason: app_commands.Range[str, 1, MAX_MODERATOR_NOTE_LENGTH] | None = None,
) -> None:
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel) or channel.type != discord.ChannelType.text:
        await interaction.response.send_message("Run /move-chat in the source server text channel.", ephemeral=True)
        return
    if not moderator_allowed(interaction.permissions):
        await interaction.response.send_message(
            "You need Manage Messages, Manage Threads, and access to this channel’s history.", ephemeral=True
        )
        return
    missing = [label for name, label in REQUIRED_BOT_PERMISSIONS.items() if not getattr(interaction.app_permissions, name)]
    if missing:
        await interaction.response.send_message(
            f"I need these permissions in this channel to move a chat: {', '.join(missing)}.", ephemeral=True
        )
        return

    try:
        first_id = parse_message_link(first_message, channel.guild.id, channel.id)
        last_id = parse_message_link(last_message, channel.guild.id, channel.id)
        if first_id >= last_id:
            raise MoveRejected("The first message must be older than the last one.")
        if discord.utils.utcnow() - discord.utils.snowflake_time(first_id) >= BULK_DELETE_WINDOW:
            raise MoveRejected("Choose a range from the last 14 days so Discord can remove the originals together.")
        note = custom_reason.strip() if custom_reason is not None else REASONS[reason.value if reason else "Off topic"]
        if not note:
            raise MoveRejected("Enter a reason or select one of the presets.")
    except MoveRejected as error:
        await interaction.response.send_message(str(error), ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        messages = await read_range(channel, first_id, last_id)
        if len({message.author.id for message in messages}) < 2:
            raise MoveRejected("Choose a range with messages from at least two participants.")
    except MoveRejected as error:
        await interaction.edit_original_response(content=str(error), allowed_mentions=NO_MENTIONS)
        return
    except API_ERRORS:
        await interaction.edit_original_response(content="I couldn’t read the linked range.")
        return

    client = cast("PrivateThreadBot", interaction.client)
    draft = ModeratorDraft(
        channel,
        interaction.user.id,
        messages,
        note,
        channel.get_partial_message(first_id).jump_url,
        channel.get_partial_message(last_id).jump_url,
        client.active_channels,
    )
    await interaction.edit_original_response(
        embed=draft.picker_card(), view=ModeratorPicker(draft), allowed_mentions=NO_MENTIONS
    )

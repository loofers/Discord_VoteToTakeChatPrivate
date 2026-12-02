"""Copy an approved message range into a private Discord thread before removing it."""

import logging
from collections.abc import Sequence
from datetime import timedelta

import aiohttp
import discord


log = logging.getLogger(__name__)

API_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, TimeoutError)
REQUIRED_BOT_PERMISSIONS = {
    "view_channel": "View Channel",
    "read_message_history": "Read Message History",
    "send_messages": "Send Messages",
    "manage_messages": "Manage Messages",
    "create_private_threads": "Create Private Threads",
    "send_messages_in_threads": "Send Messages in Threads",
    "manage_threads": "Manage Threads",
    "embed_links": "Embed Links",
    "attach_files": "Attach Files",
}

# Discord caps the whole upload request at 25 MiB. Leave room for the multipart body.
MAX_ATTACHMENT_BYTES = 24 * 1024 * 1024
MAX_MOVE_MESSAGES = 100
BULK_DELETE_WINDOW = timedelta(days=14)
MAX_MODERATOR_NOTE_LENGTH = 500


class MoveRejected(ValueError):
    """A reason for leaving the originals in place that is safe to show in chat."""


def unsupported_reason(message: discord.Message) -> str | None:
    if message.author.bot or message.webhook_id is not None:
        return "Bot and webhook messages stay in the channel."
    if message.pinned or message.flags.has_thread:
        return "Pinned messages and messages that start threads stay in the channel."
    if message.type not in (discord.MessageType.default, discord.MessageType.reply):
        return "This message type cannot be copied."
    if (
        message.poll is not None
        or message.stickers
        or message.flags.voice
        or getattr(message, "components", ())
        or message.flags.components_v2
        or message.message_snapshots
        or message.flags.forwarded
    ):
        return "Polls, stickers, voice messages, interactive messages and forwards stay in the channel."
    if len(message.content) > 4096 or not (message.content or message.attachments):
        return "This message has no text or attachments the bot can copy, or its text is too long."
    if sum(file.size for file in message.attachments) > MAX_ATTACHMENT_BYTES or any(
        file.size > message.guild.filesize_limit for file in message.attachments
    ):
        return "This message has more attachment data than the bot can re-upload."
    return None


def _version(message: discord.Message) -> tuple:
    return (
        message.author.id,
        message.content,
        message.edited_at,
        tuple((file.id, file.filename, file.size, file.description) for file in message.attachments),
    )


async def unchanged_messages(
    channel: discord.TextChannel, messages: Sequence[discord.Message]
) -> list[discord.Message]:
    checked = []
    for original in messages:
        try:
            current = await channel.fetch_message(original.id)
        except discord.NotFound as exc:
            raise MoveRejected("A selected message was deleted. Review the range and try again.") from exc
        if _version(current) != _version(original) or unsupported_reason(current):
            raise MoveRejected("A selected message changed. Review the range and try again.")
        checked.append(current)
    return checked


def _require_bulk_deletable(messages: Sequence[discord.Message]) -> None:
    cutoff = discord.utils.utcnow() - BULK_DELETE_WINDOW
    if any(message.created_at <= cutoff for message in messages):
        raise MoveRejected("Discord can bulk delete only messages under 14 days old. Choose a newer range.")


async def _fresh_source(channel: discord.TextChannel) -> discord.TextChannel:
    parent = await channel.guild.fetch_channel(channel.id)
    if not isinstance(parent, discord.TextChannel) or parent.type != discord.ChannelType.text:
        raise MoveRejected("The original channel is no longer a server text channel.")
    return parent


async def _require_moderator(channel: discord.TextChannel, moderator_id: int) -> None:
    try:
        moderator = await channel.guild.fetch_member(moderator_id)
    except discord.NotFound as exc:
        raise MoveRejected("The moderator is no longer in the server.") from exc
    permissions = channel.permissions_for(moderator)
    if not (
        permissions.view_channel
        and permissions.read_message_history
        and permissions.manage_messages
        and permissions.manage_threads
    ):
        raise MoveRejected("The moderator needs View Channel, Read Message History, Manage Messages and Manage Threads.")


async def _participants(channel: discord.TextChannel, messages: Sequence[discord.Message]) -> list[discord.Member]:
    members = []
    for user_id in dict.fromkeys(message.author.id for message in messages):
        try:
            member = await channel.guild.fetch_member(user_id)
        except discord.NotFound as exc:
            raise MoveRejected("A participant is no longer in the server.") from exc
        permissions = channel.permissions_for(member)
        if not (permissions.view_channel and permissions.read_message_history and permissions.send_messages_in_threads):
            raise MoveRejected("A participant no longer has permission to read and reply in the new thread.")
        members.append(member)
    return members


def _confirm_copy(copy: discord.Message, original: discord.Message, thread_id: int) -> None:
    # Discord trims surrounding whitespace from embeds on receipt.
    if (
        copy.channel.id != thread_id
        or copy.flags.suppress_embeds
        or len(copy.embeds) != 1
        or (copy.embeds[0].description or "").strip() != original.content.strip()
        or [file.size for file in copy.attachments] != [file.size for file in original.attachments]
    ):
        raise MoveRejected("Discord did not confirm a complete copy of every message.")


async def _copy_messages(
    thread: discord.Thread, messages: Sequence[discord.Message], staged: list[discord.Message]
) -> dict[int, discord.Message]:
    copies: dict[int, discord.Message] = {}
    for message in messages:
        embed = discord.Embed(description=message.content or None, timestamp=message.created_at)
        embed.set_author(name=message.author.display_name, icon_url=message.author.display_avatar.url)
        embed.set_footer(text=f"Copied message · @{message.author.name}")

        parent = copies.get(message.reference.message_id) if message.reference else None
        files = []
        try:
            for attachment in message.attachments:
                files.append(
                    await attachment.to_file(description=attachment.description, spoiler=attachment.is_spoiler())
                )
            copy = await thread.send(
                embed=embed,
                files=files,
                reference=parent,
                allowed_mentions=discord.AllowedMentions.none(),
                silent=True,
            )
        finally:
            for file in files:
                file.close()

        if copy.channel.id == thread.id:
            staged.append(copy)
        _confirm_copy(copy, message, thread.id)
        copies[message.id] = copy
    return copies


async def _discard_staged_messages(staged: Sequence[discord.Message]) -> bool:
    removed = True
    for message in reversed(staged):
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except API_ERRORS as exc:
            log.warning("Could not remove staged message %s (%s)", message.id, type(exc).__name__)
            removed = False
    return removed


def _is_private_thread(thread: discord.Thread | discord.abc.GuildChannel, parent_id: int) -> bool:
    return (
        isinstance(thread, discord.Thread)
        and thread.type == discord.ChannelType.private_thread
        and thread.invitable is False
        and thread.parent_id == parent_id
    )


async def move_to_thread(
    channel: discord.TextChannel,
    messages: Sequence[discord.Message],
    vote_id: int,
    *,
    moderator_id: int | None = None,
    moderator_note: str | None = None,
) -> str:
    if (
        not 2 <= len(messages) <= MAX_MOVE_MESSAGES
        or len({message.id for message in messages}) != len(messages)
        or any(message.channel.id != channel.id for message in messages)
        or len({message.author.id for message in messages}) < 2
    ):
        raise MoveRejected("The selected message range is invalid.")

    reason = f"Approved Take Chat Private vote {vote_id}"
    note = None
    if moderator_id is not None:
        note = (moderator_note or "").strip()
        if not 1 <= len(note) <= MAX_MODERATOR_NOTE_LENGTH:
            raise MoveRejected(f"Write a moderator note between 1 and {MAX_MODERATOR_NOTE_LENGTH} characters.")
        reason = f"Take Chat Private moderator move {vote_id} by user {moderator_id}"
    elif moderator_note is not None:
        raise MoveRejected("Only a moderator move can include a moderator note.")

    thread = None
    notice = None
    staged: list[discord.Message] = []
    destination_verified = False
    deleting = False
    try:
        _require_bulk_deletable(messages)
        channel = await _fresh_source(channel)
        if moderator_id is not None:
            await _require_moderator(channel, moderator_id)
        originals = await unchanged_messages(channel, messages)
        participants = await _participants(channel, originals)
        vote_time = discord.utils.snowflake_time(vote_id)
        thread = await channel.create_thread(
            name=f"Private conversation · {vote_time:%b %d, %H:%M} UTC",
            type=discord.ChannelType.private_thread,
            invitable=False,
            auto_archive_duration=1440,
            reason=reason,
        )
        if not _is_private_thread(thread, channel.id):
            raise MoveRejected("Discord did not confirm a private thread with restricted invitations.")

        if note is not None:
            notice = await thread.send(
                embed=discord.Embed(
                    title="Moderator notice",
                    description=f"<@{moderator_id}> asked that this conversation continue here.\n\n{note}",
                ),
                allowed_mentions=discord.AllowedMentions.none(),
                silent=True,
            )
            if notice.channel.id != thread.id:
                raise MoveRejected("Discord did not confirm the moderator notice in the new thread.")
            staged.append(notice)
        copies = await _copy_messages(thread, originals, staged)
        if moderator_id is not None:
            await _require_moderator(await _fresh_source(channel), moderator_id)
        originals = await unchanged_messages(channel, originals)
        for member in participants:
            await thread.add_user(member)

        destination = await channel.guild.fetch_channel(thread.id)
        if not _is_private_thread(destination, channel.id):
            raise MoveRejected("The thread’s privacy or invitation settings changed.")
        destination_verified = True
        for original in originals:
            try:
                copy = await thread.fetch_message(copies[original.id].id)
            except discord.NotFound as exc:
                raise MoveRejected("A copied message disappeared before the move finished.") from exc
            _confirm_copy(copy, original, thread.id)
        if notice is not None:
            try:
                saved_notice = await thread.fetch_message(notice.id)
            except discord.NotFound as exc:
                raise MoveRejected("The moderator notice disappeared before the move finished.") from exc
            if saved_notice.flags.suppress_embeds:
                raise MoveRejected("The moderator notice was hidden before the move finished.")
        channel = await _fresh_source(channel)
        if moderator_id is not None:
            await _require_moderator(channel, moderator_id)
        participants = await _participants(channel, originals)
        for member in participants:
            try:
                await thread.fetch_member(member.id)
            except discord.NotFound as exc:
                raise MoveRejected("A participant is no longer in the private thread.") from exc
        originals = await unchanged_messages(channel, originals)
        _require_bulk_deletable(originals)
        deleting = True
        await channel.delete_messages(originals, reason=reason)
    except (MoveRejected, *API_ERRORS) as exc:
        error = str(exc) if isinstance(exc, MoveRejected) else "Discord interrupted the move."
        log.warning("Move %s interrupted (%s, status=%s)", vote_id, type(exc).__name__, getattr(exc, "status", None))
        if deleting:
            return f"Discord did not confirm removal from this channel. The copies are in the [private thread]({thread.jump_url})."
        # People with Manage Threads may have posted even before invitations.
        removed = await _discard_staged_messages(staged)
        status = f"{error} The bot left the originals in place."
        if not removed:
            status += " A moderator should check the destination thread for remaining bot copies."
        if destination_verified:
            status += f" Check the [private thread]({thread.jump_url}) for any replies."
        return status

    return f"Moved {len(originals)} messages to a [private thread]({thread.jump_url})."

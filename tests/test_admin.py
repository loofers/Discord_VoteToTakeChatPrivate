from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from admin import ModeratorDraft, ModeratorPreview, move_chat, parse_message_link, select_author_messages
from bot import PrivateThreadBot
from mover import MoveRejected
from test_mover import DiscordConversation

GUILD_ID = 123456789012345678
CHANNEL_ID = 234567890123456789
MESSAGE_ID = 345678901234567890


def message_link(guild_id=GUILD_ID, channel_id=CHANNEL_ID):
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{MESSAGE_ID}"


class ModeratorRangeTests(unittest.TestCase):
    def test_message_links_must_point_to_the_current_server_text_channel(self):
        self.assertEqual(parse_message_link(message_link(), GUILD_ID, CHANNEL_ID), MESSAGE_ID)
        bad_links = (
            message_link(guild_id=GUILD_ID + 1),
            message_link(channel_id=CHANNEL_ID + 1),
            message_link().replace("discord.com", "discord.com.example.com"),
            f"https://discord.com/channels/@me/{CHANNEL_ID}/{MESSAGE_ID}",
        )
        for link in bad_links:
            with self.subTest(link=link), self.assertRaises(MoveRejected):
                parse_message_link(link, GUILD_ID, CHANNEL_ID)

    def test_selection_keeps_only_messages_from_chosen_authors_in_order(self):
        chat = DiscordConversation()
        first, last = chat.messages
        interleaved = chat.message(first.id + 10, 3, "Stay in the main channel")
        interleaved.pinned = True

        selected = select_author_messages((first, interleaved, last), {1, 2})

        self.assertEqual(selected, (first, last))

    def test_selected_member_without_a_message_cannot_join_the_move(self):
        chat = DiscordConversation()

        with self.assertRaises(MoveRejected):
            select_author_messages(chat.messages, {1, 2, 3})

    def test_two_distinct_authors_are_required(self):
        chat = DiscordConversation()

        with self.assertRaises(MoveRejected):
            select_author_messages(chat.messages, {1})


class ModeratorCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_bot_registers_help_and_restricted_moderator_command(self):
        client = PrivateThreadBot()
        self.addAsyncCleanup(client.close)

        self.assertIsNotNone(client.tree.get_command("help"))
        command = client.tree.get_command("move-chat")
        self.assertIsNotNone(command)
        self.assertTrue(command.default_permissions.manage_messages)
        self.assertTrue(command.default_permissions.manage_threads)

    async def test_lacking_manage_threads_denies_before_reading_messages(self):
        channel = Mock(
            spec=discord.TextChannel,
            id=CHANNEL_ID,
            guild=SimpleNamespace(id=GUILD_ID),
            type=discord.ChannelType.text,
        )
        interaction = SimpleNamespace(
            channel=channel,
            guild_id=GUILD_ID,
            channel_id=CHANNEL_ID,
            permissions=discord.Permissions(
                view_channel=True, read_message_history=True, manage_messages=True
            ),
            app_permissions=discord.Permissions.all(),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        )
        await move_chat.callback(interaction, first_message=message_link(), last_message=message_link())

        channel.fetch_message.assert_not_called()
        channel.history.assert_not_called()
        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

    async def test_preview_requires_confirmation_and_passes_only_reviewed_messages(self):
        chat = DiscordConversation()
        first, last = chat.messages
        unrelated = chat.message(first.id + 10, 3, "Keep this message")
        reason = "Please continue discussing the schedule here."
        client = PrivateThreadBot()
        self.addAsyncCleanup(client.close)

        async def history(*, after, before, **_):
            if after.id < unrelated.id < before.id:
                yield unrelated

        chat.channel.history.side_effect = history
        interaction = SimpleNamespace(
            id=9876,
            user=SimpleNamespace(id=60),
            channel=chat.channel,
            channel_id=chat.channel.id,
            client=client,
            permissions=discord.Permissions.all(),
            app_permissions=discord.Permissions.all(),
            response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock(), send_message=AsyncMock()),
            edit_original_response=AsyncMock(),
        )

        with patch("admin.move_to_thread", new=AsyncMock(return_value="Moved.")) as move:
            await move_chat.callback(
                interaction, first_message=first.jump_url, last_message=last.jump_url, custom_reason=reason
            )
            picker = interaction.edit_original_response.await_args.kwargs["view"]
            self.addCleanup(picker.stop)
            self.assertTrue(await picker.interaction_check(interaction))
            picker.participants._values = [first.author, last.author]
            await picker.participants.callback(interaction)

            preview = interaction.response.edit_message.await_args.kwargs["view"]
            self.addCleanup(preview.stop)
            self.assertEqual(preview.messages, (first, last))
            self.assertEqual(preview.card().fields[0].value, reason)
            move.assert_not_awaited()

            self.assertTrue(await preview.interaction_check(interaction))
            await preview.confirm.callback(interaction)
            await preview.confirm.callback(interaction)

        move.assert_awaited_once_with(
            chat.channel,
            (first, last),
            interaction.id,
            moderator_id=interaction.user.id,
            moderator_note=reason,
        )
        self.assertFalse(client.active_channels)

    async def test_preview_permissions_are_rechecked_after_the_draft_is_shown(self):
        chat = DiscordConversation()
        first, last = chat.messages
        draft = ModeratorDraft(
            chat.channel, 60, tuple(chat.messages), "Off topic", first.jump_url, last.jump_url, set()
        )
        preview = ModeratorPreview(draft, tuple(chat.messages))
        self.addCleanup(preview.stop)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=60),
            channel_id=chat.channel.id,
            permissions=discord.Permissions(view_channel=True, read_message_history=True, manage_messages=True),
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        self.assertFalse(await preview.interaction_check(interaction))
        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

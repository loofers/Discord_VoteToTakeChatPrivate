from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import discord

from mover import MoveRejected, move_to_thread, unchanged_messages


def http_error(status=500):
    response = SimpleNamespace(status=status, reason="Test error")
    return discord.HTTPException(response, "Test error")


class DiscordConversation:
    """Signed-in Discord boundaries, with real discord.py message payloads."""

    def __init__(self):
        self.events = []
        self.guild = Mock(spec=discord.Guild, id=222, filesize_limit=10 * 1024 * 1024)
        self.guild.get_member.return_value = None
        self.channel = Mock(spec=discord.TextChannel, id=111, guild=self.guild, type=discord.ChannelType.text)
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.state = SimpleNamespace(http=SimpleNamespace(get_from_cdn=AsyncMock(return_value=b"photo")))
        self.state.store_user = lambda payload, **_: discord.User(state=self.state, data=payload)
        self.guild.fetch_member = AsyncMock(side_effect=lambda member_id: SimpleNamespace(id=member_id))
        self.thread = Mock(
            spec=discord.Thread,
            id=444,
            guild=self.guild,
            type=discord.ChannelType.private_thread,
            parent_id=self.channel.id,
            invitable=False,
            jump_url="https://discord.com/channels/222/444",
        )
        self.guild.fetch_channel = AsyncMock(side_effect={111: self.channel, 444: self.thread}.__getitem__)
        self.channel.create_thread = AsyncMock(return_value=self.thread)
        self.channel.fetch_message = AsyncMock(side_effect=self.fetch_message)
        self.channel.delete_messages = AsyncMock(side_effect=self.delete_messages)
        self.thread.send = AsyncMock(side_effect=self.send)
        self.copies = {}
        self.thread.fetch_message = AsyncMock(side_effect=self.copies.__getitem__)
        self.members = set()
        self.thread.add_user = AsyncMock(side_effect=self.add_user)
        self.thread.fetch_member = AsyncMock(side_effect=self.fetch_thread_member)
        self.thread.delete = AsyncMock()
        now = discord.utils.utcnow()
        first = discord.utils.time_snowflake(now - timedelta(seconds=15))
        last = discord.utils.time_snowflake(now - timedelta(seconds=10))
        self.messages = [
            self.message(first, 1, "What about the <@2> schedule?", attachment=True),
            self.message(last, 2, "Tuesday works.", reply_to=first),
        ]
        self.originals = {message.id: message for message in self.messages}

    def message(self, message_id, author_id, content, *, attachment=False, reply_to=None):
        payload = {
            "id": str(message_id),
            "type": discord.MessageType.reply.value if reply_to else discord.MessageType.default.value,
            "content": content,
            "author": {"id": str(author_id), "username": f"member-{author_id}", "discriminator": "0", "avatar": None},
        }
        if reply_to is not None:
            payload["message_reference"] = {
                "message_id": str(reply_to),
                "channel_id": str(self.channel.id),
                "guild_id": str(self.guild.id),
            }
        if attachment:
            payload["attachments"] = [
                {
                    "id": str(message_id + 1),
                    "filename": "SPOILER_photo.png",
                    "size": 5,
                    "url": "https://cdn.discordapp.com/example.png",
                    "proxy_url": "https://media.discordapp.net/example.png",
                }
            ]
        return discord.Message(state=self.state, channel=self.channel, data=payload)

    async def fetch_message(self, message_id):
        self.events.append(("read", message_id))
        return self.originals[message_id]

    async def send(self, **kwargs):
        kind = "copy" if "files" in kwargs else "notice"
        self.events.append((kind, kwargs["embed"].description))
        files = kwargs.get("files", [])
        attachments = [SimpleNamespace(filename=file.filename, size=len(file.fp.getvalue())) for file in files]
        copy = SimpleNamespace(
            id=1_000 + len(self.events),
            channel=self.thread,
            attachments=attachments,
            embeds=[kwargs["embed"]],
            flags=discord.MessageFlags(),
        )
        copy.delete = AsyncMock(side_effect=lambda: self.copies.pop(copy.id, None))
        self.copies[copy.id] = copy
        return copy

    async def add_user(self, member):
        self.events.append(("invite", member.id))
        self.members.add(member.id)

    async def fetch_thread_member(self, member_id):
        self.events.append(("verify", member_id))
        if member_id not in self.members:
            response = SimpleNamespace(status=404, reason="Not Found")
            raise discord.NotFound(response, "Unknown Member")
        return SimpleNamespace(id=member_id)

    async def delete_messages(self, messages, **_):
        self.events.append(("delete", tuple(message.id for message in messages)))


class MoveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat = DiscordConversation()

    async def move(self):
        return await move_to_thread(self.chat.channel, self.chat.messages, vote_id=9876)

    async def test_copy_and_invite_entire_electorate_before_deleting_exact_range(self):
        result = await self.move()

        expected_ids = tuple(message.id for message in self.chat.messages)
        source_reads = [("read", message_id) for message_id in expected_ids]
        copy_positions = [index for index, (action, _) in enumerate(self.chat.events) if action == "copy"]
        invite_positions = [index for index, (action, _) in enumerate(self.chat.events) if action == "invite"]
        self.assertEqual(len(copy_positions), 2)
        self.assertLess(max(copy_positions), min(invite_positions))
        self.assertEqual({self.chat.events[index][1] for index in invite_positions}, {1, 2})
        self.assertEqual(
            self.chat.events[max(copy_positions) + 1:min(invite_positions)],
            source_reads,
        )
        self.assertEqual(
            self.chat.events[max(invite_positions) + 1:-1],
            [("verify", 1), ("verify", 2), *source_reads],
        )
        self.assertEqual(self.chat.events[-1], ("delete", expected_ids))
        self.assertIn(self.chat.thread.jump_url, result)


        private_thread = self.chat.channel.create_thread.await_args.kwargs
        self.assertEqual(private_thread["type"], discord.ChannelType.private_thread)
        self.assertIs(private_thread["invitable"], False)

        first_copy = self.chat.thread.send.await_args_list[0].kwargs
        self.assertIn("member-1", first_copy["embed"].author.name)
        self.assertEqual(first_copy["allowed_mentions"].to_dict()["parse"], [])
        self.assertEqual(first_copy["files"][0].filename, "SPOILER_photo.png")
        second_copy = self.chat.thread.send.await_args_list[1].kwargs
        self.assertIs(second_copy["reference"].channel, self.chat.thread)

    async def test_changed_original_rejected_without_creating_a_thread(self):
        original = self.chat.messages[0]
        self.chat.originals[original.id] = self.chat.message(original.id, original.author.id, "Changed.")

        with self.assertRaises(MoveRejected):
            await unchanged_messages(self.chat.channel, self.chat.messages)
        self.chat.channel.create_thread.assert_not_awaited()
        self.chat.channel.delete_messages.assert_not_awaited()

    async def test_edit_during_copy_clears_staged_copies_before_any_invite(self):
        async def copy_and_edit(**kwargs):
            receipt = await self.chat.send(**kwargs)
            last = self.chat.messages[-1]
            self.chat.originals[last.id] = self.chat.message(last.id, last.author.id, "Edited while moving.")
            return receipt

        self.chat.thread.send.side_effect = copy_and_edit
        with self.assertLogs("mover", level="WARNING"):
            await self.move()

        self.chat.thread.add_user.assert_not_awaited()
        self.chat.channel.delete_messages.assert_not_awaited()
        self.assertFalse(self.chat.copies)

    async def test_edit_after_invite_removes_copies_and_preserves_participant_reply(self):
        reply = SimpleNamespace(id=2000, delete=AsyncMock())

        async def invite_and_edit(member):
            await self.chat.add_user(member)
            self.chat.copies[reply.id] = reply
            last = self.chat.messages[-1]
            self.chat.originals[last.id] = self.chat.message(last.id, last.author.id, "Edited while moving.")

        self.chat.thread.add_user.side_effect = invite_and_edit
        with self.assertLogs("mover", level="WARNING"):
            result = await self.move()

        self.chat.channel.delete_messages.assert_not_awaited()
        self.chat.thread.delete.assert_not_awaited()
        self.assertEqual(self.chat.copies, {reply.id: reply})
        reply.delete.assert_not_awaited()
        self.assertIn(self.chat.thread.jump_url, result)

    async def test_participant_leaves_thread_after_invites(self):
        async def invite_and_leave(member):
            await self.chat.add_user(member)
            if member.id == 2:
                self.chat.members.discard(1)

        self.chat.thread.add_user.side_effect = invite_and_leave
        with self.assertLogs("mover", level="WARNING"):
            result = await self.move()

        self.chat.channel.delete_messages.assert_not_awaited()
        self.assertFalse(self.chat.copies)
        self.assertIn("A participant is no longer in the private thread", result)

    async def test_participant_loses_channel_access_after_invites(self):
        def permissions_for(member):
            if member.id == 1 and ("invite", 2) in self.chat.events:
                return discord.Permissions.none()
            return discord.Permissions.all()

        self.chat.channel.permissions_for.side_effect = permissions_for
        with self.assertLogs("mover", level="WARNING"):
            result = await self.move()

        self.chat.channel.delete_messages.assert_not_awaited()
        self.assertFalse(self.chat.copies)
        self.assertIn("A participant no longer has permission", result)

    async def test_copy_error_keeps_originals_and_does_not_invite_anyone(self):
        self.chat.thread.send.side_effect = http_error()
        with self.assertLogs("mover", level="WARNING"):
            await self.move()

        self.chat.thread.send.assert_awaited_once()
        self.chat.thread.add_user.assert_not_awaited()
        self.chat.channel.delete_messages.assert_not_awaited()

    async def test_copy_receipt_missing_attachment_keeps_originals(self):
        async def partial_copy(**kwargs):
            receipt = await self.chat.send(**kwargs)
            receipt.attachments = []
            return receipt

        self.chat.thread.send.side_effect = partial_copy
        with self.assertLogs("mover", level="WARNING"):
            await self.move()

        self.chat.thread.send.assert_awaited_once()
        self.chat.thread.add_user.assert_not_awaited()
        self.chat.channel.delete_messages.assert_not_awaited()

    async def test_invite_error_keeps_originals(self):
        self.chat.thread.add_user.side_effect = http_error(403)
        with self.assertLogs("mover", level="WARNING"):
            await self.move()

        self.chat.thread.add_user.assert_awaited_once()
        self.chat.channel.delete_messages.assert_not_awaited()
        self.assertFalse(self.chat.copies)

    async def test_staging_cleanup_keeps_going_after_one_delete_fails(self):
        async def send(**kwargs):
            receipt = await self.chat.send(**kwargs)
            if len(self.chat.copies) == 2:
                receipt.delete.side_effect = http_error(403)
            return receipt

        self.chat.thread.send.side_effect = send
        self.chat.thread.add_user.side_effect = http_error(403)
        with self.assertLogs("mover", level="WARNING"):
            result = await self.move()

        self.chat.channel.delete_messages.assert_not_awaited()
        self.assertEqual(len(self.chat.copies), 1)
        self.assertIn("check the destination thread for remaining bot copies", result)

    async def test_copy_deleted_during_move_keeps_originals(self):
        response = SimpleNamespace(status=404, reason="Not Found")
        self.chat.thread.fetch_message.side_effect = discord.NotFound(response, "Unknown Message")
        with self.assertLogs("mover", level="WARNING"):
            result = await self.move()

        self.chat.channel.delete_messages.assert_not_awaited()
        self.chat.thread.delete.assert_not_awaited()
        self.assertIn("A copied message disappeared", result)

    async def test_changed_destination_privacy_keeps_originals(self):
        async def invite_and_change_privacy(member):
            await self.chat.add_user(member)
            self.chat.thread.invitable = True

        self.chat.thread.add_user.side_effect = invite_and_change_privacy
        with self.assertLogs("mover", level="WARNING"):
            await self.move()

        self.chat.channel.delete_messages.assert_not_awaited()
        self.chat.thread.delete.assert_not_awaited()

    async def test_uncertain_deletion_preserves_private_copies(self):
        self.chat.channel.delete_messages.side_effect = http_error()
        with self.assertLogs("mover", level="WARNING"):
            result = await self.move()

        self.chat.channel.delete_messages.assert_awaited_once()
        self.chat.thread.delete.assert_not_awaited()
        self.assertEqual(len(self.chat.copies), len(self.chat.messages))
        self.assertIn(self.chat.thread.jump_url, result)


class ModeratorMoveTests(unittest.IsolatedAsyncioTestCase):
    moderator_id = 60
    note = "Please continue this discussion here. @everyone <@2>"

    def setUp(self):
        self.chat = DiscordConversation()

    async def move(self):
        return await move_to_thread(
            self.chat.channel,
            self.chat.messages,
            vote_id=9876,
            moderator_id=self.moderator_id,
            moderator_note=self.note,
        )

    async def test_reason_is_private_and_only_authors_are_invited(self):
        result = await self.move()

        actions = [event[0] for event in self.chat.events]
        self.assertLess(actions.index("notice"), actions.index("invite"))
        self.assertLess(actions.index("invite"), actions.index("delete"))
        self.assertEqual([payload for action, payload in self.chat.events if action == "invite"], [1, 2])
        self.chat.channel.send.assert_not_called()
        self.assertNotIn(self.note, result)
        self.assertNotIn(self.note, self.chat.channel.delete_messages.await_args.kwargs["reason"])
        self.assertIn(self.chat.thread.jump_url, result)

        notice = next(call.kwargs for call in self.chat.thread.send.await_args_list if "files" not in call.kwargs)
        self.assertIn(self.note, notice["embed"].description)
        self.assertIn(str(self.moderator_id), notice["embed"].description)
        self.assertEqual(notice["allowed_mentions"].to_dict()["parse"], [])

    async def test_reason_post_failure_stops_the_move_before_invitations_or_deletion(self):
        async def send(**kwargs):
            if "files" not in kwargs:
                raise http_error(403)
            return await self.chat.send(**kwargs)

        self.chat.thread.send.side_effect = send
        with self.assertLogs("mover", level="WARNING"):
            await self.move()

        self.chat.thread.add_user.assert_not_awaited()
        self.chat.channel.delete_messages.assert_not_awaited()

    async def test_moderator_permissions_revoked_after_invites_keeps_originals(self):
        def permissions_for(member):
            if member.id == self.moderator_id and ("invite", 2) in self.chat.events:
                return discord.Permissions(view_channel=True, read_message_history=True, manage_messages=True)
            return discord.Permissions.all()

        self.chat.channel.permissions_for.side_effect = permissions_for
        with self.assertLogs("mover", level="WARNING"):
            await self.move()

        self.chat.channel.create_thread.assert_awaited_once()
        self.chat.channel.delete_messages.assert_not_awaited()
        self.chat.thread.delete.assert_not_awaited()
        self.assertFalse(self.chat.copies)

    async def test_expired_message_prevents_any_copy(self):
        created_at = discord.utils.utcnow() - timedelta(days=14, minutes=1)
        old = self.chat.message(discord.utils.time_snowflake(created_at), 1, "Old message")
        self.chat.messages[0] = old
        self.chat.originals[old.id] = old
        with self.assertLogs("mover", level="WARNING"):
            await self.move()

        self.chat.channel.create_thread.assert_not_awaited()
        self.chat.channel.delete_messages.assert_not_awaited()

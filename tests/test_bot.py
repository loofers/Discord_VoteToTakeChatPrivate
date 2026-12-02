import asyncio
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot import PrivateThreadBot, RangeEnd, VoteView, propose


class VoteTests(unittest.IsolatedAsyncioTestCase):
    def make_vote(self, *authors):
        now = discord.utils.utcnow()
        channel = SimpleNamespace(id=111, guild=SimpleNamespace(id=222), mention="<#111>")
        messages = [
            SimpleNamespace(
                author=SimpleNamespace(id=author_id, display_name=f"Member {author_id}"),
                created_at=now - timedelta(seconds=len(authors) - index),
                id=10_000 + index,
                jump_url=f"https://discord.com/channels/222/111/{10_000 + index}",
            )
            for index, author_id in enumerate(authors)
        ]
        vote = VoteView(channel, messages)
        vote.message = SimpleNamespace(id=333, edit=AsyncMock())
        self.addCleanup(vote.stop)
        return vote, messages

    async def cast(self, vote, author_id, approving):
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=author_id),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await vote.record(interaction, approving)

    async def test_only_selected_authors_get_one_vote_each(self):
        vote, messages = self.make_vote(1, 1, 2, 3, 3)
        self.assertEqual(vote.voters, {1, 2, 3})

        await asyncio.gather(
            self.cast(vote, 1, True),
            self.cast(vote, 1, True),
            self.cast(vote, 99, True),
        )
        self.assertEqual(vote.votes, {1: True})
        self.assertFalse(vote.finished.is_set())

        await self.cast(vote, 2, True)
        self.assertTrue(vote.finished.is_set())
        await self.cast(vote, 3, False)
        self.assertEqual(vote.votes, {1: True, 2: True})

        with patch("bot.move_to_thread", new=AsyncMock(return_value="Moved.")) as move:
            await vote.run()
        move.assert_awaited_once()
        called_channel, called_messages, vote_id = move.await_args.args
        self.assertIs(called_channel, vote.channel)
        self.assertEqual(tuple(called_messages), tuple(messages))
        self.assertEqual(vote_id, vote.message.id)

    async def test_half_the_eligible_authors_is_a_tie(self):
        vote, _ = self.make_vote(1, 2, 3, 4)
        await self.cast(vote, 1, True)
        await self.cast(vote, 2, True)
        self.assertFalse(vote.finished.is_set())

        await self.cast(vote, 3, False)
        await self.cast(vote, 4, False)
        self.assertTrue(vote.finished.is_set())
        with patch("bot.move_to_thread", new=AsyncMock()) as move:
            await vote.run()
        move.assert_not_awaited()

    async def test_abstentions_do_not_lower_threshold_or_allow_late_votes(self):
        vote, _ = self.make_vote(1, 2, 3)
        await self.cast(vote, 1, True)
        self.assertFalse(vote.finished.is_set())

        vote.deadline = discord.utils.utcnow() - timedelta(seconds=1)
        await self.cast(vote, 2, True)
        self.assertEqual(vote.votes, {1: True})
        with patch("bot.move_to_thread", new=AsyncMock()) as move:
            await vote.run()
        move.assert_not_awaited()

    async def test_slow_tally_edit_does_not_block_deciding_vote(self):
        vote, _ = self.make_vote(1, 2, 3)
        tally_started = asyncio.Event()
        release_tally = asyncio.Event()

        async def edit(**kwargs):
            if kwargs.get("view") is vote:
                tally_started.set()
                await release_tally.wait()

        vote.message.edit.side_effect = edit
        with patch("bot.move_to_thread", new=AsyncMock(return_value="Moved.")) as move:
            first = asyncio.create_task(self.cast(vote, 1, True))
            run = asyncio.create_task(vote.run())
            try:
                await asyncio.wait_for(tally_started.wait(), timeout=1)
                await asyncio.wait_for(self.cast(vote, 2, True), timeout=1)
                self.assertTrue(vote.finished.is_set())
                self.assertEqual(vote.votes, {1: True, 2: True})
            finally:
                release_tally.set()
                vote.finished.set()
                await asyncio.gather(first, run)

        move.assert_awaited_once()
        self.assertIsNone(vote.message.edit.await_args.kwargs["view"])

    async def test_approved_vote_does_not_run_if_vote_post_disappears(self):
        vote, _ = self.make_vote(1, 2)
        await self.cast(vote, 1, True)
        await self.cast(vote, 2, True)
        response = SimpleNamespace(status=404, reason="Not Found")
        vote.message.edit.side_effect = discord.NotFound(response, "Unknown Message")

        with self.assertLogs("bot", level="WARNING"), patch("bot.move_to_thread", new=AsyncMock()) as move:
            await vote.run()
        move.assert_not_awaited()


class ServerRestrictionTests(unittest.IsolatedAsyncioTestCase):
    async def test_other_server_cannot_dispatch_registered_commands(self):
        client = PrivateThreadBot(guild_id=222)
        self.addAsyncCleanup(client.close)
        for name, command_type in (("move-chat", 1), ("Take Chat Private", 3)):
            with self.subTest(command=name):
                interaction = SimpleNamespace(
                    guild_id=777,
                    data={"name": name, "type": command_type},
                    response=SimpleNamespace(send_message=AsyncMock()),
                )
                await client.tree._call(interaction)

                self.assertTrue(interaction.command_failed)
                interaction.response.send_message.assert_awaited_once()
                self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

        self.assertTrue(await client.tree.interaction_check(SimpleNamespace(guild_id=222)))


class RangeTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_freezes_the_chosen_range_and_its_authors(self):
        now = discord.utils.utcnow()
        guild = SimpleNamespace(id=222, me=object(), filesize_limit=10 * 1024 * 1024)
        channel = Mock(spec=discord.TextChannel, id=111, guild=guild, type=discord.ChannelType.text)
        channel.permissions_for.return_value = discord.Permissions.all()

        def message(seconds, author, *, bot=False):
            created_at = now + timedelta(seconds=seconds)
            message_id = discord.utils.time_snowflake(created_at)
            return SimpleNamespace(
                id=message_id,
                author=SimpleNamespace(id=author, display_name=f"Member {author}", bot=bot),
                content=f"A message from {author}",
                created_at=created_at,
                jump_url=f"https://discord.com/channels/222/111/{message_id}",
                channel=channel,
                guild=guild,
                webhook_id=None,
                flags=discord.MessageFlags(),
                type=discord.MessageType.default,
                pinned=False,
                poll=None,
                stickers=[],
                attachments=[],
                message_snapshots=[],
                edited_at=None,
                is_system=lambda: False,
            )

        old = message(-60, 88)
        first = message(-50, 1)
        bot_post = message(-40, 90, bot=True)
        middle = message(-30, 2)
        last = message(-20, 1)
        after_selection = message(-10, 99)
        after_invocation = message(1, 100)
        history = [old, first, bot_post, middle, last, after_selection, after_invocation]

        async def recent_history(*, after, before, **_):
            for post in history:
                if after.id < post.id < before.id:
                    yield post

        channel.history.side_effect = recent_history
        originals = {post.id: post for post in history}
        channel.fetch_message = AsyncMock(side_effect=originals.__getitem__)
        channel.send = AsyncMock(return_value=SimpleNamespace(id=333, jump_url="https://discord.com/channels/222/111/333"))
        client = PrivateThreadBot()
        self.addAsyncCleanup(client.close)
        interaction = SimpleNamespace(
            id=discord.utils.time_snowflake(now),
            user=SimpleNamespace(id=2),
            channel=channel,
            client=client,
            app_permissions=discord.Permissions.all(),
            permissions=discord.Permissions.all(),
            data={},
            response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            edit_original_response=AsyncMock(),
        )

        await propose.callback(interaction, first)
        draft = interaction.edit_original_response.await_args.kwargs["view"]
        self.addCleanup(draft.stop)
        selector = next(item for item in draft.children if isinstance(item, RangeEnd))
        self.assertEqual([post.id for post in draft.candidates], [first.id, middle.id, last.id, after_selection.id])
        selector._values = ["3"]
        await selector.callback(interaction)
        stale_start = draft.start_vote.custom_id
        selector._values = ["2"]
        await selector.callback(interaction)
        self.assertFalse(draft.start_vote.disabled)

        interaction.data = {"custom_id": stale_start}
        await draft.start_vote.callback(interaction)
        channel.send.assert_not_awaited()

        interaction.data = {"custom_id": draft.start_vote.custom_id}
        with patch.object(VoteView, "run", new=AsyncMock()) as run:
            await draft.start_vote.callback(interaction)
        run.assert_awaited_once()
        vote = channel.send.await_args.kwargs["view"]
        self.addCleanup(vote.stop)
        self.assertEqual(vote.messages, (first, middle, last))
        self.assertEqual(vote.voters, {1, 2})
        self.assertFalse(client.active_channels)

    async def test_range_picker_cannot_read_history_for_a_member_without_permission(self):
        channel = Mock(spec=discord.TextChannel, type=discord.ChannelType.text)
        interaction = SimpleNamespace(
            channel=channel,
            app_permissions=discord.Permissions.all(),
            permissions=discord.Permissions(view_channel=True),
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        await propose.callback(interaction, first=Mock(spec=discord.Message))

        channel.history.assert_not_called()
        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

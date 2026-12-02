<img src="assets/icon.svg" width="64" height="64" alt="">

# Discord chatbot chat-thread content mover

Move a recent conversation out of a busy Discord channel when a majority of its participants agree. The bot creates a private thread under the same channel so the conversation can continue there.

## Take a chat private

1. Right-click the first message in a server text channel and choose **Apps → Take Chat Private**. On mobile, press and hold the message to open its menu.
2. Choose the last message and review the proposal. It covers every member message between the two endpoints, including both endpoints, up to 25 messages from the last five minutes. It needs at least two different authors, including you. Bot, webhook, and Discord system messages stay in the channel.
3. Start the vote. Each author in the selected range can cast one final vote, including the person who proposed it. The proposal stays open for up to 90 seconds. For example, if three people wrote messages in the range, two must vote to move it. A tie or insufficient turnout leaves the messages in place.
4. If the vote passes, follow the link in the result. The bot copies the selected messages, adds their authors to the private thread, and removes the originals after checking that the move is ready. Messages posted after the selected range stay in the original channel.

## Discord setup

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications). On its **Bot** page, enable **Message Content Intent** and obtain the bot token. Discord has separate intent approval requirements for verified apps. [Discord bot setup guide](https://docs.discord.com/developers/quick-start/getting-started) · [Message Content Intent](https://docs.discord.com/developers/events/gateway#message-content-intent)
2. Under **Installation**, enable **Guild Install**, add the `bot` and `applications.commands` scopes, and use the install link to add the app to your server.
3. In the text channels where the bot should operate, grant its role **View Channel**, **Read Message History**, **Send Messages**, **Embed Links**, **Attach Files**, **Manage Messages**, **Create Private Threads**, **Send Messages in Threads**, and **Manage Threads**. Give participants permission to view the parent channel, read its history, and send messages in threads. Start with a test channel and use channel overrides to limit where the bot can move messages. [Discord thread permissions](https://docs.discord.com/developers/topics/threads#permissions)

Run with Python 3.11 or newer. Keep the bot token in your host's secret store or supply it in the shell without saving it to command history.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
read -rsp 'Discord bot token: ' DISCORD_TOKEN
export DISCORD_TOKEN
printf '\n'
python bot.py
```

For testing in one server, set `DISCORD_GUILD_ID` to that server's ID before starting. The command then syncs immediately to that server. Leave the variable unset for global command registration. [Discord application command registration](https://docs.discord.com/developers/interactions/application-commands#registering-a-command)

## What moves

- The bot posts copies with the original author and timestamp, text, attachments, and links between replies within the range. Discord gives copies new message IDs. Original reactions, external reply links, and generated link previews stay out of the copy.
- Choose a shorter range if it includes a pin, a message that starts a thread, a poll, a sticker, a voice message, a forward, an interactive message, or attachments too large to repost. If a selected message changes or a copy or invitation fails, the bot leaves the originals in place. Once invitations begin, the bot keeps the destination so any new replies are preserved, even if Discord cannot confirm source deletion.
- Invited authors can see the private thread, as can moderators with **Manage Threads**. Discord's parent channel permissions still apply, and non-moderators cannot invite more people. [Discord private thread rules](https://docs.discord.com/developers/topics/threads#permissions)
- Discord provides separate copy and delete operations. An edit in the brief interval after the final check and before deletion can escape detection. Run one instance per bot token. Votes are kept in memory and expire if the process restarts.

## Verify locally

```bash
python -m unittest discover -s tests -v
```

The automated tests mock Discord. For a live test, use three participating accounts and one spectator without **Manage Threads**. Start a vote on a short exchange, post another message after the range, and check that the spectator cannot vote. Cast two votes to move and check that only the selected originals disappear, the later message stays, all three authors can enter the thread, and the spectator cannot. Try again with too few approvals and verify that the exchange remains in the channel.

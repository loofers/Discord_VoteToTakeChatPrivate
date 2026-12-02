# Take Chat Private on Top.gg

## Listing fields

| Field | Value |
| --- | --- |
| Application ID | Copy from your app’s **General Information** in the Discord Developer Portal. |
| Bot name | Take Chat Private |
| Prefix | `/` |
| Categories | Moderation and Utility, if offered by the form |
| Language | English |
| Invite URL | Your app’s **Guild Install** link with the `bot` and `applications.commands` scopes. |
| Support URL | A permanent invite to the public support server, if you have one. |
| Socials or website | The public source repository and its setup guide. |

### Short description

Move side conversations into private threads by participant vote or moderator action, with a reason shared in the thread.

### Long description

Replace `SOURCE_URL` and `PRIVACY_URL` before pasting the Markdown below.

```markdown
Run `/help` in your server for setup and commands.

**Let the conversation vote.** Right-click the first message, choose **Apps → Take Chat Private**, and select the last message. The authors vote on whether to move their exchange. A majority of all eligible authors can move it into a private thread.

**Move an off-topic chat as a moderator.** Run `/move-chat` with the first and last message links. Select the authors, choose a preset or write a custom reason, and confirm the preview. Only the selected authors' messages in that range move. They can continue in the new thread and read the moderation reason there.

The bot checks the copies and thread access before removing the selected originals. Invited authors and members with **Manage Threads** can see the private thread.

Start in one server text channel. Give the bot **Manage Messages** to remove the approved originals and **Manage Threads** to clean up a staging thread if a move stops before invitations. The [setup guide](SOURCE_URL) lists the standard permissions for reading, replying, and creating private threads. Moderators who run `/move-chat` also need **Manage Messages** and **Manage Threads** in the source channel.

[Source code and setup](SOURCE_URL) · [Privacy policy](PRIVACY_URL)
```

### Note for Reviewer

> The main entry point is `/help`. In one test text channel, grant the bot **Manage Messages** and **Manage Threads** in addition to the usual channel and thread permissions. The bot uses them for removing approved originals and cleaning up an incomplete move. Test participants need to be able to view the channel, read its history, and post in threads.
>
> **Participant vote:** Have two members each post a test message. Within five minutes, the first author opens **Apps → Take Chat Private** on their message, selects the second message, and starts the vote. Both authors vote to move. They should see the thread and its copies, and the two originals should disappear.
>
> **Moderator move:** Have two members post test messages, with a third member’s post interleaved. From the same channel, a moderator with **Manage Messages** and **Manage Threads** runs `/move-chat` with the first and last links, enters a custom reason, selects the first two authors, and confirms the preview. Check that the thread contains their messages and the reason. The third member’s post should stay in the channel. A member without both moderation permissions should be unable to force a move.

## Before submission

1. Complete the [privacy policy draft](PRIVACY.md) using the actual operator, contact, hosting, and retention details. Publish it, add its URL to the Discord Developer Portal, and set `DISCORD_PRIVACY_URL` on the host. [Discord Developer Terms](https://support-dev.discord.com/hc/en-us/articles/8562894815383-Discord-Developer-Terms-of-Service)
2. Publish the source repository with the README and setup guide. Choose a license if you want other people to reuse the code. Keep credentials and private test server invites out of the repository and listing. [GitHub licensing guide](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository)
3. Run the live tests from the [README](../README.md#verify-locally) in a test server. Enable **Public Bot** for the production app, leave `DISCORD_GUILD_ID` unset on the production host, and verify that the global commands appear in a second server. Check that the privacy policy opens from `/help`. Keep the hosted bot online throughout review. [Top.gg submission guide](https://support.top.gg/hc/en-us/articles/23135162935708-How-to-Add-Your-Bot)
4. Open the [Top.gg submission form](https://top.gg/bot/new), enter the public Application ID, fill in the fields above, and submit. Top.gg’s review server installs the bot with zero extra permissions. Keep the channel permission instructions in both the long description and reviewer note. [Top.gg review process](https://support.top.gg/hc/en-us/articles/23135298323996-How-the-Project-Reviewal-Process-Works)

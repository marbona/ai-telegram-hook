# AI Telegram Hook

Control Codex and Claude Code on a Linux server from Telegram or a terminal. Start a task from your phone, answer approval requests, and continue the same conversation in the VS Code terminal with `th`.

## Install

Use a Linux account that has access to the projects you want to work on. The server needs Python 3.11 or later and a systemd user manager.

```bash
git clone https://github.com/marbona/ai-telegram-hook.git
cd ai-telegram-hook
./install.sh
```

The installer verifies your Telegram bot token, guides you through pairing a private chat or group, and lets you choose Codex, Claude Code, or both. It reuses existing CLI installations and credentials when available. Installing a missing Codex CLI requires `npm`, and installing a missing Claude Code CLI requires `curl`. Choose the project directories during setup, then add the key shown in the terminal to your authenticator app as a six-digit TOTP with a 30-second period.

The installer enables the user service at boot and installs `th` in `~/.local/bin`. Use a dedicated bot per server because each token has a single stream of incoming updates. Configuration, credentials, and session history stay outside the repository.

Run `./install.sh --upgrade` to update an earlier installation after active turns have finished. The upgrade keeps your bot token, chat pairing, projects, and saved sessions.

## Start and resume sessions

1. Open a private chat with the bot and send `/unlock <code>` with your current authenticator code.
2. Open `/menu` and select **New session**, or send `/new`. Choose a project and agent, then send the first task.
3. Pick an existing session with `/sessions`. From a terminal in the project directory, run `th`. You can also use `th <project>` or `th <session-id>` from anywhere.

The terminal client and Telegram share the agent's conversation. You can queue one follow-up during an active turn. Type `/exit` in the terminal client to disconnect while the agent continues working. Sessions opened directly in the original agent CLIs or VS Code extension panels are outside this integration.

## Share a session in a Telegram group

If you already paired a private chat, add the bot to the group, run `th admin chat group` over SSH, and send the generated command in the group from the Telegram account that originally paired the bot.

Ask each collaborator to send `/id` to the bot in private. Run `th admin member-add <telegram-id>` and give them their personal authenticator key privately. Use `th admin member-remove <telegram-id>` to revoke access.

Each collaborator unlocks controls with `/unlock <code>` in the bot's **private chat**. In the group, use `/menu@YourBot` and `/task@YourBot <description>` so the commands work with Telegram privacy mode enabled. Other commands also accept the `@YourBot` suffix.

**Open this session** lets multiple authorized users select the same conversation. One person can start a task and another can answer an approval or send the next task. The first valid response closes an approval for everyone. Everyone in the group can read the bot's messages.

## Approvals and plans

Approval buttons apply once. Requests expire after three minutes. The bot includes instructions for responding to supported questions with `/answer`. Use `/last` to view the latest response, `/stop` to interrupt the current turn, and `/lock` to lock your controls immediately.

An unlock lasts 30 minutes while idle. While a turn is running or waiting for a response, the unlock can last up to four hours from the last authenticator code. When the last turn ends, a 30-minute idle window starts within that same four-hour limit.

For Claude Code, `/permissions read` automatically allows project reads, searches, and some simple shell commands such as `ls`, `cat`, and `wc`. Use `/permissions cautious` to receive all requests from the agent. This setting applies to the selected session. Codex uses its own sandbox approval settings.

Use `/plan <task>` with Claude Code to request a read-only plan. Review the plan, then select **Approve plan** or use the displayed `/execute <plan-id>` command. The approved turn automatically allows routine reads and source file edits. Requests for other actions, such as shell commands outside the read-only list, deployment files, and dependency manifests, use the usual approval flow.

## Administration

Run these commands over SSH as the Linux user that runs the service.

```bash
th admin status
th admin chat private
th admin bot-replace
th admin project-add my-project /path/to/project
th admin agent-add claude
th admin agent-login codex
```

Use `--console` with `agent-add claude` or `agent-login claude` to choose Anthropic Console authentication. When replacing the bot, the command verifies the new token and prompts for pairing if the bot identity changes. In group mode, add the replacement bot to the group and ask members to open its private chat to unlock controls.

For service logs, run `journalctl --user -u telegram-hook.service`. Recent session history is stored at `~/.config/telegram-hook/state.json`.

## Development

```bash
python3 -m unittest -v
```

`python3 telegram_hook.py serve --offline` starts the local socket without reading the bot token or contacting Telegram. The adapters use Codex App Server over stdio and Claude Code's stream-json CLI protocol.

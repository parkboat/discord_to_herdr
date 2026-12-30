# Herdr <-> Discord Bridge

[한국어](README.md) | **English**

Bidirectional bridge connecting local **Herdr** workspaces and AI coding agents (`claude`, `agy`, etc.) with **Discord** categories, channels, and interactive UI controls.

> [!WARNING]
> By default, agents started from Discord run with `--dangerously-skip-permissions`: they edit files and run
> commands on your PC **without asking**. Anyone in `allowed_user_ids` can control them. Keep your bot token
> private, list only accounts you trust, and change `herdr.default_agent_args` in `config.yaml` if you want
> agents to ask first.

## Features

- **Workspace & Agent Sync (`sync_service.py`)**: Polls `herdr workspace list` and `herdr agent list` on a configurable interval (default 5s) to mirror each workspace as a Discord category and each agent pane as a channel in it. The first channel of a category holds the workspace control card, which lists every agent with its state and a link.
- **Plan Usage (`usage.py`)**: The control panel shows the remaining Claude and agy limits. Every 5 minutes (`usage.refresh_seconds`) it runs `claude -p "/usage"` and `agy usage --json`, which use no tokens, and edits the same card. Readings pause while PC Sync is OFF. If a reading fails, the last value stays with its time.
- **Ending One Agent**: Select an agent in the menu of the workspace card and press `[Close Agent]`, or use `/close` in its channel. Closing asks for confirmation, closes that pane on the PC, and archives the channel. If it is the last pane of its workspace, an empty shell pane is opened first so that the workspace stays open.
- **Images (`attachments.py`)**: PNG, JPEG, GIF, and WebP images (up to 20 MB each) sent in an agent channel are saved to `attachments/` next to the database, and the agent receives their paths. Only the newest 20 images are kept. Other file types are not forwarded.
- **Archive**: Channels of exited agents and closed workspaces move to the `ARCHIVE` category (`discord.archive_category_name`). Only the newest 10 are kept: when another one is added, the oldest archived bridge channel is **deleted permanently**. `#archive` and channels you made yourself do not count. Move a channel out of `ARCHIVE` to keep it. To delete archived channels yourself, select them on the card in `#archive` and press `[Delete Selected]`.
- **PC Sync ON/OFF Toggle**: Global safety switch persisted in SQLite. When OFF, background sync pauses and every action that changes the PC (messages, approvals, spawning, creating and closing workspaces) is blocked. `/stop` always works.
- **One-Touch Controls (`control_view.py`)**: Persistent Discord views with `[PC Sync: ON/OFF]`, `[+ New Workspace]` (Modal), folder preset dropdown (auto-scanned from `workspaces.scan_roots`), `[+ Claude]`, `[+ Agy]`, `[Refresh]`, and `[Close WS]`.
- **Hybrid Response Extraction (`response_reader.py`)**: Reads lossless assistant responses from local Claude/Agy session logs (`agent_session.value`) with `herdr agent read` snapshot diff fallback.
- **Two-way Responses (`delivery.py`)**: Answers are posted exactly once from a stored log position, including answers to prompts typed on the PC, finished after an approval, or longer than the prompt timeout.
- **Safe Message Splitting (`message_splitter.py`)**: Splits responses over 2,000 characters while preserving Markdown fenced code blocks, and attaches `.md` files for very long responses (>8,000 chars).
- **Remote Approval (`approval_view.py`)**: Detects `blocked` agent states and sends an approval card that mentions the allowed users, with `1` / `2` / `3` / `Esc`, `Approve (Enter)`, `Reject`, and `Send Text`. A card only works for the prompt it was created for and is disabled after use.

## Setup

1. Create and activate the virtual environment, then install dependencies:
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -e ".[dev]"
   ```

2. Create `config.yaml` from the example:
   ```bash
   cp config.yaml.example config.yaml
   ```
   Edit `config.yaml` and fill in `discord.token`, `discord.guild_id`, and `discord.allowed_user_ids`.
   Protect the token with `chmod 600 config.yaml`.
   Make sure **Message Content Intent** is enabled for your bot in the Discord Developer Portal.

3. Invite the bot with the `bot` and `applications.commands` scopes and these permissions:
   View Channels, Send Messages, Embed Links, Attach Files, Read Message History, Manage Channels,
   Manage Messages, Pin Messages. Upgrading from the thread-based version also needs Send Messages in
   Threads and Manage Threads, to point each old thread to its new channel and archive it.
   New channels are visible only to the bot and `allowed_user_ids`. Channels that already existed keep
   their permissions; the control panel shows a warning when everyone can read them.

4. Run the bridge:
   ```bash
   .venv/bin/herdr-discord --config config.yaml
   ```

## Running Without systemd (containers, OrbStack)

If `ps -p 1 -o comm=` does not print `systemd`, use the restart script instead of the service.
It allows only one instance, restarts after crashes, and stops on configuration errors (exit code 78).

```bash
# Start in the background
setsid nohup scripts/run-bridge.sh >> bridge.log 2>&1 < /dev/null &

# Follow the log
tail -f bridge.log

# Stop gracefully
kill -TERM "$(cat .bridge.pid)"
```

The script does not survive a container restart. Add the start command to the container's
startup command, or run it again after each restart.

## Systemd User Service

Only for hosts booted with systemd. `enable-linger` keeps the service running after logout.

```bash
mkdir -p ~/.config/systemd/user
cp systemd/herdr-discord-bridge.service ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now herdr-discord-bridge.service
journalctl --user -u herdr-discord-bridge.service -f
```

## Testing

```bash
.venv/bin/pytest
```

## License

[MIT](LICENSE)

# Herdr ↔ Discord Bridge

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Discord](https://img.shields.io/badge/Discord-Bot-5865F2?logo=discord&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)

[한국어](README.md) | **English**

**Chat with and control** the AI coding agents (`claude`, `agy`) running in **Herdr** on your PC, from Discord.

> [!WARNING]
> By default, agents edit files and run commands on your PC **without asking**.
> Keep your bot token private and list only accounts you trust in `allowed_user_ids`.

## How it maps

```text
PC (Herdr)                 Discord
my-app              <-->   my-app
├─ claude  w1:p1    <-->   ├─ #claude-w1-p1
└─ agy     w1:p2    <-->   └─ #agy-w1-p2
```

Workspaces become categories and agents become channels. Create one on either side and it appears on both.

## Screenshots

**Workspace control card:** see each agent's state and start or close agents with buttons.

![Workspace control card](docs/images/control-card.png)

**Agent channel:** the agent's answers appear as they are.

![Agent answer](docs/images/chat.png)

## Features

| Feature | What it does |
|---|---|
| **Two-way chat** | Messages go to the agent and its answers come back to the channel |
| **Remote approval** | Approve or reject with a button when an agent asks |
| **Images** | Agents can see images you post (newest 20 kept) |
| **Plan usage** | Shows remaining Claude and agy usage, refreshed every 5 minutes |
| **Archive** | Finished channels move to `ARCHIVE` (newest 10 kept, older ones **deleted permanently**) |
| **Safety switch** | Turning PC Sync off blocks everything that changes the PC |

## Usage

| Button or command | Action |
|---|---|
| `+ New Workspace` | Create a workspace |
| `+ Claude` / `+ Agy` | Start an agent |
| `PC Sync` | Turn sync and PC control on or off |
| `/stop` | Interrupt the current task (works even when PC Sync is off) |
| `/close` | End the agent and archive its channel |
| `/sync` · `/status` | Sync now · show the current state |

## Quick start

**You need:** Python 3.11+, Herdr, `claude` or `agy`, and a Discord bot token

**1. Download and install**

```bash
git clone https://github.com/parkboat/discord_to_herdr.git
cd discord_to_herdr
python3 -m venv .venv
.venv/bin/pip install -e .
```

**2. Prepare the bot:** turn on **Message Content Intent** in the [Discord Developer Portal](https://discord.com/developers/applications) and invite the bot to your server.

<details>
<summary>Permissions to grant</summary>

| Type | Values |
|---|---|
| Scopes | `bot`, `applications.commands` |
| Channels | View Channels, Manage Channels |
| Messages | Send Messages, Manage Messages, Pin Messages, Read Message History |
| Attachments | Embed Links, Attach Files |

</details>

**3. Configure:** fill in `config.yaml` using the table below.

```bash
cp config.yaml.example config.yaml
chmod 600 config.yaml
```

**4. Run**

```bash
.venv/bin/herdr-discord --config config.yaml
```

## Configuration

| Key | Description | Default |
|---|---|---|
| `discord.token` | Bot token | **Required** |
| `discord.guild_id` | Discord server ID | **Required** |
| `discord.allowed_user_ids` | User IDs allowed to control the bridge | **Required** |
| `workspaces.scan_roots` | Locations listed in the folder menu | `~/work` |
| `workspaces.allowed_root_dirs` | Locations where workspaces may be created | `~/work` |
| `herdr.default_agent_args` | Agent launch options (change these to make agents ask) | Run without asking |

## Keep it running

| Environment | Method |
|---|---|
| Regular Linux (systemd) | User service |
| Containers, OrbStack | Restart script |

<details>
<summary>Run as a systemd service</summary>

If you did not install to `~/discord_to_herdr`, change the paths in the service file first.

```bash
mkdir -p ~/.config/systemd/user
cp systemd/herdr-discord-bridge.service ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now herdr-discord-bridge.service
```

Logs: `journalctl --user -u herdr-discord-bridge.service -f`

</details>

<details>
<summary>Run with the restart script</summary>

```bash
# Start
setsid nohup scripts/run-bridge.sh >> bridge.log 2>&1 < /dev/null &

# Logs
tail -f bridge.log

# Stop
kill -TERM "$(cat .bridge.pid)"
```

Run it again after restarting the container.

</details>

## Troubleshooting

| Symptom | Fix |
|---|---|
| Exits right after starting | Check the token and **Message Content Intent** |
| Messages are not delivered | Check that PC Sync is ON in the control panel |
| The folder menu is empty | Check the `workspaces.scan_roots` paths |
| A workspace cannot be created | Check that the folder is inside `workspaces.allowed_root_dirs` |

## License

[MIT](LICENSE)

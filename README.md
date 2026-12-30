# Herdr ↔ Discord Bridge

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Discord](https://img.shields.io/badge/Discord-Bot-5865F2?logo=discord&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)

**한국어** | [English](README.en.md)

PC의 **Herdr**에서 돌아가는 AI 코딩 에이전트(`claude`, `agy`)를 **Discord에서 대화하고 버튼으로 조작**합니다.

> [!WARNING]
> 에이전트는 기본적으로 **묻지 않고** PC의 파일을 고치고 명령을 실행합니다.
> 봇 토큰은 공개하지 말고, `allowed_user_ids`에는 믿을 수 있는 계정만 넣으세요.

## 구조

```text
PC (Herdr)                 Discord
my-app              <-->   my-app
├─ claude  w1:p1    <-->   ├─ #claude-w1-p1
└─ agy     w1:p2    <-->   └─ #agy-w1-p2
```

워크스페이스는 카테고리, 에이전트는 채널이 됩니다. 어느 쪽에서 만들어도 양쪽에 나타납니다.

## 실행 화면

**워크스페이스 제어 카드:** 에이전트 상태를 보고 버튼으로 실행하거나 종료합니다.

![워크스페이스 제어 카드](docs/images/control-card.png)

**에이전트 채널:** 에이전트의 답변이 그대로 올라옵니다.

![에이전트 답변](docs/images/chat.png)

## 주요 기능

| 기능 | 설명 |
|---|---|
| **양방향 대화** | 채널에 쓰면 에이전트에게 전달되고, 답변은 채널로 돌아옵니다 |
| **원격 승인** | 에이전트가 허락을 구하면 버튼으로 승인하거나 거절합니다 |
| **이미지 전달** | 채널에 올린 이미지를 에이전트가 봅니다 (최근 20개 보관) |
| **사용량 표시** | Claude와 agy의 남은 사용량을 5분마다 갱신합니다 |
| **자동 보관** | 끝난 채널은 `ARCHIVE`로 옮깁니다 (최근 10개, 넘으면 **영구 삭제**) |
| **안전 스위치** | PC Sync를 끄면 PC를 바꾸는 동작을 모두 막습니다 |

## 사용법

| 버튼 · 명령어 | 동작 |
|---|---|
| `+ New Workspace` | 새 워크스페이스 만들기 |
| `+ Claude` / `+ Agy` | 에이전트 실행 |
| `PC Sync` | 동기화와 PC 조작 켜기 / 끄기 |
| `/stop` | 하던 작업 중단 (PC Sync가 꺼져 있어도 동작) |
| `/close` | 에이전트를 끝내고 채널 보관 |
| `/sync` · `/status` | 즉시 동기화 · 현재 상태 보기 |

## 빠른 설치

**준비물:** Python 3.11+, Herdr, `claude` 또는 `agy`, Discord 봇 토큰

**1. 내려받아 설치**

```bash
git clone https://github.com/parkboat/discord_to_herdr.git
cd discord_to_herdr
python3 -m venv .venv
.venv/bin/pip install -e .
```

**2. 봇 준비:** [Discord 개발자 포털](https://discord.com/developers/applications)에서 **Message Content Intent**를 켜고 봇을 서버에 초대합니다.

<details>
<summary>초대할 때 필요한 권한 보기</summary>

| 구분 | 값 |
|---|---|
| 범위 | `bot`, `applications.commands` |
| 채널 | View Channels, Manage Channels |
| 메시지 | Send Messages, Manage Messages, Pin Messages, Read Message History |
| 첨부 | Embed Links, Attach Files |

</details>

**3. 설정:** 아래 표를 보고 `config.yaml`을 채웁니다.

```bash
cp config.yaml.example config.yaml
chmod 600 config.yaml
```

**4. 실행**

```bash
.venv/bin/herdr-discord --config config.yaml
```

## 설정

| 항목 | 설명 | 기본값 |
|---|---|---|
| `discord.token` | 봇 토큰 | **필수** |
| `discord.guild_id` | Discord 서버 ID | **필수** |
| `discord.allowed_user_ids` | 조작을 허용할 사용자 ID | **필수** |
| `workspaces.scan_roots` | 폴더 목록에 보여 줄 위치 | `~/work` |
| `workspaces.allowed_root_dirs` | 워크스페이스를 만들 수 있는 위치 | `~/work` |
| `herdr.default_agent_args` | 에이전트 실행 옵션 (묻게 하려면 여기를 변경) | 묻지 않고 실행 |

## 계속 켜 두기

| 환경 | 방법 |
|---|---|
| 일반 Linux (systemd) | 사용자 서비스 |
| 컨테이너, OrbStack | 재시작 스크립트 |

<details>
<summary>systemd 서비스로 실행</summary>

`~/discord_to_herdr`가 아닌 곳에 설치했다면 서비스 파일의 경로를 먼저 고치세요.

```bash
mkdir -p ~/.config/systemd/user
cp systemd/herdr-discord-bridge.service ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now herdr-discord-bridge.service
```

로그: `journalctl --user -u herdr-discord-bridge.service -f`

</details>

<details>
<summary>재시작 스크립트로 실행</summary>

```bash
# 시작
setsid nohup scripts/run-bridge.sh >> bridge.log 2>&1 < /dev/null &

# 로그
tail -f bridge.log

# 종료
kill -TERM "$(cat .bridge.pid)"
```

컨테이너를 재시작하면 다시 실행해야 합니다.

</details>

## 문제 해결

| 증상 | 해결 |
|---|---|
| 시작하자마자 꺼짐 | 토큰과 **Message Content Intent** 확인 |
| 메시지가 전달되지 않음 | 제어판에서 PC Sync가 ON인지 확인 |
| 폴더 목록이 비어 있음 | `workspaces.scan_roots` 경로 확인 |
| 워크스페이스가 만들어지지 않음 | 폴더가 `workspaces.allowed_root_dirs` 안에 있는지 확인 |

## 라이선스

[MIT](LICENSE)

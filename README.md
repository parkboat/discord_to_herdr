# Herdr <-> Discord Bridge

**한국어** | [English](README.en.md)

PC에서 실행 중인 **Herdr** 워크스페이스와 AI 코딩 에이전트(`claude`, `agy` 등)를 **Discord** 카테고리·채널·버튼으로 연결하는 양방향 브릿지입니다.

> [!WARNING]
> 기본 설정에서는 Discord에서 시작한 에이전트가 `--dangerously-skip-permissions`로 실행됩니다. 즉, **묻지 않고** PC의
> 파일을 고치고 명령을 실행합니다. `allowed_user_ids`에 등록된 사람은 누구나 에이전트를 조작할 수 있습니다.
> 봇 토큰은 공개하지 말고, 믿을 수 있는 계정만 등록하세요. 에이전트가 먼저 허락을 구하게 하려면 `config.yaml`의
> `herdr.default_agent_args`를 바꾸세요.

## 주요 기능

- **워크스페이스·에이전트 동기화 (`sync_service.py`)**: `herdr workspace list`와 `herdr agent list`를 일정 간격(기본 5초)으로 확인해 워크스페이스는 Discord 카테고리로, 에이전트 pane은 그 안의 채널로 만듭니다. 카테고리의 첫 채널에는 워크스페이스 제어 카드가 있고, 모든 에이전트의 상태와 링크가 표시됩니다.
- **사용량 표시 (`usage.py`)**: 제어판에 Claude와 agy의 남은 사용량을 보여 줍니다. 5분마다(`usage.refresh_seconds`) `claude -p "/usage"`와 `agy usage --json`을 실행해 같은 카드를 갱신하며, 토큰은 쓰지 않습니다. PC Sync가 OFF인 동안에는 멈춥니다. 읽지 못하면 마지막 값과 그 시각이 남습니다.
- **에이전트 하나만 종료**: 워크스페이스 카드의 메뉴에서 에이전트를 고르고 `[Close Agent]`를 누르거나, 해당 채널에서 `/close`를 입력합니다. 확인을 거친 뒤 PC의 pane을 닫고 채널을 보관합니다. 워크스페이스의 마지막 pane이면 빈 셸 pane을 먼저 열어 워크스페이스가 닫히지 않게 합니다.
- **이미지 (`attachments.py`)**: 에이전트 채널에 올린 PNG, JPEG, GIF, WebP 이미지(각 20MB 이하)를 데이터베이스 옆 `attachments/`에 저장하고 그 경로를 에이전트에게 전달합니다. 최근 20개만 보관합니다. 다른 형식의 파일은 전달하지 않습니다.
- **보관함**: 종료된 에이전트와 닫힌 워크스페이스의 채널은 `ARCHIVE` 카테고리(`discord.archive_category_name`)로 옮깁니다. 최근 10개만 남기며, 새 채널이 추가되어 10개를 넘으면 가장 오래된 채널을 **영구 삭제**합니다. `#archive`와 직접 만든 채널은 세지 않습니다. 계속 남기고 싶은 채널은 `ARCHIVE` 밖으로 옮기세요. 직접 지우려면 `#archive`의 카드에서 채널을 고르고 `[Delete Selected]`를 누릅니다.
- **PC Sync ON/OFF**: SQLite에 저장되는 전체 안전 스위치입니다. OFF이면 동기화가 멈추고 PC를 바꾸는 모든 동작(메시지, 승인, 에이전트 실행, 워크스페이스 생성·종료)이 차단됩니다. `/stop`은 항상 동작합니다.
- **원터치 버튼 (`control_view.py`)**: `[PC Sync: ON/OFF]`, `[+ New Workspace]`(입력 창), 폴더 선택 목록(`workspaces.scan_roots`에서 자동 검색), `[+ Claude]`, `[+ Agy]`, `[Refresh]`, `[Close WS]`를 제공합니다. 봇을 재시작해도 버튼이 계속 동작합니다.
- **응답 추출 (`response_reader.py`)**: Claude/Agy의 로컬 세션 로그(`agent_session.value`)에서 응답 원문을 읽습니다. 로그를 쓸 수 없으면 `herdr agent read` 화면의 변경분을 대신 사용합니다.
- **양방향 응답 (`delivery.py`)**: 로그에서 읽은 위치를 저장해 답변을 정확히 한 번만 올립니다. PC에서 입력한 질문의 답변, 승인 후 끝난 답변, 제한 시간을 넘긴 답변도 전달됩니다.
- **긴 메시지 나누기 (`message_splitter.py`)**: 2,000자가 넘는 응답은 Markdown 코드 블록이 깨지지 않게 나눠 보내고, 아주 긴 응답(8,000자 초과)은 `.md` 파일로 첨부합니다.
- **원격 승인 (`approval_view.py`)**: 에이전트가 `blocked` 상태가 되면 허용된 사용자를 멘션해 승인 카드를 보냅니다. 버튼은 `1` / `2` / `3` / `Esc`, `Approve (Enter)`, `Reject`, `Send Text`입니다. 카드는 해당 질문에만 동작하고, 한 번 쓰면 비활성화됩니다.

## 설치

1. 가상 환경을 만들고 의존성을 설치합니다.
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -e ".[dev]"
   ```

2. 예시 파일로 `config.yaml`을 만듭니다.
   ```bash
   cp config.yaml.example config.yaml
   ```
   `config.yaml`에서 `discord.token`, `discord.guild_id`, `discord.allowed_user_ids`를 채웁니다.
   `chmod 600 config.yaml`로 토큰을 보호하세요.
   Discord 개발자 포털에서 봇의 **Message Content Intent**를 켜야 합니다.

3. `bot`과 `applications.commands` 범위로 봇을 초대하고 다음 권한을 줍니다.
   View Channels, Send Messages, Embed Links, Attach Files, Read Message History, Manage Channels,
   Manage Messages, Pin Messages. 스레드 방식의 이전 버전에서 올라온 경우에는 옛 스레드에 새 채널을 안내하고
   보관하기 위해 Send Messages in Threads와 Manage Threads도 필요합니다.
   새로 만드는 채널은 봇과 `allowed_user_ids`에게만 보입니다. 원래 있던 채널의 권한은 바꾸지 않으며,
   누구나 읽을 수 있는 상태이면 제어판에 경고가 표시됩니다.

4. 브릿지를 실행합니다.
   ```bash
   .venv/bin/herdr-discord --config config.yaml
   ```

## systemd 없이 실행하기 (컨테이너, OrbStack)

`ps -p 1 -o comm=`의 결과가 `systemd`가 아니면 서비스 대신 재시작 스크립트를 사용합니다.
한 번에 하나만 실행되고, 비정상 종료되면 다시 시작하며, 설정 오류(종료 코드 78)이면 멈춥니다.

```bash
# 백그라운드로 시작
setsid nohup scripts/run-bridge.sh >> bridge.log 2>&1 < /dev/null &

# 로그 보기
tail -f bridge.log

# 정상 종료
kill -TERM "$(cat .bridge.pid)"
```

컨테이너를 재시작하면 스크립트도 꺼집니다. 컨테이너의 시작 명령에 추가하거나, 재시작할 때마다 다시 실행하세요.

## systemd 사용자 서비스

systemd로 부팅된 환경에서만 사용합니다. `enable-linger`를 설정하면 로그아웃해도 서비스가 계속 실행됩니다.

```bash
mkdir -p ~/.config/systemd/user
cp systemd/herdr-discord-bridge.service ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now herdr-discord-bridge.service
journalctl --user -u herdr-discord-bridge.service -f
```

## 테스트

```bash
.venv/bin/pytest
```

## 라이선스

[MIT](LICENSE)

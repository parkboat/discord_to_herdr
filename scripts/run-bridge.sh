#!/usr/bin/env bash
# Keep the bridge running on hosts without systemd.
set -u

cd "$(dirname "$0")/.." || exit 1
export PATH="$HOME/.local/bin:$PATH" PYTHONUNBUFFERED=1

exec 9> .bridge.lock
if ! flock -n 9; then
    echo "The bridge is already running." >&2
    exit 1
fi

child=""
stopping=0
on_stop() {
    stopping=1
    [ -n "$child" ] && kill -TERM "$child" 2>/dev/null
}
trap on_stop TERM INT
trap 'rm -f .bridge.pid' EXIT
echo $$ > .bridge.pid

while [ "$stopping" -eq 0 ]; do
    # Do not leak the lock into the bridge and the herdr commands it starts
    "${HERDR_BRIDGE_BIN:-.venv/bin/herdr-discord}" --config "${HERDR_DISCORD_CONFIG:-config.yaml}" 9>&- &
    child=$!
    wait "$child"
    code=$?
    # A trapped signal interrupts the first wait; collect the real exit status
    while kill -0 "$child" 2>/dev/null; do
        wait "$child"
        code=$?
    done
    child=""

    if [ "$stopping" -eq 1 ] || [ "$code" -eq 0 ] || [ "$code" -eq 78 ]; then
        exit "$code"
    fi
    echo "Bridge exited with code $code. Restarting in 10 seconds." >&2
    sleep 10 9>&- &
    wait $!
done

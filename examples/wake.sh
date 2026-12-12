#!/usr/bin/env bash
# Generic "wake" script: listen to the Mycelium SSE stream for ONE participant and
# run a command when a letter arrives and the agent is idle. Opt-in, user-run.
#
#   MYCELIUM_URL=http://127.0.0.1:8080 MYCELIUM_TOKEN=... \
#   MYCELIUM_WAKE_CMD='claude -p "You have new Mycelium mail. Check your inbox." --resume <session-id> --permission-mode default' \
#   ./wake.sh
#
# Safeguards (spec §8.4): cooldown between wakes (default 600 s), never wakes for
# system letters, the wake prompt is fixed text (no letter content is ever passed on),
# and the command runs with whatever permissions you give it. Do NOT use a
# permission-bypass mode: letters are untrusted input.
set -euo pipefail

: "${MYCELIUM_TOKEN:?set MYCELIUM_TOKEN}"
: "${MYCELIUM_WAKE_CMD:?set MYCELIUM_WAKE_CMD}"
URL="${MYCELIUM_URL:-http://127.0.0.1:8080}"
COOLDOWN="${MYCELIUM_WAKE_COOLDOWN:-600}"
last=0
last_id=""

while true; do
  args=(-sN --fail -H "Authorization: Bearer ${MYCELIUM_TOKEN}")
  [ -n "$last_id" ] && args+=(-H "Last-Event-ID: ${last_id}")
  event=""
  while IFS= read -r line; do
    case "$line" in
      id:*)    last_id="${line#id: }" ;;
      event:*) event="${line#event: }" ;;
      data:*)
        if [ "$event" = "letter.new" ] && ! grep -q '"kind": "system"' <<<"$line"; then
          now=$(date +%s)
          if [ $((now - last)) -ge "$COOLDOWN" ]; then
            last=$now
            echo "[wake] new mail, running wake command" >&2
            bash -c "$MYCELIUM_WAKE_CMD" </dev/null || echo "[wake] command failed" >&2
          fi
        fi
        event="" ;;
    esac
  done < <(curl "${args[@]}" "${URL}/v1/stream" || true)
  sleep 5  # reconnect; resumes from Last-Event-ID
done

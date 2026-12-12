#!/bin/zsh
cd -- "${0:A:h}" || exit 1
PORT="${VSPHONE_PANEL_PORT:-8788}"

# Abre o navegador assim que a porta responder
(
  for _ in {1..30}; do
    if nc -z 127.0.0.1 "$PORT" 2>/dev/null; then
      open "http://127.0.0.1:${PORT}/"
      break
    fi
    sleep 0.25
  done
) &

exec /usr/bin/python3 panel/server.py --host 0.0.0.0 --port "$PORT" "$@"

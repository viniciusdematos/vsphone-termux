#!/bin/zsh
cd -- "${0:A:h}" || exit 1
PORT="${VSPHONE_PANEL_PORT:-8788}"

# Se o Painel VSPhone ainda não estiver ativo na porta, inicia em background
if ! nc -z 127.0.0.1 "$PORT" 2>/dev/null; then
  mkdir -p panel/data
  nohup /usr/bin/python3 panel/server.py --host 0.0.0.0 --port "$PORT" >> panel/data/server.log 2>&1 </dev/null &
  for _ in {1..40}; do
    if nc -z 127.0.0.1 "$PORT" 2>/dev/null; then
      break
    fi
    sleep 0.25
  done
fi

# Solicita ao painel que abra (ou traga para frente) a Barra Flutuante nativa
curl -fsS -X POST "http://127.0.0.1:${PORT}/api/creator/hud/open" \
  -H "Content-Type: application/json" \
  -d '{}' >/dev/null

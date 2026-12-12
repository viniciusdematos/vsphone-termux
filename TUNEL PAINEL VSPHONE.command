#!/bin/zsh
cd -- "${0:A:h}" || exit 1
PORT="${VSPHONE_PANEL_PORT:-8788}"

CLOUDFLARED_BIN="$(command -v cloudflared || true)"
if [[ -z "$CLOUDFLARED_BIN" && -x /opt/homebrew/bin/cloudflared ]]; then
  CLOUDFLARED_BIN="/opt/homebrew/bin/cloudflared"
fi
if [[ -z "$CLOUDFLARED_BIN" ]]; then
  echo "ERRO: cloudflared não encontrado. Instale com: brew install cloudflared"
  exit 1
fi

if ! nc -z 127.0.0.1 "$PORT" 2>/dev/null; then
  echo "[tunel] AVISO: o Painel VSPhone ainda não está rodando na porta $PORT."
  echo "[tunel] Abra primeiro o arquivo 'PAINEL VSPHONE.command' antes de usar nas VMs."
fi

echo "[tunel] Abrindo túnel HTTPS temporário para http://127.0.0.1:${PORT}"
echo "[tunel] A UI/CRUD continua bloqueada fora do Mac; apenas rotas com X-Sync-Token respondem pelo túnel."
echo "[tunel] Copie a URL https://*.trycloudflare.com abaixo e cole no 'vsphone setup' das VMs."
echo ""

exec "$CLOUDFLARED_BIN" tunnel --url "http://127.0.0.1:${PORT}" --no-autoupdate

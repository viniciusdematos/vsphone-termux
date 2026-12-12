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
echo "[tunel] Assim que a URL aparecer abaixo, será exibido o comando pronto de 1 linha para colar no Termux."
echo ""

exec /usr/bin/python3 -u - "$CLOUDFLARED_BIN" "$PORT" <<'PYEOF'
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys

cloudflared_bin = sys.argv[1]
port = sys.argv[2]
token_path = Path('panel/data/sync_token.txt')
url_re = re.compile(r'https://[a-zA-Z0-9.-]+\.trycloudflare\.com')

proc = subprocess.Popen(
    [cloudflared_bin, 'tunnel', '--url', f'http://127.0.0.1:{port}', '--no-autoupdate'],
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    bufsize=1,
)

def _forward_signal(signum, _frame):
    try:
        proc.send_signal(signum)
    except OSError:
        pass

signal.signal(signal.SIGINT, _forward_signal)
signal.signal(signal.SIGTERM, _forward_signal)

shown = False
assert proc.stdout is not None
for line in proc.stdout:
    sys.stdout.write(line)
    sys.stdout.flush()
    if not shown:
        m = url_re.search(line)
        if m:
            shown = True
            tunnel_url = m.group(0)
            token = token_path.read_text(encoding='utf-8', errors='replace').strip() if token_path.is_file() else ''
            q_url = shlex.quote(tunnel_url)
            tok_flag = f' --token {shlex.quote(token)}' if token else ''
            print('\n' + '=' * 72)
            print(f'[tunel] URL ativa: {tunnel_url}')
            print('\n[1] VM NOVA (cole no Termux — só pede a key do Banana Hub; adicione --key SUA_KEY para 0 perguntas):')
            print(
                'pkg update -y && pkg install -y git python && '
                'git clone https://github.com/viniciusdematos/vsphone-termux.git ~/vsphone-termux && '
                f'cd ~/vsphone-termux && bash bootstrap.sh --panel-url {q_url}{tok_flag}'
            )
            print('\n[2] VM JÁ INSTALADA (atualizar URL do túnel):')
            print(f'vsphone set-panel-url {q_url}')
            print('\n[3] VM JÁ CLONADA (rodar setup rápido com esse túnel):')
            print(f'vsphone setup --panel-url {q_url}{tok_flag}')
            print('=' * 72 + '\n', flush=True)

raise SystemExit(proc.wait())
PYEOF

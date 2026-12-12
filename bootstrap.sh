#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

if ! command -v python3 >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1; then
  echo "[bootstrap] Instalando python e git no Termux..."
  export DEBIAN_FRONTEND=noninteractive
  if ! (pkg update -y && pkg install -y python git); then
    echo "[bootstrap] pkg falhou (provável libcurl antigo); tentando via apt-get..."
    apt-get update
    apt-get full-upgrade -y -o Dpkg::Options::="--force-confnew"
    apt-get install -y -o Dpkg::Options::="--force-confnew" python git
  fi
fi

echo "[bootstrap] Verificando acesso root (su ou /system/bin/vu)..."
HAS_ROOT=0
if [ "$(id -u)" -eq 0 ]; then
  HAS_ROOT=1
elif command -v su >/dev/null 2>&1 && su -c 'id' 2>/dev/null | grep -q 'uid=0'; then
  HAS_ROOT=1
elif [ -x /system/bin/vu ] && /system/bin/vu -c 'id' 2>/dev/null | grep -q 'uid=0'; then
  HAS_ROOT=1
fi

if [ "$HAS_ROOT" -ne 1 ]; then
  echo "ERRO: root indisponível (nem su nem /system/bin/vu retornaram uid=0)." >&2
  echo "Conceda permissão root ao Termux na VM VSPhone e rode novamente: bash bootstrap.sh" >&2
  exit 1
fi

chmod +x "$DIR/vsphone_cli.py" "$DIR/watchdog_termux.py" "$DIR/install_arceus.py" "$DIR/login_cookie.py" "$DIR/banana_config.py" "$DIR/optimize_local.py"
mkdir -p "$DIR/data"

if [ ! -f "$DIR/monitor_termux.json" ]; then
  cp "$DIR/monitor_termux.example.json" "$DIR/monitor_termux.json"
fi

if [ -n "${PREFIX:-}" ] && [ -d "$PREFIX/bin" ]; then
  cat > "$PREFIX/bin/vsphone" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
exec python3 "$DIR/vsphone_cli.py" --config "$DIR/monitor_termux.json" "\$@"
EOF
  chmod +x "$PREFIX/bin/vsphone"

  cat > "$PREFIX/bin/watchdog-vs" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
exec python3 "$DIR/watchdog_termux.py" --config "$DIR/monitor_termux.json" "\$@"
EOF
  chmod +x "$PREFIX/bin/watchdog-vs"
  echo "[bootstrap] Comandos instalados no Termux: vsphone | watchdog-vs"
fi

if [ "${1:-}" = "--no-wizard" ]; then
  echo "[bootstrap] Pronto. Rode: vsphone setup"
  exit 0
fi

exec python3 "$DIR/vsphone_cli.py" --config "$DIR/monitor_termux.json" setup "$@"

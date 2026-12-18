#!/bin/zsh
cd -- "${0:A:h}" || exit 1
ARGS=(--start-id 800 --end-id 900)
if [[ -n "${VSPHONE_ADB_SERIAL:-}" ]]; then
  ARGS+=(--serial "${VSPHONE_ADB_SERIAL}")
fi
/usr/bin/python3 panel/adb_app_creator.py "${ARGS[@]}" "$@"
echo
read -k 1 "?Pressione qualquer tecla para fechar..."

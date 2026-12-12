#!/usr/bin/env python3
"""Gera e instala o script padrão do Banana Hub em /sdcard/Arceus X/Autoexec/text.txt com a key da VM."""
from __future__ import annotations

import argparse
import getpass
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
from typing import Callable, List, Optional

import android_local

DEFAULT_SCRIPT_PATH = f'{android_local.DEFAULT_AUTOEXEC_DIR}/text.txt'

BANANA_SCRIPT_TEMPLATE = '''repeat wait() until game:IsLoaded() and game.Players.LocalPlayer 
getgenv().Key = "{key}"
getgenv().__BANANA_SCRIPT_ROUTE = "kaigod"
Config = {{
    Team = "Pirates",
    FastTween = true, -- low fps -> false plz
    AutoHop = true, -- hop server to collect better fruit
    HopWhenIdle = true,
    FpsBoost = true,
    FpsCap = 25,
    BlockAcc = true,
    BlackScreen = false,
    CursedDualKatana = false,
    SoulGuitar = false,
    FarmBoneForx2EXP = false,
    WebhookEnabled = false,
    WebhookUrl = "",
    WebhookIntervalMinutes = 5
}}
return loadstring(game:HttpGet("https://banana-hub.xyz/loader/banana.lua"))()
'''


def _escape_lua_string(value: str) -> str:
    return value.replace('\\', '\\\\').replace('"', '\\"')


def mask_key(key: str) -> str:
    clean = (key or '').strip()
    if len(clean) <= 6:
        return '***' if clean else '(vazia)'
    return f'{clean[:3]}...{clean[-3:]} (len={len(clean)})'


def render_banana_script(key: str) -> str:
    clean = (key or '').strip()
    if not clean:
        raise ValueError('A key do Banana Hub não pode ser vazia.')
    if '\n' in clean or '\r' in clean:
        raise ValueError('A key do Banana Hub não pode conter quebras de linha.')
    return BANANA_SCRIPT_TEMPLATE.format(key=_escape_lua_string(clean))


def extract_key_from_script(content: str) -> Optional[str]:
    m = re.search(r'getgenv\(\)\.Key\s*=\s*"([^"]*)"', content or '')
    if not m:
        return None
    val = m.group(1).strip()
    return val or None


def read_installed_key(
    *,
    target_path: str = DEFAULT_SCRIPT_PATH,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> Optional[str]:
    runner = shell_fn or (lambda cmd, **kw: android_local.run_shell(cmd, as_root=True, timeout=kw.get('timeout', 10.0)))
    try:
        raw = runner(f'cat {shlex.quote(target_path)} 2>/dev/null || true', timeout=10.0).decode('utf-8', errors='replace')
    except Exception:
        return None
    return extract_key_from_script(raw)


def install_banana_script(
    key: str,
    *,
    target_path: str = DEFAULT_SCRIPT_PATH,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> str:
    rendered = render_banana_script(key)
    runner = shell_fn or (lambda cmd, **kw: android_local.run_shell(cmd, as_root=True, timeout=kw.get('timeout', 15.0)))
    parent_dir = str(Path(target_path).parent)
    q_dir = shlex.quote(parent_dir)
    q_dst = shlex.quote(target_path)
    q_bak = shlex.quote(f'{target_path}.orig.bak')

    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', prefix='vs_banana_', suffix='.txt', delete=False) as tf:
        tf.write(rendered)
        tmp_path = Path(tf.name)
    try:
        os.chmod(tmp_path, 0o600)
        q_src = shlex.quote(str(tmp_path))
        runner(
            f'mkdir -p {q_dir} && '
            f'if [ -f {q_dst} ] && [ ! -f {q_bak} ]; then cp -f {q_dst} {q_bak}; fi && '
            f'cp -f {q_src} {q_dst} && chmod 644 {q_dst}',
            timeout=15.0,
        )
    finally:
        tmp_path.unlink(missing_ok=True)
    return target_path


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Configura a key do Banana Hub no Autoexec da VM VSPhone.')
    p.add_argument('--key', default='', help='Key do Banana Hub para esta VM (se omitida, pede no prompt)')
    p.add_argument('--target', default=DEFAULT_SCRIPT_PATH, help=f'Destino do script (padrão: {DEFAULT_SCRIPT_PATH})')
    p.add_argument('--show', action='store_true', help='Mostra a key mascarada atualmente instalada e sai')
    p.add_argument('--echo', action='store_true', help='Exibe a key digitada no terminal')
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not android_local.check_root_access():
        print('ERRO: root (su ou /system/bin/vu) indisponível neste shell.', file=sys.stderr)
        return 1

    if args.show:
        cur = read_installed_key(target_path=args.target)
        print(f'[banana] {args.target}: key={mask_key(cur or "")}')
        return 0

    key = (args.key or '').strip()
    if not key:
        if args.echo:
            key = input('Cole a key do Banana Hub desta VM e aperte Enter: ').strip()
        else:
            key = getpass.getpass('Cole a key do Banana Hub desta VM (entrada oculta) e aperte Enter: ').strip()

    try:
        dst = install_banana_script(key, target_path=args.target)
        print(f'[banana] Script padrão salvo em {dst} (key={mask_key(key)})')
        return 0
    except Exception as err:
        print(f'ERRO: {err}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

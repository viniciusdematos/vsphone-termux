#!/usr/bin/env python3
"""CLI unificada para provisionar e gerenciar uma VM VSPhone no Termux (1 conta por VM)."""
from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence

import android_local
import banana_config
import install_arceus
import login_cookie
import optimize_local
import panel_sync

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = ROOT / 'monitor_termux.json'
EXAMPLE_CONFIG_PATH = ROOT / 'monitor_termux.example.json'


def ensure_config_exists(cfg_path: Path = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    if not cfg_path.is_file():
        if not EXAMPLE_CONFIG_PATH.is_file():
            raise FileNotFoundError(f'Template ausente: {EXAMPLE_CONFIG_PATH}')
        cfg_path.write_text(EXAMPLE_CONFIG_PATH.read_text(encoding='utf-8'), encoding='utf-8')
    return json.loads(cfg_path.read_text(encoding='utf-8'))


def save_config_atomic(cfg_path: Path, cfg: Dict[str, Any]) -> None:
    tmp = cfg_path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    os.replace(tmp, cfg_path)


def _save_secret_file(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value.strip() + '\n', encoding='utf-8')
    os.chmod(path, 0o600)


def _find_watchdog_pids() -> List[int]:
    """Lista PIDs do watchdog_termux.py usando `ps -A -o PID,ARGS` (evita loop de CPU em /proc/*/cmdline)."""
    try:
        out = subprocess.check_output(
            ['ps', '-A', '-o', 'PID,ARGS'],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        try:
            out = android_local.run_shell('ps -A -o PID,ARGS', as_root=False, timeout=8.0).decode('utf-8', errors='replace')
        except Exception:
            return []
    pids: List[int] = []
    my_pid = os.getpid()
    for line in out.splitlines():
        if 'watchdog_termux.py' not in line or 'awk' in line or 'grep' in line:
            continue
        parts = line.strip().split(None, 1)
        if parts and parts[0].isdigit():
            pid = int(parts[0])
            if pid != my_pid:
                pids.append(pid)
    return pids


def normalize_panel_sync_url(raw: str) -> str:
    """Aceita URL base do túnel (`https://xxx.trycloudflare.com`) ou endpoint completo `/api/telemetry/sync`."""
    clean = (raw or '').strip()
    if not clean:
        return ''
    if not (clean.startswith('http://') or clean.startswith('https://')):
        clean = 'https://' + clean
    clean = clean.rstrip('/')
    if not clean.endswith('/api/telemetry/sync'):
        clean = f'{clean}/api/telemetry/sync'
    return clean


def _ask_yes_no(prompt: str, *, default: bool = True) -> bool:
    suffix = '[S/n]' if default else '[s/N]'
    ans = input(f'{prompt} {suffix}: ').strip().lower()
    if not ans:
        return default
    return ans in ('s', 'sim', 'y', 'yes')


def cmd_setup(args: argparse.Namespace) -> int:
    if not android_local.check_root_access():
        print('ERRO: root (su ou /system/bin/vu) indisponível neste shell do Termux.', file=sys.stderr)
        return 1

    cfg_path: Path = args.config
    cfg = ensure_config_exists(cfg_path)
    (ROOT / 'data').mkdir(parents=True, exist_ok=True)

    print('\n=== Setup completo da VM VSPhone (Termux) ===')

    # 1. Identidade da VM, painel VSPhone no Mac (porta 8788) e Discord Webhook
    ps = cfg.setdefault('panel_sync', {})
    cur_vm = str(ps.get('vm_label') or 'VSPHONE_01')
    cur_url = str(ps.get('url') or 'http://100.124.105.40:8788/api/telemetry/sync')

    vm_label = input(f'Label desta VM no painel [{cur_vm}]: ').strip() or cur_vm
    ps['vm_label'] = vm_label

    panel_url = input(
        f'URL do Painel VSPhone (túnel https://*.trycloudflare.com ou Tailscale) [{cur_url}] (ou "off"): '
    ).strip()
    if panel_url.lower() == 'off':
        ps['enabled'] = False
        cfg.setdefault('challenge', {})['use_mac'] = False
    else:
        if panel_url:
            ps['url'] = normalize_panel_sync_url(panel_url)
        ps['enabled'] = True
        cfg.setdefault('challenge', {})['use_mac'] = True
        tok_path = ROOT / str(ps.get('token_file') or 'data/sync_token.txt')
        tok_hint = 'já configurado; Enter para manter' if tok_path.is_file() and tok_path.read_text().strip() else 'opcional'
        tok = getpass.getpass(f'Token X-Sync-Token do painel ({tok_hint}): ').strip()
        if tok:
            _save_secret_file(tok_path, tok)
            print(f'[setup] Token salvo em {tok_path} (chmod 600).')

    wh_cfg = cfg.setdefault('webhook', {})
    wh_path = ROOT / str(wh_cfg.get('url_file') or 'data/webhook_url.txt')
    wh_hint = 'já configurado; Enter para manter' if wh_path.is_file() and wh_path.read_text().strip() else 'Enter para pular'
    wh = input(f'Webhook Discord ({wh_hint}): ').strip()
    if wh:
        _save_secret_file(wh_path, wh)
        wh_cfg['enabled'] = True
        print(f'[setup] Webhook salvo em {wh_path} (chmod 600).')
    elif wh_path.is_file() and wh_path.read_text().strip():
        wh_cfg['enabled'] = True

    save_config_atomic(cfg_path, cfg)

    # 2. Download / Instalação do Arceus X
    installed = android_local.detect_installed_roblox_packages()
    local_apk = install_arceus.find_local_download_apk()
    if installed:
        print(f'\n[setup] Pacote Arceus X / Roblox já instalado: {", ".join(installed)}')
        want_install = _ask_yes_no('Deseja baixar/reinstalar o Arceus X agora?', default=False)
    else:
        print('\n[setup] Nenhum pacote Arceus X / Roblox detectado nesta VM.')
        want_install = _ask_yes_no('Deseja instalar o Arceus X agora?', default=True)

    if want_install:
        local_hint = f'encontrado: {local_apk}' if local_apk is not None else 'informar caminho /sdcard/Download/...'
        print(f'  [1] Instalar APK local ({local_hint})')
        print('  [2] Baixar de uma URL direta (.apk)')
        print('  [3] Pular por enquanto')
        inst_opt = input('Escolha [1/2/3] (padrão 1): ').strip() or '1'
        try:
            if inst_opt == '1':
                default_path = str(local_apk) if local_apk is not None else '/sdcard/Download/ArceusX.apk'
                chosen = input(f'Caminho do .apk [{default_path}]: ').strip() or default_path
                res = install_arceus.install_arceus(apk_path=Path(chosen), cfg_path=cfg_path)
                installed = [res['package']]
            elif inst_opt == '2':
                src_url = input('URL direta do arquivo .apk: ').strip()
                if src_url:
                    res = install_arceus.install_arceus(url=src_url, cfg_path=cfg_path)
                    installed = [res['package']]
        except Exception as err:
            print(f'[setup] Aviso ao instalar Arceus X: {err}', file=sys.stderr)
            fallback_apk = install_arceus.find_local_download_apk()
            if fallback_apk is not None and _ask_yes_no(f'Encontrei {fallback_apk}. Instalar esse APK local?', default=True):
                res = install_arceus.install_arceus(apk_path=fallback_apk, cfg_path=cfg_path)
                installed = [res['package']]
            else:
                print('[setup] Você pode instalar depois com: vsphone install-arceus --scan-downloads')

    cfg = ensure_config_exists(cfg_path)
    default_alias = cfg.get('default_account') or next(iter(cfg.get('accounts') or {'main': {}}))
    acc = cfg.setdefault('accounts', {}).setdefault(default_alias, {})
    if installed:
        acc['roblox_package'] = installed[0]
        save_config_atomic(cfg_path, cfg)
    pkg = str(acc.get('roblox_package') or android_local.DEFAULT_ROBLOX_PACKAGE)
    print(f'[setup] Pacote configurado para esta VM: {pkg}')

    # 3. Login com cookie .ROBLOSECURITY (puxando do Painel VSPhone ou colando manualmente)
    print(f'\n[setup] Login da conta no pacote {pkg}:')
    print('  [1] Puxar próximo clone livre do Painel VSPhone (via Tailscale)')
    print('  [2] Puxar um username específico do Painel VSPhone')
    print('  [3] Colar cookie .ROBLOSECURITY manualmente')
    print('  [4] Pular por enquanto')
    login_opt = input('Escolha [1/2/3/4] (padrão 1): ').strip() or '1'
    try:
        if login_opt == '1':
            pulled = login_cookie.pull_cookie_using_config(cfg_path)
            print(f'[setup] Conta alocada do painel: {pulled["username"]}')
            login_cookie.inject_cookie_into_package(pkg, str(pulled['cookies']), cfg_path=cfg_path)
        elif login_opt == '2':
            wanted = input('Username exato cadastrado no painel: ').strip()
            if wanted:
                pulled = login_cookie.pull_cookie_using_config(cfg_path, username=wanted)
                login_cookie.inject_cookie_into_package(pkg, str(pulled['cookies']), cfg_path=cfg_path)
        elif login_opt == '3':
            raw_cookie = getpass.getpass('Cole o cookie .ROBLOSECURITY (entrada oculta) e aperte Enter: ').strip()
            if raw_cookie:
                login_cookie.inject_cookie_into_package(pkg, raw_cookie, cfg_path=cfg_path)
            else:
                print('[setup] Cookie vazio; pulando login.')
    except Exception as err:
        print(f'[setup] Falha no login por cookie: {err}', file=sys.stderr)
        print('[setup] Você pode tentar novamente com: vsphone login --from-panel  ou  vsphone login')

    # 4. Key do Banana Hub + script padrão
    existing_key = banana_config.read_installed_key()
    key_hint = f'atual={banana_config.mask_key(existing_key)}; Enter para manter' if existing_key else 'não aparece ao colar; cole e aperte Enter'
    print(f'\n[setup] Script padrão Banana Hub -> {banana_config.DEFAULT_SCRIPT_PATH}')
    new_key = getpass.getpass(f'Key do Banana Hub para esta VM ({key_hint}): ').strip()
    if new_key:
        try:
            dst = banana_config.install_banana_script(new_key)
            print(f'[setup] Script Banana Hub salvo em {dst} (key={banana_config.mask_key(new_key)}).')
        except Exception as err:
            print(f'[setup] Falha ao gravar script Banana Hub: {err}', file=sys.stderr)
            print('[setup] Você pode tentar novamente com: vsphone set-key')
    elif existing_key:
        print(f'[setup] Mantendo key atual ({banana_config.mask_key(existing_key)}).')
    else:
        print('[setup] Key não informada agora. Configure depois com: vsphone set-key')

    # 5. Pacote completo de otimização de RAM (ClientAppSettings + 00_lite_optimizer + debloat + isolate)
    if _ask_yes_no('\nAplicar pacote completo de otimização de RAM (FFlags + 00_lite_optimizer 3D OFF + debloat)?', default=True):
        opt = optimize_local.apply_optimizations(roblox_package=pkg, lua_dir=ROOT / 'lua')
        print(
            f'[setup] Otimização aplicada: deployed={len(opt["deployed"])}, '
            f'isolate_desativados={len(opt["disabled_components"])}, '
            f'debloat={opt["debloated_packages"]} pacotes | {opt["memcg"]}'
        )

    print('\n=== Setup finalizado! ===')
    print('Comandos úteis:')
    print('  vsphone doctor                 # checa root, Arceus, Autoexec, RAM e conexão com o Mac')
    print('  vsphone start                  # inicia o watchdog em background')
    print('  vsphone logs -f                # acompanha o log ao vivo')
    print('  vsphone login --from-panel     # puxar próximo clone livre do painel do Mac')
    print('  vsphone login                  # colar cookie manualmente')
    print('  vsphone set-key                # trocar key do Banana Hub')
    print('  vsphone set-panel-url <URL>    # atualizar URL do túnel HTTPS do painel')

    if _ask_yes_no('\nDeseja iniciar o watchdog em background agora?', default=True):
        return cmd_start(argparse.Namespace(config=cfg_path, foreground=False, verbose=True))
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    cfg_path: Path = args.config
    ensure_config_exists(cfg_path)
    existing = _find_watchdog_pids()
    if existing:
        print(f'[vsphone] Watchdog já está rodando (PID: {", ".join(str(p) for p in existing)}).')
        return 0

    cmd = [sys.executable, str(ROOT / 'watchdog_termux.py'), '--config', str(cfg_path)]
    if getattr(args, 'verbose', True):
        cmd.append('--verbose')

    if getattr(args, 'foreground', False):
        return subprocess.call(cmd)

    log_path = ROOT / 'data/watchdog_console.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open('a', encoding='utf-8') as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    time.sleep(1.0)
    if proc.poll() is not None:
        print(f'ERRO: watchdog encerrou imediatamente (rc={proc.returncode}). Veja: vsphone logs', file=sys.stderr)
        return 1
    print(f'[vsphone] Watchdog iniciado em background (PID={proc.pid}). Logs: {log_path}')
    return 0


def cmd_stop(_args: argparse.Namespace) -> int:
    pids = _find_watchdog_pids()
    if not pids:
        print('[vsphone] Nenhum watchdog em execução.')
        return 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _find_watchdog_pids():
        time.sleep(0.25)
    remaining = _find_watchdog_pids()
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    print(f'[vsphone] Watchdog encerrado (PIDs: {", ".join(str(p) for p in pids)}).')
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg_path: Path = args.config
    pids = _find_watchdog_pids()
    print(f'Watchdog PIDs: {pids if pids else "parado"}')
    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
        ps = cfg.get('panel_sync') or {}
        accs = cfg.get('accounts') or {}
        alias = cfg.get('default_account') or next(iter(accs), 'main')
        acc = accs.get(alias) or {}
        print(f'VM Label: {ps.get("vm_label")} | Conta: {acc.get("username") or "(vazia)"} | Pacote: {acc.get("roblox_package")}')
    if android_local.check_root_access():
        key = banana_config.read_installed_key()
        print(f'Banana Key: {banana_config.mask_key(key or "")}')
        mem = android_local.run_shell(
            'LIMIT=$(cat /dev/memcg/memory.limit_in_bytes 2>/dev/null || echo 0); '
            'RSS=$(awk \'/^total_rss /{print $2}\' /dev/memcg/memory.stat 2>/dev/null || echo 0); '
            'SWAP=$(awk \'/^total_swap /{print $2}\' /dev/memcg/memory.stat 2>/dev/null || echo 0); '
            'echo "limit=$((LIMIT/1048576))MB rss=$((RSS/1048576))MB swap=$((SWAP/1048576))MB"',
            as_root=True,
            timeout=10.0,
        ).decode('utf-8', errors='replace').strip()
        print(f'Memória cgroup: {mem}')
    status_file = ROOT / 'data/watchdog_status.json'
    if status_file.is_file():
        print('\nÚltimo watchdog_status.json:')
        print(status_file.read_text(encoding='utf-8', errors='replace'))
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    log_path = ROOT / 'data/watchdog_console.log'
    if not log_path.is_file():
        print(f'Log ainda não existe: {log_path}')
        return 0
    cmd = ['tail', '-n', str(args.lines)]
    if args.follow:
        cmd.append('-f')
    cmd.append(str(log_path))
    return subprocess.call(cmd)


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg_path: Path = args.config
    ok_all = True

    def check(label: str, ok: bool, detail: str) -> None:
        nonlocal ok_all
        if not ok:
            ok_all = False
        mark = 'OK' if ok else 'FALHA'
        print(f'[{mark:5s}] {label}: {detail}')

    has_root = android_local.check_root_access()
    check('Root', has_root, 'su ou /system/bin/vu funcional' if has_root else 'indisponível')

    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
        check('Config', True, str(cfg_path))
    else:
        cfg = {}
        check('Config', False, f'{cfg_path} ausente (rode: vsphone setup)')

    if has_root:
        pkgs = android_local.detect_installed_roblox_packages()
        check('Arceus X', bool(pkgs), ', '.join(pkgs) if pkgs else 'nenhum pacote instalado')
        key = banana_config.read_installed_key()
        check('Banana Key', bool(key), banana_config.mask_key(key or '') if key else 'ausente em Autoexec/text.txt')
        cas_ok = android_local.run_shell('[ -f /data/local/tmp/ClientAppSettings.json ] && echo yes || echo no', as_root=True).decode().strip() == 'yes'
        check('FFlags RAM', cas_ok, '/data/local/tmp/ClientAppSettings.json presente' if cas_ok else 'ausente (rode: vsphone optimize)')

    ps = cfg.get('panel_sync') or {}
    if ps.get('enabled') and ps.get('url'):
        base_url = panel_sync.derive_mac_base_url(str(ps.get('url') or ''))
        tok_file = ROOT / str(ps.get('token_file') or 'data/sync_token.txt')
        token = tok_file.read_text(encoding='utf-8', errors='replace').strip() if tok_file.is_file() else ''
        if base_url and token:
            try:
                req = urllib.request.Request(
                    f'{base_url}/api/telemetry/ping',
                    headers={'X-Sync-Token': token, 'Accept': 'application/json'},
                )
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    check('Painel VSPhone (Mac)', resp.status == 200, f'{base_url} (HTTP {resp.status})')
            except Exception as err:
                check('Painel VSPhone (Mac)', False, f'{base_url} inacessível ({err})')
        else:
            check('Painel VSPhone (Mac)', False, 'token ausente em data/sync_token.txt')

    return 0 if ok_all else 1


def cmd_set_panel_url(args: argparse.Namespace) -> int:
    cfg_path: Path = args.config
    cfg = ensure_config_exists(cfg_path)
    ps = cfg.setdefault('panel_sync', {})
    raw_url = (args.url or '').strip()
    if not raw_url:
        raw_url = input('Nova URL do Painel VSPhone (ex: https://xxx.trycloudflare.com ou "off"): ').strip()
    if not raw_url:
        print('ERRO: URL vazia.', file=sys.stderr)
        return 1
    if raw_url.lower() == 'off':
        ps['enabled'] = False
        cfg.setdefault('challenge', {})['use_mac'] = False
        save_config_atomic(cfg_path, cfg)
        print('[vsphone] Sincronização com o painel desativada.')
        return 0
    normalized = normalize_panel_sync_url(raw_url)
    ps['url'] = normalized
    ps['enabled'] = True
    cfg.setdefault('challenge', {})['use_mac'] = True
    save_config_atomic(cfg_path, cfg)
    print(f'[vsphone] URL do painel atualizada: {normalized}')
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    was_running = bool(_find_watchdog_pids())
    print('[update] Atualizando repositório via git pull --ff-only...')
    rc = subprocess.call(['git', '-C', str(ROOT), 'pull', '--ff-only'])
    if rc != 0:
        print('ERRO: git pull falhou. Verifique sua conexão ou alterações locais.', file=sys.stderr)
        return rc
    if android_local.check_root_access():
        pkg = login_cookie.resolve_target_package(None, args.config)
        deployed = android_local.deploy_lua_assets(ROOT / 'lua', roblox_package=pkg)
        print(f'[update] Assets Lua/FFlags atualizados: {", ".join(deployed)}')
    if was_running:
        print('[update] Reiniciando watchdog com a versão nova...')
        cmd_stop(args)
        return cmd_start(argparse.Namespace(config=args.config, foreground=False, verbose=True))
    print('[update] Atualizado com sucesso.')
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog='vsphone',
        description='Gerenciador completo de VM VSPhone no Termux (Arceus X, Cookie, Banana Hub, RAM e Watchdog).',
    )
    p.add_argument('--config', type=Path, default=DEFAULT_CONFIG_PATH, help='Caminho para monitor_termux.json')
    sub = p.add_subparsers(dest='command', required=True)

    sub.add_parser('setup', help='Wizard completo para configurar uma VM nova do zero')

    p_arceus = sub.add_parser('install-arceus', help='Baixa e instala o Arceus X (Gofile / URL / APK local)')
    p_arceus.add_argument('rest', nargs=argparse.REMAINDER)

    p_login = sub.add_parser('login', help='Injeta cookie .ROBLOSECURITY no Arceus X')
    p_login.add_argument('rest', nargs=argparse.REMAINDER)

    p_key = sub.add_parser('set-key', help='Configura a key do Banana Hub no script padrão')
    p_key.add_argument('rest', nargs=argparse.REMAINDER)

    p_purl = sub.add_parser('set-panel-url', help='Atualiza a URL do Painel VSPhone (túnel trycloudflare ou Tailscale)')
    p_purl.add_argument('url', nargs='?', default='', help='URL do túnel (ex: https://xxx.trycloudflare.com) ou "off"')

    p_opt = sub.add_parser('optimize', help='Aplica (ou restaura) o pacote completo de otimização de RAM')
    p_opt.add_argument('rest', nargs=argparse.REMAINDER)

    p_start = sub.add_parser('start', help='Inicia o watchdog (background por padrão)')
    p_start.add_argument('--foreground', '-f', action='store_true', help='Roda ao vivo no terminal')
    p_start.add_argument('--quiet', action='store_true', help='Desativa --verbose')

    sub.add_parser('stop', help='Encerra o watchdog em execução')
    sub.add_parser('status', help='Mostra PID, conta, key mascarada, RAM cgroup e último status')

    p_logs = sub.add_parser('logs', help='Exibe logs do watchdog')
    p_logs.add_argument('-n', '--lines', type=int, default=60)
    p_logs.add_argument('-f', '--follow', action='store_true')

    sub.add_parser('doctor', help='Diagnóstico de root, Arceus X, Banana Key, FFlags e painel Mac')
    sub.add_parser('update', help='Puxa atualizações do GitHub, atualiza Lua/FFlags e reinicia watchdog')
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == 'setup':
        return cmd_setup(args)
    if args.command == 'install-arceus':
        return install_arceus.main(['--config', str(args.config), *args.rest])
    if args.command == 'login':
        return login_cookie.main(['--config', str(args.config), *args.rest])
    if args.command == 'set-key':
        return banana_config.main(list(args.rest))
    if args.command == 'set-panel-url':
        return cmd_set_panel_url(args)
    if args.command == 'optimize':
        return optimize_local.main(list(args.rest))
    if args.command == 'start':
        return cmd_start(argparse.Namespace(config=args.config, foreground=args.foreground, verbose=not args.quiet))
    if args.command == 'stop':
        return cmd_stop(args)
    if args.command == 'status':
        return cmd_status(args)
    if args.command == 'logs':
        return cmd_logs(args)
    if args.command == 'doctor':
        return cmd_doctor(args)
    if args.command == 'update':
        return cmd_update(args)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())

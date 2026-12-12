#!/usr/bin/env python3
"""Aplica (ou restaura) o pacote completo de otimização de RAM no VSPhone localmente via Termux + root.

Suporta VSPhone Android 12 (su / uid=0) e Android 10 (/system/bin/vu).
Aplica:
- ClientAppSettings.json (FFlags verificadas sem debug bloat) em /data/local/tmp e ClientSettings do pacote
- Autoexec: lua/watchdog_telemetry.lua + lua/00_lite_optimizer.lua (3D OFF + FPS 12 pós-boot + setfflag + GC)
- Desativação dos componentes :personaIsolate e :isolate no pacote Roblox/Arceus X
- Debloat seguro do Android (GMS + os 4 providers dependentes juntos para evitar loop de system_server/acore)
- Limite de processos em cache (max_cached_processes=4) e opção de redução de resolução (wm size/density)
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shlex
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence

import android_local

ROOT = Path(__file__).resolve().parent

DEBLOAT_PACKAGES = (
    'com.android.vending',
    'com.android.mxLauncher3',
    'com.android.expansiontools',
    'com.google.android.apps.turbo',
    'com.google.android.tts',
    'com.android.printspooler',
    'com.google.android.apps.photos',
    'com.android.messaging',
    'com.google.android.partnersetup',
    'com.android.smspush',
    'com.android.se',
    'com.android.dialer',
    'com.android.nfc',
    'com.android.cellbroadcastreceiver',
    'com.android.traceur',
    'com.android.dynsystem',
    'com.android.managedprovisioning',
    # GMS + os 4 providers dependentes SEMPRE juntos (evita acore/permissioncontroller em loop)
    'com.google.android.gms',
    'com.google.android.gsf',
    'com.android.providers.blockednumber',
    'com.android.providers.userdictionary',
    'com.android.providers.contacts',
    'com.android.providers.calendar',
)

# Pacotes extras seguros no Android 12 (nunca toca Termux, Tailscale, SystemUI, WebView/Chrome, adbd, VSPhone core)
DEBLOAT_PACKAGES_ANDROID12_EXTRA = (
    'com.android.camera2',
    'com.android.cameraextensions',
    'com.android.gallery3d',
    'com.android.deskclock',
    'com.android.music',
    'com.android.musicfx',
    'com.android.soundrecorder',
    'com.android.soundpicker',
    'com.android.bluetooth',
    'com.android.bluetoothmidiservice',
    'com.android.dreams.basic',
    'com.android.dreams.phototable',
    'com.android.wallpaper.livepicker',
    'com.android.wallpaperbackup',
    'com.android.wallpapercropper',
    'com.android.wallpaperpicker',
    'com.vsphone.gamestores',
    'com.vsphone.toolstores',
    'com.android.appstores',
    'com.google.android.apps.restore',
    'com.google.android.feedback',
    'com.google.android.gms.setup',
    'com.google.android.gsf.login',
    'com.google.android.onetimeinitializer',
    'com.android.settings.intelligence',
    'com.android.sharedstoragebackup',
    'com.android.localtransport',
    'com.android.backupconfirm',
    'com.android.bookmarkprovider',
    'com.android.companiondevicemanager',
    'com.android.carrierconfig',
    'com.android.carrierdefaultapp',
    'com.android.hotspot2.osulogin',
    'com.android.storagemanager',
    'com.android.mms.service',
    'com.android.simappdialog',
)

ROBLOX_ISOLATE_COMPONENTS = (
    'com.roblox.client.personasdk.PersonaInitProvider',
    'com.withpersona.sdk2.inquiry.DocumentFileProvider',
    'com.withpersona.sdk2.inquiry.internal.InquiryActivity',
    'com.roblox.client.gmasdk.isolate.sandbox.GmaWebViewInitializerProvider',
)

DEFAULT_MAX_CACHED_PROCESSES = 4


def _run_text(runner: Callable[..., bytes], cmd: str, timeout: float = 35.0) -> str:
    return runner(cmd, timeout=timeout).decode('utf-8', errors='replace').strip()


def apply_optimizations(
    *,
    roblox_package: Optional[str] = None,
    lua_dir: Path = ROOT / 'lua',
    autoexec_dir: str = android_local.DEFAULT_AUTOEXEC_DIR,
    wm_size: Optional[str] = None,
    wm_density: Optional[int] = None,
    skip_debloat: bool = False,
    max_cached_processes: int = DEFAULT_MAX_CACHED_PROCESSES,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> Dict[str, Any]:
    runner = shell_fn or (lambda cmd, **kw: android_local.run_shell(cmd, as_root=True, timeout=kw.get('timeout', 40.0)))

    pkg = roblox_package
    if not pkg:
        detected = android_local.detect_installed_roblox_packages(shell_fn=runner)
        pkg = detected[0] if detected else android_local.DEFAULT_ROBLOX_PACKAGE

    sdk_raw = _run_text(runner, 'getprop ro.build.version.sdk 2>/dev/null || true', timeout=10.0)
    sdk_int = int(sdk_raw) if sdk_raw.isdigit() else 0

    # 1. Deploy de FFlags + 00_lite_optimizer.lua + watchdog_telemetry.lua
    deployed = android_local.deploy_lua_assets(
        lua_dir,
        autoexec_dir=autoexec_dir,
        roblox_package=pkg,
        shell_fn=runner,
    )
    if pkg and android_local.valid_package(pkg) and sdk_int >= 30:
        _run_text(
            runner,
            f'appops set {shlex.quote(pkg)} MANAGE_EXTERNAL_STORAGE allow >/dev/null 2>&1 || true',
            timeout=10.0,
        )

    # 2. Desativa componentes :personaIsolate e :isolate no pacote Roblox (sem matar se já desativados)
    disabled_components: List[str] = []
    if pkg and android_local.valid_package(pkg):
        pkg_dump = _run_text(
            runner,
            f'dumpsys package {shlex.quote(pkg)} 2>/dev/null | grep -E "disabledComponents:|PersonaInitProvider|GmaWebViewInitializerProvider" || true',
            timeout=15.0,
        )
        comp_cmds: List[str] = []
        for comp in ROBLOX_ISOLATE_COMPONENTS:
            if comp in pkg_dump:
                continue
            comp_cmds.append(f'pm disable {shlex.quote(pkg)}/{shlex.quote(comp)} >/dev/null 2>&1 || true')
            disabled_components.append(comp)
        if comp_cmds:
            _run_text(runner, '; '.join(comp_cmds), timeout=30.0)

    # 3. Debloat de sistema (GMS + 4 providers juntos + extras Android 12)
    debloated_count = 0
    if not skip_debloat:
        debloat_list: List[str] = list(DEBLOAT_PACKAGES)
        if sdk_int >= 31:
            debloat_list.extend(DEBLOAT_PACKAGES_ANDROID12_EXTRA)
        cmds: List[str] = []
        for p in debloat_list:
            q_p = shlex.quote(p)
            cmds.append(
                f'if pm path {q_p} >/dev/null 2>&1; then '
                f'pm disable-user --user 0 {q_p} >/dev/null 2>&1 || pm disable {q_p} >/dev/null 2>&1 || true; '
                f'am force-stop {q_p} >/dev/null 2>&1 || true; '
                f'echo OK:{p}; fi'
            )
        cmds.append('am force-stop com.android.permissioncontroller >/dev/null 2>&1 || true')
        out = _run_text(runner, '; '.join(cmds), timeout=90.0)
        debloated_count = sum(1 for ln in out.splitlines() if ln.startswith('OK:'))

    # 4. Limite de processos em cache
    if sdk_int >= 29 and max_cached_processes > 0:
        _run_text(
            runner,
            f'device_config put activity_manager max_cached_processes {int(max_cached_processes)} >/dev/null 2>&1 || true',
            timeout=15.0,
        )

    # 5. Redução opcional de superfície gráfica (wm size / wm density)
    display_applied: Dict[str, Any] = {}
    if wm_size:
        if not re.fullmatch(r'\d{3,4}x\d{3,4}', wm_size.strip()):
            raise ValueError(f'wm_size inválido: {wm_size!r} (use ex: 540x1170)')
        _run_text(runner, f'wm size {wm_size.strip()}', timeout=15.0)
        display_applied['wm_size'] = wm_size.strip()
    if wm_density is not None:
        if not (100 <= int(wm_density) <= 640):
            raise ValueError(f'wm_density inválido: {wm_density}')
        _run_text(runner, f'wm density {int(wm_density)}', timeout=15.0)
        display_applied['wm_density'] = int(wm_density)

    # 6. Leitura de cgroup para confirmar estado real de memória
    mem_stat = _run_text(
        runner,
        'LIMIT=$(cat /dev/memcg/memory.limit_in_bytes 2>/dev/null || echo 0); '
        'RSS=$(awk \'/^total_rss /{print $2}\' /dev/memcg/memory.stat 2>/dev/null || echo 0); '
        'SWAP=$(awk \'/^total_swap /{print $2}\' /dev/memcg/memory.stat 2>/dev/null || echo 0); '
        'echo "LIMIT=$LIMIT RSS=$RSS SWAP=$SWAP"',
        timeout=10.0,
    )

    return {
        'ok': True,
        'sdk_int': sdk_int,
        'roblox_package': pkg,
        'deployed': deployed,
        'disabled_components': disabled_components,
        'debloated_packages': debloated_count,
        'display': display_applied,
        'memcg': mem_stat,
    }


def restore_optimizations(
    *,
    roblox_package: Optional[str] = None,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> Dict[str, Any]:
    runner = shell_fn or (lambda cmd, **kw: android_local.run_shell(cmd, as_root=True, timeout=kw.get('timeout', 40.0)))
    all_pkgs = list(DEBLOAT_PACKAGES) + list(DEBLOAT_PACKAGES_ANDROID12_EXTRA)
    cmds = [f'pm enable {shlex.quote(p)} >/dev/null 2>&1 || true' for p in all_pkgs]
    if roblox_package and android_local.valid_package(roblox_package):
        for comp in ROBLOX_ISOLATE_COMPONENTS:
            cmds.append(f'pm enable {shlex.quote(roblox_package)}/{shlex.quote(comp)} >/dev/null 2>&1 || true')
    cmds.extend([
        'wm size reset >/dev/null 2>&1 || true',
        'wm density reset >/dev/null 2>&1 || true',
        'device_config delete activity_manager max_cached_processes >/dev/null 2>&1 || true',
    ])
    _run_text(runner, '; '.join(cmds), timeout=90.0)
    return {'ok': True, 'restored': True}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Otimizador completo de RAM para VSPhone no Termux.')
    p.add_argument('--package', default='', help='Pacote Roblox/Arceus X (auto-detecta se omitido)')
    p.add_argument('--wm-size', default='', help='Opcional: resolução reduzida (ex: 540x1170)')
    p.add_argument('--wm-density', type=int, default=None, help='Opcional: DPI reduzido (ex: 160)')
    p.add_argument('--skip-debloat', action='store_true', help='Não desativa apps do sistema (aplica apenas FFlags + Lua + isolate)')
    p.add_argument('--restore', action='store_true', help='Reverte o debloat e reseta wm size/density')
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not android_local.check_root_access():
        print('ERRO: root (su ou /system/bin/vu) indisponível neste shell.', file=sys.stderr)
        return 1
    try:
        if args.restore:
            res = restore_optimizations(roblox_package=args.package or None)
        else:
            res = apply_optimizations(
                roblox_package=args.package or None,
                wm_size=args.wm_size or None,
                wm_density=args.wm_density,
                skip_debloat=args.skip_debloat,
            )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    except Exception as err:
        print(f'ERRO: {err}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

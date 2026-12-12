#!/usr/bin/env python3
"""Baixa (Gofile / URL direta / APK local) e instala o Arceus X via Termux + root no VSPhone."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

import android_local

DEFAULT_GOFILE_URL = 'https://gofile.io/d/G4ADIkEC'
GOFILE_ACCOUNTS_API = 'https://api.gofile.io/accounts'
GOFILE_CONTENTS_API = 'https://api.gofile.io/contents'
USER_AGENT = 'Mozilla/5.0 (Linux; Android 12; VSPhone) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36'
MIN_APK_BYTES = 5 * 1024 * 1024  # 5 MB

_GOFILE_ID_RE = re.compile(r'gofile\.io/d/([A-Za-z0-9_-]+)', re.I)


def extract_gofile_content_id(url: str) -> Optional[str]:
    m = _GOFILE_ID_RE.search((url or '').strip())
    return m.group(1) if m else None


def is_valid_apk_file(path: Path, *, min_bytes: int = MIN_APK_BYTES) -> Tuple[bool, str]:
    if not path.is_file():
        return False, f'Arquivo não encontrado: {path}'
    size = path.stat().st_size
    if size < min_bytes:
        return False, f'Arquivo muito pequeno ({size} bytes; mínimo esperado {min_bytes} bytes)'
    with path.open('rb') as fh:
        magic = fh.read(4)
    if magic != b'PK\x03\x04':
        return False, f'Cabeçalho inválido (esperado ZIP/APK PK\\x03\\x04, encontrado {magic!r})'
    return True, f'OK ({size / (1024 * 1024):.1f} MB)'


def _json_request(
    url: str,
    *,
    method: str = 'GET',
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 25.0,
) -> Dict[str, Any]:
    req_headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
    if headers:
        req_headers.update(headers)
    data = b'' if method.upper() == 'POST' else None
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode('utf-8', errors='replace')
    parsed = json.loads(raw) if raw.strip() else {}
    if not isinstance(parsed, dict):
        raise RuntimeError(f'Resposta inesperada de {url}')
    return parsed


def _pick_best_apk_from_gofile_data(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    children = data.get('children')
    if not isinstance(children, dict):
        children = data.get('contents')
    if not isinstance(children, dict):
        return None
    candidates: List[Dict[str, Any]] = []
    for item in children.values():
        if not isinstance(item, dict):
            continue
        if item.get('type') not in (None, 'file'):
            continue
        name = str(item.get('name') or '')
        link = str(item.get('link') or '')
        if not link:
            continue
        if name.lower().endswith('.apk') or '.apk' in link.lower():
            candidates.append(item)
    if not candidates:
        return None
    # Prefere o arquivo .apk mais recente, maior e com sufixo 1.apk em caso de empate
    candidates.sort(
        key=lambda it: (
            'arceus' in str(it.get('name') or '').lower() or 'noka' in str(it.get('name') or '').lower(),
            int(it.get('createTime') or 0),
            int(it.get('size') or 0),
            str(it.get('name') or '').lower().endswith(' 1.apk') or str(it.get('name') or '').lower().endswith('_1.apk'),
        ),
        reverse=True,
    )
    return candidates[0]


def resolve_gofile_apk(
    gofile_url: str,
    *,
    website_token: Optional[str] = None,
    api_token: Optional[str] = None,
    request_fn: Callable[..., Dict[str, Any]] = _json_request,
) -> Tuple[str, str, str]:
    """Resolve (download_url, filename, account_token) via API oficial do Gofile."""
    content_id = extract_gofile_content_id(gofile_url)
    if not content_id:
        raise ValueError(f'Link Gofile inválido: {gofile_url}')

    token = (api_token or os.environ.get('GOFILE_TOKEN') or '').strip()
    if not token:
        acc_resp = request_fn(GOFILE_ACCOUNTS_API, method='POST', timeout=20.0)
        token = str(((acc_resp.get('data') or {}).get('token')) or '').strip()
        if not token:
            raise RuntimeError(f'Gofile não retornou token de convidado (status={acc_resp.get("status")})')

    headers: Dict[str, str] = {'Authorization': f'Bearer {token}'}
    wt = (website_token or os.environ.get('GOFILE_WT') or '').strip()
    if wt:
        headers['X-Website-Token'] = wt

    content_url = f'{GOFILE_CONTENTS_API}/{urllib.parse.quote(content_id)}'
    try:
        res = request_fn(content_url, method='GET', headers=headers, timeout=25.0)
    except urllib.error.HTTPError as err:
        body_detail = ''
        try:
            body_detail = err.read().decode('utf-8', errors='replace').strip()
        except Exception:
            pass
        if err.code == 401 and 'notPremium' in body_detail:
            raise RuntimeError(
                'Gofile retornou HTTP 401 (error-notPremium): a API pública do Gofile agora exige conta Premium. '
                'Coloque o .apk em /sdcard/Download/ e rode "vsphone install-arceus --scan-downloads" '
                '(ou "--apk /sdcard/Download/<arquivo>.apk").'
            ) from err
        raise RuntimeError(
            f'Gofile retornou HTTP {err.code}'
            f'{f" ({body_detail[:120]})" if body_detail else ""}. '
            f'Coloque o .apk em /sdcard/Download/ e rode "vsphone install-arceus --scan-downloads".'
        ) from err

    if str(res.get('status') or '').lower() != 'ok':
        raise RuntimeError(
            f'Gofile retornou status={res.get("status")!r}. '
            f'Baixe o APK pelo navegador da VM para /sdcard/Download/ e rode "vsphone install-arceus --scan-downloads".'
        )

    data = res.get('data') or {}
    apk_entry = _pick_best_apk_from_gofile_data(data)
    if not apk_entry:
        raise RuntimeError('Nenhum arquivo .apk encontrado dentro da pasta do Gofile.')

    return str(apk_entry['link']), str(apk_entry.get('name') or 'ArceusX.apk'), token


def download_file(
    url: str,
    dest: Path,
    *,
    cookie_token: str = '',
    extra_headers: Optional[Dict[str, str]] = None,
    progress: bool = True,
    timeout: float = 120.0,
) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    headers = {'User-Agent': USER_AGENT}
    if cookie_token:
        headers['Cookie'] = f'accountToken={cookie_token}'
        headers['Authorization'] = f'Bearer {cookie_token}'
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    tmp = dest.with_suffix(dest.suffix + '.part')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open('wb') as out:
            total_raw = resp.headers.get('Content-Length')
            total = int(total_raw) if total_raw and total_raw.isdigit() else 0
            downloaded = 0
            last_pct = -1
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                if progress and total > 0:
                    pct = int((downloaded * 100) / total)
                    if pct >= last_pct + 5 or pct == 100:
                        last_pct = pct
                        mb_done = downloaded / (1024 * 1024)
                        mb_tot = total / (1024 * 1024)
                        print(f'\r[arceus] Baixando: {mb_done:.1f}/{mb_tot:.1f} MB ({pct}%)', end='', flush=True)
        if progress:
            print('', flush=True)
        os.replace(tmp, dest)
        return dest
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def find_local_download_apk(
    search_dirs: Tuple[str, ...] = ('/sdcard/Download', '/storage/emulated/0/Download'),
    *,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> Optional[Path]:
    found: List[Path] = []
    for d in search_dirs:
        p = Path(d)
        if not p.is_dir():
            continue
        try:
            for item in p.iterdir():
                if item.is_file() and item.suffix.lower() == '.apk':
                    found.append(item)
        except OSError:
            continue
    if found:
        found.sort(
            key=lambda f: (
                'arceus' in f.name.lower() or 'roblox' in f.name.lower() or 'noka' in f.name.lower(),
                f.stat().st_mtime,
            ),
            reverse=True,
        )
        return found[0]

    # Fallback via root em /data/media/0/Download (no Android 12, Termux sem MANAGE_EXTERNAL_STORAGE pode ver /sdcard/Download vazio)
    if shell_fn is not None or android_local.check_root_access():
        runner = shell_fn or (lambda cmd, **kw: android_local.run_shell(cmd, as_root=True, timeout=kw.get('timeout', 10.0)))
        try:
            out = runner(
                'ls -1t /data/media/0/Download/*.apk /data/media/0/Download/*.APK 2>/dev/null || true',
                timeout=10.0,
            ).decode('utf-8', errors='replace')
            root_found = [Path(ln.strip()) for ln in out.splitlines() if ln.strip()]
            if root_found:
                root_found.sort(
                    key=lambda f: ('arceus' in f.name.lower() or 'roblox' in f.name.lower() or 'noka' in f.name.lower()),
                    reverse=True,
                )
                return root_found[0]
        except Exception:
            pass
    return None


def _list_all_packages(runner: Callable[..., bytes]) -> List[str]:
    try:
        out = runner('pm list packages 2>/dev/null || true', timeout=15.0).decode('utf-8', errors='replace')
    except Exception:
        return []
    pkgs: List[str] = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith('package:'):
            pkg = line[len('package:'):].strip()
            if android_local.valid_package(pkg):
                pkgs.append(pkg)
    return pkgs


def _filter_roblox_packages(all_packages: List[str]) -> List[str]:
    installed_set = set(all_packages)
    preferred_order = ('free.noka9', 'com.roblox.client', 'free.noka10', 'free.noka11', 'free.noka12')
    result: List[str] = [p for p in preferred_order if p in installed_set]
    for pkg in sorted(installed_set):
        if pkg in result:
            continue
        low = pkg.lower()
        if low.startswith('free.noka') or 'roblox' in low or 'arceus' in low:
            result.append(pkg)
    return result


def install_apk_via_root(
    apk_path: Path,
    *,
    shell_fn: Optional[Callable[..., bytes]] = None,
    min_bytes: int = MIN_APK_BYTES,
) -> Dict[str, Any]:
    if apk_path.is_file():
        ok, msg = is_valid_apk_file(apk_path, min_bytes=min_bytes)
        if not ok:
            raise ValueError(f'APK inválido: {msg}')
    elif not str(apk_path).startswith(('/sdcard/', '/storage/emulated/0/', '/data/media/0/')):
        raise ValueError(f'APK inválido: Arquivo não encontrado: {apk_path}')

    runner = shell_fn or (lambda cmd, **kw: android_local.run_shell(cmd, as_root=True, timeout=kw.get('timeout', 180.0)))
    before_all = set(_list_all_packages(runner))
    before_roblox = set(_filter_roblox_packages(list(before_all)))

    tmp_remote = f'/data/local/tmp/_vs_arceus_{os.getpid()}.apk'
    resolve_src = android_local.shell_resolve_storage_var('_APK_SRC', str(apk_path))
    q_dst = shlex.quote(tmp_remote)
    try:
        runner(f'{resolve_src} cp -f "$_APK_SRC" {q_dst} && chmod 644 {q_dst}', timeout=60.0)
        try:
            out = runner(f'pm install -r -g {q_dst} 2>&1', timeout=180.0).decode('utf-8', errors='replace').strip()
        except RuntimeError:
            out = runner(f'pm install -r {q_dst} 2>&1', timeout=180.0).decode('utf-8', errors='replace').strip()
        if 'Success' not in out:
            raise RuntimeError(f'pm install falhou: {out}')
    finally:
        try:
            runner(f'rm -f {q_dst}', timeout=15.0)
        except Exception:
            pass

    after_all = _list_all_packages(runner)
    after_roblox = _filter_roblox_packages(after_all)
    newly_added_roblox = [p for p in after_roblox if p not in before_roblox]
    newly_added_any = [p for p in sorted(set(after_all) - before_all)]
    if newly_added_roblox:
        detected_pkg = newly_added_roblox[0]
    elif newly_added_any:
        detected_pkg = newly_added_any[0]
    elif after_roblox:
        detected_pkg = after_roblox[0]
    else:
        detected_pkg = android_local.DEFAULT_ROBLOX_PACKAGE
    return {
        'ok': True,
        'apk_path': str(apk_path),
        'package': detected_pkg,
        'installed_packages': after_roblox or newly_added_any,
    }


def update_config_package(cfg_path: Path, pkg: str, *, gofile_url: Optional[str] = None) -> bool:
    if not cfg_path.is_file() or not android_local.valid_package(pkg):
        return False
    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    changed = False
    accounts = cfg.get('accounts')
    if isinstance(accounts, dict):
        default_alias = cfg.get('default_account') or next(iter(accounts), None)
        if default_alias and isinstance(accounts.get(default_alias), dict):
            if accounts[default_alias].get('roblox_package') != pkg:
                accounts[default_alias]['roblox_package'] = pkg
                changed = True
    if gofile_url:
        arceus_cfg = cfg.setdefault('arceus', {})
        if arceus_cfg.get('gofile_url') != gofile_url:
            arceus_cfg['gofile_url'] = gofile_url
            changed = True
    if changed:
        tmp = cfg_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        os.replace(tmp, cfg_path)
    return changed


def install_arceus(
    *,
    url: str = DEFAULT_GOFILE_URL,
    apk_path: Optional[Path] = None,
    cfg_path: Optional[Path] = None,
    keep_apk: bool = False,
    website_token: Optional[str] = None,
    api_token: Optional[str] = None,
    shell_fn: Optional[Callable[..., bytes]] = None,
    min_bytes: int = MIN_APK_BYTES,
) -> Dict[str, Any]:
    downloaded_tmp: Optional[Path] = None
    target_apk: Optional[Path] = apk_path
    try:
        if target_apk is None:
            dl_dir = Path(tempfile.gettempdir()) / 'vsphone_arceus'
            if extract_gofile_content_id(url):
                print(f'[arceus] Consultando Gofile: {url}')
                dl_url, fname, token = resolve_gofile_apk(
                    url,
                    website_token=website_token,
                    api_token=api_token,
                )
                print(f'[arceus] APK encontrado no Gofile: {fname}')
                downloaded_tmp = dl_dir / fname
                download_file(dl_url, downloaded_tmp, cookie_token=token, progress=True)
                target_apk = downloaded_tmp
            else:
                print(f'[arceus] Baixando APK direto: {url}')
                downloaded_tmp = dl_dir / 'ArceusX.apk'
                download_file(url, downloaded_tmp, progress=True)
                target_apk = downloaded_tmp

        print(f'[arceus] Instalando {target_apk} via pm install...')
        res = install_apk_via_root(target_apk, shell_fn=shell_fn, min_bytes=min_bytes)
        if cfg_path is not None:
            update_config_package(
                cfg_path,
                res['package'],
                gofile_url=url if extract_gofile_content_id(url) else None,
            )
        print(f'[arceus] Instalado com sucesso! Pacote detectado: {res["package"]}')
        return res
    finally:
        if downloaded_tmp is not None and not keep_apk:
            downloaded_tmp.unlink(missing_ok=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Baixa e instala o Arceus X no VSPhone via Termux.')
    p.add_argument('--url', default=DEFAULT_GOFILE_URL, help=f'URL direta do .apk ou link Gofile (padrão: {DEFAULT_GOFILE_URL})')
    p.add_argument('--apk', type=Path, default=None, help='Caminho para um .apk já baixado (ex: /sdcard/Download/ArceusX.apk)')
    p.add_argument('--scan-downloads', action='store_true', help='Usa o .apk mais recente encontrado em /sdcard/Download')
    p.add_argument('--config', type=Path, default=Path(__file__).resolve().parent / 'monitor_termux.json', help='monitor_termux.json a atualizar')
    p.add_argument('--keep-apk', action='store_true', help='Mantém o APK baixado em disco após instalar')
    p.add_argument('--gofile-wt', default='', help='Opcional: header X-Website-Token do Gofile')
    p.add_argument('--gofile-token', default='', help='Opcional: token de conta Gofile Premium (ou env GOFILE_TOKEN)')
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not android_local.check_root_access():
        print('ERRO: root (su ou /system/bin/vu) indisponível neste shell.', file=sys.stderr)
        return 1

    apk = args.apk
    if apk is None and args.scan_downloads:
        apk = find_local_download_apk()
        if apk is None:
            print('ERRO: nenhum arquivo .apk encontrado em /sdcard/Download.', file=sys.stderr)
            return 1
        print(f'[arceus] APK local encontrado: {apk}')

    try:
        install_arceus(
            url=args.url,
            apk_path=apk,
            cfg_path=args.config,
            keep_apk=args.keep_apk,
            website_token=args.gofile_wt or None,
            api_token=args.gofile_token or None,
        )
        return 0
    except Exception as err:
        print(f'ERRO: {err}', file=sys.stderr)
        fallback = find_local_download_apk()
        if apk is None and fallback is not None:
            print(f'Dica: encontrei um APK local em {fallback}. Você pode instalar com:', file=sys.stderr)
            print(f'  vsphone install-arceus --apk {shlex.quote(str(fallback))}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

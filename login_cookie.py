#!/usr/bin/env python3
"""Injeta cookie .ROBLOSECURITY no WebView + appStorage.json + shared_prefs/prefs.xml do Arceus X no Termux."""
from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import shlex
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional
import xml.etree.ElementTree as ET

import android_local
import panel_sync

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / 'monitor_termux.json'


def normalize_cookie(raw: str) -> str:
    cookie = (raw or '').strip()
    if cookie.lower().startswith('.roblosecurity='):
        cookie = cookie.split('=', 1)[1].strip()
    if cookie.startswith('"') and cookie.endswith('"') and len(cookie) > 2:
        cookie = cookie[1:-1].strip()
    return cookie


class CookieRejectedError(ValueError):
    """Cookie rejeitado definitivamente pela API Roblox (HTTP 401/403 ou sessão inválida)."""

    def __init__(self, message: str, *, http_status: Optional[int] = None) -> None:
        super().__init__(message)
        self.http_status = http_status


def verify_cookie_api(cookie: str, *, timeout: float = 15.0) -> Dict[str, str]:
    req = urllib.request.Request(
        'https://users.roblox.com/v1/users/authenticated',
        headers={'Cookie': f'.ROBLOSECURITY={cookie}', 'Accept': 'application/json'},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            user = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as err:
        detail = ''
        try:
            body = json.loads(err.read().decode('utf-8', errors='replace'))
            errors = body.get('errors') if isinstance(body, dict) else None
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                e0 = errors[0]
                code = e0.get('code')
                sub = e0.get('subcode')
                msg = str(e0.get('message') or '').strip()
                parts = [p for p in (f'code={code}' if code is not None else '', f'subcode={sub}' if sub is not None else '', msg) if p]
                if parts:
                    detail = f' ({", ".join(parts)})'
        except Exception:
            detail = ''
        msg = f'Cookie rejeitado pela API Roblox (HTTP {err.code}){detail}.'
        if err.code in (401, 403):
            raise CookieRejectedError(msg, http_status=int(err.code)) from err
        raise ValueError(msg) from err
    uid = str(user.get('id') or '').strip()
    uname = str(user.get('name') or '').strip()
    dname = str(user.get('displayName') or uname).strip()
    if not uid or not uname:
        raise ValueError('Resposta inesperada da API Roblox ao validar o cookie.')
    return {'id': uid, 'name': uname, 'displayName': dname}


_STALE_APPSTORAGE_EXACT = frozenset({
    'accountblob',
    'accountswitchermetadatamap',
    'previousaccountslist',
    'weblogin',
    'browsertrackerid',
    'credentialvalue',
    'authtoken',
    'sessiontoken',
})


def _is_stale_session_key(key: str) -> bool:
    low = (key or '').strip().lower()
    return (
        low in _STALE_APPSTORAGE_EXACT
        or low.startswith('accountswitcher')
        or low.endswith('accountblob')
        or 'roblosecurity' in low
    )


def _is_stale_pref_key(name: str) -> bool:
    low = (name or '').strip().lower()
    return (
        low in (
            'accountblob',
            'account_blob',
            'weblogin',
            'web_login',
            'authtoken',
            'auth_token',
            'sessiontoken',
            'session_token',
            'browsertrackerid',
            'browser_tracker_id',
        )
        or low.startswith('accountswitcher')
        or low.startswith('account_switcher')
        or low.startswith('previousaccounts')
        or low.startswith('previous_accounts')
        or 'roblosecurity' in low
    )


def _bootstrap_webview_cookies_db(
    pkg: str,
    db_path: str,
    runner: Callable[..., bytes],
    *,
    wait_seconds: float = 40.0,
) -> bool:
    """Se o app nunca foi aberto, inicia rapidamente para o WebView criar o SQLite Cookies."""
    q_db = shlex.quote(db_path)
    exists = runner(f'[ -f {q_db} ] && echo yes || echo no', timeout=10.0).decode('utf-8', errors='replace').strip()
    if exists == 'yes':
        return True
    print(f'[login] Banco Cookies ainda não existe em {pkg}; abrindo app para inicializar WebView...')
    runner(f'monkey -p {shlex.quote(pkg)} -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1 || true', timeout=15.0)
    deadline = time.monotonic() + max(5.0, wait_seconds)
    while time.monotonic() < deadline:
        time.sleep(1.5)
        exists = runner(f'[ -f {q_db} ] && echo yes || echo no', timeout=10.0).decode('utf-8', errors='replace').strip()
        if exists == 'yes':
            time.sleep(1.0)
            return True
    return False


def _ensure_cookies_table(db_file: Path) -> None:
    """Garante schema compatível com Chromium WebView caso o arquivo precise ser criado do zero."""
    con = sqlite3.connect(str(db_file))
    try:
        cols = [r[1] for r in con.execute('PRAGMA table_info(cookies)').fetchall()]
        if cols:
            return
        con.execute(
            '''
            CREATE TABLE IF NOT EXISTS cookies (
                creation_utc INTEGER NOT NULL,
                host_key TEXT NOT NULL,
                top_frame_site_key TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL,
                value TEXT NOT NULL,
                encrypted_value BLOB NOT NULL DEFAULT X'',
                path TEXT NOT NULL,
                expires_utc INTEGER NOT NULL,
                is_secure INTEGER NOT NULL,
                is_httponly INTEGER NOT NULL,
                last_access_utc INTEGER NOT NULL,
                has_expires INTEGER NOT NULL,
                is_persistent INTEGER NOT NULL,
                priority INTEGER NOT NULL,
                samesite INTEGER NOT NULL,
                source_scheme INTEGER NOT NULL,
                source_port INTEGER NOT NULL,
                is_same_party INTEGER NOT NULL DEFAULT 0,
                last_update_utc INTEGER NOT NULL DEFAULT 0
            )
            '''
        )
        con.commit()
    finally:
        con.close()


def inject_cookie_into_package(
    pkg: str,
    cookie: str,
    *,
    user_info: Optional[Dict[str, str]] = None,
    cfg_path: Optional[Path] = DEFAULT_CONFIG_PATH,
    alias: Optional[str] = None,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> Dict[str, str]:
    if not android_local.valid_package(pkg):
        raise ValueError(f'Pacote inválido: {pkg!r}')
    clean_cookie = normalize_cookie(cookie)
    if not clean_cookie:
        raise ValueError('Cookie vazio.')

    user = user_info or verify_cookie_api(clean_cookie)
    uid = user['id']
    uname = user['name']
    dname = user.get('displayName') or uname
    print(f'[login] Cookie válido: {uname} (id={uid})')

    runner = shell_fn or (lambda cmd, **kw: android_local.run_shell(cmd, as_root=True, timeout=kw.get('timeout', 20.0)))
    pkg_dir = f'/data/data/{pkg}'
    db_dir = f'{pkg_dir}/app_webview/Default'
    db_path = f'{db_dir}/Cookies'
    st_path = f'{pkg_dir}/files/appData/LocalStorage/appStorage.json'
    pf_path = f'{pkg_dir}/shared_prefs/prefs.xml'

    has_db = _bootstrap_webview_cookies_db(pkg, db_path, runner)
    runner(f'am force-stop {shlex.quote(pkg)}', timeout=15.0)
    owner = runner(f'stat -c %u:%g {shlex.quote(pkg_dir)}', timeout=10.0).decode('utf-8', errors='replace').strip()
    if not owner or ':' not in owner:
        raise RuntimeError(f'Não foi possível ler uid:gid de {pkg_dir}; o pacote {pkg} está instalado?')

    with tempfile.TemporaryDirectory(prefix='vs_login_') as tmpdir:
        tmp_root = Path(tmpdir)
        os.chmod(tmp_root, 0o700)
        tmp_db = tmp_root / 'cookies_tmp.db'
        tmp_st = tmp_root / 'appstorage_tmp.json'
        tmp_pf = tmp_root / 'prefs_tmp.xml'

        if has_db:
            runner(f'cp {shlex.quote(db_path)} {shlex.quote(str(tmp_db))} && chmod 666 {shlex.quote(str(tmp_db))}')
        else:
            print(
                '[login] Aviso: WebView ainda não criou o banco Cookies nativo; criando SQLite inicial. '
                'Se o app abrir deslogado na primeira vez, abra o Arceus até a tela de login e rode "vsphone login" novamente.'
            )
        _ensure_cookies_table(tmp_db)

        has_st = (
            runner(
                f'[ -f {shlex.quote(st_path)} ] && cp {shlex.quote(st_path)} {shlex.quote(str(tmp_st))} '
                f'&& chmod 666 {shlex.quote(str(tmp_st))} && echo yes || echo no'
            )
            .decode('utf-8', errors='replace')
            .strip()
            == 'yes'
        )
        has_pf = (
            runner(
                f'[ -f {shlex.quote(pf_path)} ] && cp {shlex.quote(pf_path)} {shlex.quote(str(tmp_pf))} '
                f'&& chmod 666 {shlex.quote(str(tmp_pf))} && echo yes || echo no'
            )
            .decode('utf-8', errors='replace')
            .strip()
            == 'yes'
        )

        con = sqlite3.connect(str(tmp_db))
        try:
            cols = [r[1] for r in con.execute('PRAGMA table_info(cookies)').fetchall()]
            now_us = (int(time.time()) + 11644473600) * 1000000
            exp_us = (int(time.time()) + 365 * 86400 + 11644473600) * 1000000
            defaults: Dict[str, Any] = {
                'creation_utc': now_us,
                'host_key': '.roblox.com',
                'top_frame_site_key': '',
                'name': '.ROBLOSECURITY',
                'value': clean_cookie,
                'encrypted_value': b'',
                'path': '/',
                'expires_utc': exp_us,
                'is_secure': 1,
                'is_httponly': 1,
                'last_access_utc': now_us,
                'has_expires': 1,
                'is_persistent': 1,
                'priority': 1,
                'samesite': -1,
                'source_scheme': 2,
                'source_port': 443,
                'is_same_party': 0,
                'last_update_utc': now_us,
            }
            # Remove todos os cookies antigos da Roblox/rbxcdn para evitar mistura de RBXEventTrackerV2/RBXSessionTracker entre contas.
            con.execute("DELETE FROM cookies WHERE host_key LIKE '%roblox.com' OR host_key LIKE '%rbxcdn.com'")
            con.execute(
                f"INSERT INTO cookies ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [defaults.get(c, 0) for c in cols],
            )
            con.commit()
        finally:
            con.close()

        if has_st:
            try:
                st = json.loads(tmp_st.read_text(encoding='utf-8', errors='replace') or '{}')
            except ValueError:
                st = {}
            if not isinstance(st, dict):
                st = {}
            for stale_key in [k for k in list(st.keys()) if _is_stale_session_key(k)]:
                st.pop(stale_key, None)
            st['UserId'] = uid
            st['Username'] = uname
            st['DisplayName'] = dname
            tmp_st.write_text(json.dumps(st, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')

        if has_pf:
            try:
                root = ET.fromstring(tmp_pf.read_text(encoding='utf-8', errors='replace'))
            except ET.ParseError:
                root = ET.Element('map')
        else:
            root = ET.Element('map')

        for e in list(root):
            if _is_stale_pref_key(e.attrib.get('name', '')):
                root.remove(e)

        def set_pref(tag: str, name: str, val: str) -> None:
            for e in list(root):
                if e.attrib.get('name') == name:
                    root.remove(e)
            el = ET.SubElement(root, tag, {'name': name})
            if tag == 'string':
                el.text = val
            else:
                el.attrib['value'] = val

        set_pref('long', 'userid_long', uid)
        set_pref('string', 'username', uname)
        set_pref('string', 'displayName', dname)
        pref_lines = ['<?xml version="1.0" encoding="utf-8" standalone="yes" ?>', '<map>']
        for child in list(root):
            pref_lines.append('    ' + ET.tostring(child, encoding='unicode').strip())
        pref_lines.append('</map>')
        tmp_pf.write_text('\n'.join(pref_lines) + '\n', encoding='utf-8')

        q_owner = shlex.quote(owner)
        stale_dirs = ' '.join(
            shlex.quote(p)
            for p in (
                f'{db_dir}/Local Storage',
                f'{db_dir}/Session Storage',
                f'{db_dir}/IndexedDB',
                f'{db_dir}/Cache',
                f'{db_dir}/Code Cache',
                f'{db_dir}/Shared Dictionary',
                f'{pkg_dir}/cache/http',
            )
        )
        runner(
            f'mkdir -p {shlex.quote(db_dir)} '
            f'&& rm -rf {stale_dirs} {shlex.quote(pkg_dir)}/cache/ContentProvider_* 2>/dev/null || true; '
            f'cp {shlex.quote(str(tmp_db))} {shlex.quote(db_path)} '
            f'&& rm -f {shlex.quote(db_path)}-journal {shlex.quote(db_path)}-wal {shlex.quote(db_path)}-shm '
            f'&& chown -R {q_owner} {shlex.quote(pkg_dir + "/app_webview")} && chmod 600 {shlex.quote(db_path)}'
        )
        if has_st:
            runner(
                f'cp {shlex.quote(str(tmp_st))} {shlex.quote(st_path)} '
                f'&& chown {q_owner} {shlex.quote(st_path)} && chmod 600 {shlex.quote(st_path)}'
            )
        runner(
            f'mkdir -p {shlex.quote(pkg_dir + "/shared_prefs")} '
            f'&& cp {shlex.quote(str(tmp_pf))} {shlex.quote(pf_path)} '
            f'&& chown {q_owner} {shlex.quote(pkg_dir + "/shared_prefs")} {shlex.quote(pf_path)} '
            f'&& chmod 771 {shlex.quote(pkg_dir + "/shared_prefs")} && chmod 660 {shlex.quote(pf_path)}'
        )

    if cfg_path is not None and cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            changed = False
            accounts = cfg.get('accounts') or {}
            target_alias = alias if (alias and isinstance(accounts.get(alias), dict)) else None
            if target_alias is None:
                pkg_matches = [
                    a for a, a_cfg in accounts.items()
                    if isinstance(a_cfg, dict) and str(a_cfg.get('roblox_package') or '').strip() == pkg
                ]
                if len(pkg_matches) == 1:
                    target_alias = pkg_matches[0]
            if target_alias is None:
                target_alias = cfg.get('default_account') or next(iter(accounts), None)
            if target_alias and isinstance(accounts.get(target_alias), dict):
                acc = accounts[target_alias]
                if acc.get('roblox_package') != pkg:
                    acc['roblox_package'] = pkg
                    changed = True
                if acc.get('username') != uname:
                    acc['username'] = uname
                    changed = True
            if changed:
                tmp_cfg = cfg_path.with_suffix('.json.tmp')
                tmp_cfg.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
                os.replace(tmp_cfg, cfg_path)
                print(f'[login] monitor_termux.json atualizado: {pkg} -> {uname}')
        except Exception as err:
            print(f'[login] Aviso: não foi possível atualizar monitor_termux.json ({err})')

    print(f'[login] Pronto! {uname} (id={uid}) injetado em {pkg}.')
    return user


def resolve_target_package(explicit_pkg: Optional[str], cfg_path: Path) -> str:
    if explicit_pkg:
        return explicit_pkg.strip()
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            accounts = cfg.get('accounts') or {}
            default_alias = cfg.get('default_account') or next(iter(accounts), None)
            if default_alias and isinstance(accounts.get(default_alias), dict):
                pkg = str(accounts[default_alias].get('roblox_package') or '').strip()
                if android_local.valid_package(pkg):
                    return pkg
        except Exception:
            pass
    detected = android_local.detect_installed_roblox_packages()
    if detected:
        return detected[0]
    return android_local.DEFAULT_ROBLOX_PACKAGE


def pull_cookie_using_config(
    cfg_path: Path,
    *,
    username: str = '',
) -> Dict[str, Any]:
    if not cfg_path.is_file():
        raise ValueError(f'Configuração ausente: {cfg_path}. Rode "vsphone setup" primeiro.')
    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    ps = cfg.setdefault('panel_sync', {})
    base_url = panel_sync.derive_mac_base_url(str(ps.get('url') or ''))
    token_file = Path(str(ps.get('token_file') or 'data/sync_token.txt'))
    if not token_file.is_absolute():
        token_file = cfg_path.resolve().parent / token_file
    token = token_file.read_text(encoding='utf-8', errors='replace').strip() if token_file.is_file() else ''
    vm_label = str(ps.get('vm_label') or '').strip()
    if vm_label.upper() == 'AUTO':
        vm_label = ''
    pulled = panel_sync.pull_cookie_from_panel(base_url, token, vm_label=vm_label, username=username)
    assigned_vm = str(pulled.get('vm_label') or '').strip()
    if assigned_vm and assigned_vm != str(ps.get('vm_label') or '').strip():
        ps['vm_label'] = assigned_vm
        tmp = cfg_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        os.replace(tmp, cfg_path)
    return pulled


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Injeta cookie .ROBLOSECURITY no Arceus X/Roblox na VM VSPhone.')
    p.add_argument('package', nargs='?', default=None, help='Pacote alvo (opcional; detecta automaticamente)')
    p.add_argument('--config', type=Path, default=DEFAULT_CONFIG_PATH, help='Caminho para monitor_termux.json')
    p.add_argument('--from-panel', action='store_true', help='Puxa o próximo clone livre (ou --username) direto do Painel VSPhone via Tailscale')
    p.add_argument('--username', default='', help='Usado com --from-panel para puxar uma conta específica')
    p.add_argument('--cookie-file', type=Path, default=None, help='Lê o cookie de um arquivo local em vez do prompt')
    p.add_argument('--stdin', action='store_true', help='Lê o cookie via stdin (útil para pipe)')
    p.add_argument('--echo', action='store_true', help='Exibe o cookie ao colar no terminal (padrão: oculto)')
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not android_local.check_root_access():
        print('ERRO: root (su ou /system/bin/vu) indisponível neste shell.', file=sys.stderr)
        return 1

    pkg = resolve_target_package(args.package, args.config)
    print(f'[login] Pacote alvo: {pkg}')

    try:
        if args.from_panel:
            acc = pull_cookie_using_config(args.config, username=args.username)
            print(f'[login] Conta recebida do Painel VSPhone: {acc["username"]} (VM={acc.get("vm_label")})')
            raw_cookie = str(acc['cookies'])
        elif args.cookie_file is not None:
            raw_cookie = args.cookie_file.read_text(encoding='utf-8', errors='replace').strip()
        elif args.stdin:
            raw_cookie = sys.stdin.read().strip()
        elif args.echo:
            raw_cookie = input('Cole o cookie .ROBLOSECURITY e aperte Enter: ').strip()
        else:
            raw_cookie = getpass.getpass('Cole o cookie .ROBLOSECURITY (entrada oculta) e aperte Enter: ').strip()

        inject_cookie_into_package(pkg, raw_cookie, cfg_path=args.config)
        return 0
    except Exception as err:
        print(f'ERRO: {err}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

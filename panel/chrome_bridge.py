"""Ponte local (127.0.0.1) entre o Painel VSPhone e a extensão Chrome de cookies Roblox.

Permite:
- Receber automaticamente o cookie `.ROBLOSECURITY` (inclusive HttpOnly) assim que o Roblox loga no Chrome.
- Solicitar leitura imediata do cookie ativo (`pull_cookie`).
- Apagar todos os cookies/storage locais de `roblox.com` sem chamar `/v2/logout` (`clear_roblox_cookies`),
  preservando o `.ROBLOSECURITY` salvo válido para as VMs VSPhone e abrindo a próxima criação de conta.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set
from urllib.parse import urlparse

from panel.store import TZ

PANEL_ROOT = Path(__file__).resolve().parent
DEFAULT_EXTENSION_DIR = PANEL_ROOT / 'chrome_extension'


def _now_iso() -> str:
    return dt.datetime.now(TZ).isoformat(timespec='seconds')


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def ensure_bridge_token(token_path: Path) -> str:
    token_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(token_path.parent, 0o700)
    except OSError:
        pass
    if token_path.is_file():
        existing = token_path.read_text(encoding='utf-8', errors='replace').strip()
        if len(existing) >= 16:
            return existing
    tok = secrets.token_urlsafe(32)
    token_path.write_text(tok + '\n', encoding='utf-8')
    try:
        os.chmod(token_path, 0o600)
    except OSError:
        pass
    return tok


def write_extension_bridge_config(
    extension_dir: Path,
    *,
    port: int,
    bridge_token: str,
) -> Path:
    """Grava `bridge_config.json` (gitignored, 0600) dentro da extensão local do Chrome."""
    ext_dir = Path(extension_dir)
    ext_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = ext_dir / 'bridge_config.json'
    payload = {
        'panel_url': f'http://127.0.0.1:{int(port)}',
        'bridge_token': bridge_token,
        'updated_at': _now_iso(),
    }
    tmp = ext_dir / f'.bridge_config.{os.getpid()}.tmp'
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(cfg_path)
    finally:
        tmp.unlink(missing_ok=True)
    return cfg_path


def is_allowed_roblox_url(url: str) -> bool:
    """Aceita apenas URLs HTTPS no domínio roblox.com (ou subdomínios)."""
    raw = (url or '').strip()
    if not raw:
        return False
    parsed = urlparse(raw)
    if parsed.scheme != 'https':
        return False
    host = (parsed.hostname or '').lower()
    return host == 'roblox.com' or host.endswith('.roblox.com')


class ChromeBridgeManager:
    """Coordena comandos long-poll e captura automática de `.ROBLOSECURITY` com a extensão Chrome."""

    def __init__(
        self,
        *,
        extension_dir: Path = DEFAULT_EXTENSION_DIR,
        connected_ttl_seconds: float = 45.0,
    ) -> None:
        self._extension_dir = Path(extension_dir)
        self._connected_ttl = max(5.0, float(connected_ttl_seconds))
        self._cond = threading.Condition(threading.RLock())
        self._shutdown = False
        self._last_seen_mono: float = 0.0
        self._last_seen_iso: str = ''
        self._extension_version: str = ''
        self._captured_cookie: str = ''
        self._captured_cookie_hash: str = ''
        self._captured_at: str = ''
        self._captured_source: str = ''
        self._consumed_hashes: Set[str] = set()
        self._pending_commands: List[Dict[str, Any]] = []
        self._command_events: Dict[str, threading.Event] = {}
        self._command_results: Dict[str, Dict[str, Any]] = {}
        self._last_clear_result: Optional[Dict[str, Any]] = None
        self._cookie_listeners: List[Callable[[str, str], None]] = []

    def add_cookie_listener(self, callback: Callable[[str, str], None]) -> None:
        with self._cond:
            if callback not in self._cookie_listeners:
                self._cookie_listeners.append(callback)

    def _notify_cookie_listeners(self, cookie: str, source: str) -> None:
        with self._cond:
            listeners = list(self._cookie_listeners)
        for cb in listeners:
            try:
                cb(cookie, source)
            except Exception:
                pass

    @property
    def extension_dir(self) -> Path:
        return self._extension_dir

    def is_connected(self) -> bool:
        with self._cond:
            if self._last_seen_mono <= 0:
                return False
            return (time.monotonic() - self._last_seen_mono) <= self._connected_ttl

    def touch_heartbeat(self, *, extension_version: str = '') -> None:
        with self._cond:
            self._last_seen_mono = time.monotonic()
            self._last_seen_iso = _now_iso()
            if extension_version:
                self._extension_version = str(extension_version).strip()[:32]

    def record_cookie(self, raw_cookie: str, *, source: str = 'auto') -> Dict[str, Any]:
        clean = (raw_cookie or '').strip()
        notify_src = ''
        with self._cond:
            self._last_seen_mono = time.monotonic()
            self._last_seen_iso = _now_iso()
            if not clean:
                self._captured_cookie = ''
                self._captured_cookie_hash = ''
                self._captured_at = ''
                self._captured_source = ''
                return {'accepted': True, 'fresh': False, 'stale': False, 'cleared': True}
            digest = _sha256_hex(clean)
            if digest in self._consumed_hashes:
                return {'accepted': False, 'fresh': False, 'stale': True, 'cleared': False}
            is_new_value = digest != self._captured_cookie_hash
            self._captured_cookie = clean
            self._captured_cookie_hash = digest
            self._captured_at = _now_iso()
            self._captured_source = str(source or 'auto')[:32]
            if is_new_value:
                notify_src = self._captured_source
            result = {'accepted': True, 'fresh': True, 'stale': False, 'cleared': False, 'length': len(clean)}
        if notify_src:
            self._notify_cookie_listeners(clean, notify_src)
        return result

    def mark_cookie_consumed(self, cookie: str) -> None:
        clean = (cookie or '').strip()
        if not clean:
            return
        digest = _sha256_hex(clean)
        with self._cond:
            self._consumed_hashes.add(digest)
            if len(self._consumed_hashes) > 500:
                # Limita crescimento de memória mantendo hashes recentes
                self._consumed_hashes = set(list(self._consumed_hashes)[-250:])
            if self._captured_cookie_hash == digest:
                self._captured_cookie = ''
                self._captured_cookie_hash = ''
                self._captured_at = ''
                self._captured_source = ''

    def get_fresh_cookie(self) -> str:
        with self._cond:
            if not self._captured_cookie:
                return ''
            if self._captured_cookie_hash in self._consumed_hashes:
                return ''
            return self._captured_cookie

    def poll_commands(
        self,
        *,
        timeout: float = 25.0,
        extension_version: str = '',
    ) -> List[Dict[str, Any]]:
        wait_s = max(0.05, min(30.0, float(timeout)))
        deadline = time.monotonic() + wait_s
        with self._cond:
            self._last_seen_mono = time.monotonic()
            self._last_seen_iso = _now_iso()
            if extension_version:
                self._extension_version = str(extension_version).strip()[:32]

            while not self._pending_commands and not self._shutdown:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)

            if self._shutdown or not self._pending_commands:
                return []
            cmds = list(self._pending_commands)
            self._pending_commands.clear()
            return cmds

    def submit_command_result(self, cmd_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
        cid = str(cmd_id or '').strip()
        res_copy = dict(result) if isinstance(result, dict) else {'ok': False, 'error': 'Resultado inválido'}
        with self._cond:
            self._last_seen_mono = time.monotonic()
            self._last_seen_iso = _now_iso()

            cmd_type = str(res_copy.get('type') or '').strip()
            if 'cookie' in res_copy:
                cookie_info = self.record_cookie(str(res_copy.get('cookie') or ''), source=cmd_type or 'pull')
                res_copy['cookie_fresh'] = bool(cookie_info.get('fresh'))
                res_copy['cookie_stale'] = bool(cookie_info.get('stale'))

            if cmd_type == 'clear_roblox_cookies' and res_copy.get('ok'):
                self._captured_cookie = ''
                self._captured_cookie_hash = ''
                self._captured_at = ''
                self._captured_source = ''
                self._last_clear_result = {
                    'at': _now_iso(),
                    'removed_cookies': int(res_copy.get('removed_cookies') or 0),
                    'storage_cleared': bool(res_copy.get('storage_cleared')),
                    'navigated_to_signup': bool(res_copy.get('navigated_to_signup')),
                }

            if cid:
                self._command_results[cid] = res_copy
                evt = self._command_events.get(cid)
                if evt is not None:
                    evt.set()
            return {'ok': True, 'received': True}

    def dispatch_command(
        self,
        cmd_type: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        wait_seconds: float = 6.0,
    ) -> Dict[str, Any]:
        clean_type = str(cmd_type or '').strip()
        if clean_type not in ('pull_cookie', 'clear_roblox_cookies', 'navigate_roblox', 'inspect_roblox_dom'):
            raise ValueError(f'Comando de ponte inválido: {clean_type!r}')
        clean_params = dict(params or {})
        if clean_type == 'navigate_roblox':
            target_url = str(clean_params.get('url') or '').strip()
            if not is_allowed_roblox_url(target_url):
                raise ValueError(f'URL não permitida para navegação Roblox: {target_url!r}')
            clean_params['url'] = target_url

        with self._cond:
            if not self.is_connected():
                return {
                    'ok': False,
                    'connected': False,
                    'error': (
                        'Extensão do Chrome não conectada. Abra chrome://extensions, ative "Modo do desenvolvedor" '
                        'e carregue sem compactação a pasta panel/chrome_extension.'
                    ),
                }
            cmd_id = secrets.token_hex(8)
            evt = threading.Event()
            self._command_events[cmd_id] = evt
            self._pending_commands.append({
                'id': cmd_id,
                'type': clean_type,
                'params': clean_params,
                'created_at': _now_iso(),
            })
            self._cond.notify_all()

        finished = evt.wait(timeout=max(0.5, float(wait_seconds)))
        with self._cond:
            self._command_events.pop(cmd_id, None)
            result = self._command_results.pop(cmd_id, None)
            if not finished or result is None:
                # Remove se ainda estiver pendente
                self._pending_commands = [c for c in self._pending_commands if c.get('id') != cmd_id]
                return {
                    'ok': False,
                    'connected': self.is_connected(),
                    'timeout': True,
                    'error': 'A extensão do Chrome não respondeu a tempo. Verifique se o Chrome está aberto.',
                }
            return result

    def get_status(self, *, include_cookie: bool = False) -> Dict[str, Any]:
        with self._cond:
            connected = self.is_connected()
            fresh_cookie = self.get_fresh_cookie()
            payload: Dict[str, Any] = {
                'connected': connected,
                'extension_version': self._extension_version,
                'last_seen_at': self._last_seen_iso,
                'has_fresh_cookie': bool(fresh_cookie),
                'cookie_length': len(fresh_cookie),
                'captured_at': self._captured_at if fresh_cookie else '',
                'captured_source': self._captured_source if fresh_cookie else '',
                'extension_dir': str(self._extension_dir),
                'last_clear_result': dict(self._last_clear_result) if self._last_clear_result else None,
            }
            if include_cookie:
                payload['fresh_cookie'] = fresh_cookie
            return payload

    def shutdown(self) -> None:
        with self._cond:
            self._shutdown = True
            for evt in self._command_events.values():
                evt.set()
            self._cond.notify_all()

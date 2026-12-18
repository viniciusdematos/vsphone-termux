#!/usr/bin/env python3
"""Servidor HTTP do Painel VSPhone (100% independente do painel CloudBlue).

Roda na porta padrão 8788 para conviver lado a lado com o painel antigo na 8787.
- UI web e CRUD de contas/credenciais (`/`, `/api/accounts*`, `/api/stats`, `/api/import`, `/api/inbox/*`):
  acessíveis APENAS a partir de `127.0.0.1` / `::1` no Mac.
- Endpoints remotos para VMs VSPhone via Tailscale (autenticados por `X-Sync-Token`):
  - `GET /api/telemetry/ping`
  - `POST /api/telemetry/sync`
  - `POST /api/accounts/pull-cookie` (aloca próximo clone livre do estoque ou conta específica)
  - `POST /api/mac_challenge/request` & `GET /api/mac_challenge/status` (handoff automático no Mac)
- Monitor automático da pasta `panel/importar_clones/`: importa `.txt` (`user:pass:cookie`) e move para `importados/`.
"""
from __future__ import annotations

import argparse
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from panel.account_creator import (
    EmbeddedCreatorManager,
    decode_xlsx_base64,
    discover_local_email_sources,
    extract_roblosecurity_cookie,
    load_entries_from_local_source,
    parse_email_queue_text,
)
from panel.chrome_bridge import (
    ChromeBridgeManager,
    DEFAULT_EXTENSION_DIR,
    ensure_bridge_token,
    write_extension_bridge_config,
)
from panel.creator_hud import FloatingHudManager
from panel.healthcheck import HealthCheckManager
from panel.inbox_watcher import InboxFolderWatcher, parse_bulk_text
from panel.mac_handoff import DEFAULT_BLOX_FRUITS_URL, MacHandoffManager
from panel.store import AccountStore
from panel.webmail_links import make_store_linker

PANEL_ROOT = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = PANEL_ROOT / 'data'
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / 'accounts.sqlite3'
DEFAULT_TOKEN_PATH = DEFAULT_DATA_DIR / 'sync_token.txt'
DEFAULT_INBOX_DIR = PANEL_ROOT / 'importar_clones'
DEFAULT_PORT = 8788
MAX_BODY_BYTES = 4 * 1024 * 1024


def ensure_sync_token(token_path: Path) -> str:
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


_PROXY_HEADERS = (
    'CF-Connecting-IP',
    'CF-Ray',
    'CF-Visitor',
    'True-Client-IP',
    'X-Forwarded-For',
    'X-Forwarded-Host',
    'X-Forwarded-Proto',
    'X-Real-IP',
    'Forwarded',
    'Via',
    'Ngrok-Trace-Id',
    'X-Original-Host',
)


def _is_loopback_ip(ip: str) -> bool:
    clean = (ip or '').strip().lower()
    if clean.startswith('::ffff:'):
        clean = clean[7:]
    return clean in ('127.0.0.1', '::1', 'localhost')


def _is_localhost_host_header(host_header: str) -> bool:
    raw = (host_header or '').strip()
    if not raw:
        return False
    parsed = urlparse(f'http://{raw}')
    host = (parsed.hostname or '').lower()
    return host in ('127.0.0.1', 'localhost', '::1')


def _is_localhost_origin(origin: str) -> bool:
    if not origin:
        return True
    parsed = urlparse(origin)
    host = (parsed.hostname or '').lower()
    return host in ('127.0.0.1', 'localhost', '::1')


_CHROME_EXT_ORIGIN_RE = re.compile(r'^chrome-extension://[a-z]{32}$')


def _is_bridge_origin(origin: str) -> bool:
    clean = (origin or '').strip()
    if not clean:
        return True
    if _CHROME_EXT_ORIGIN_RE.match(clean):
        return True
    return _is_localhost_origin(clean)


class VSPhonePanelServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        *,
        store: AccountStore,
        sync_token: str,
        static_dir: Path,
        inbox_watcher: Optional[InboxFolderWatcher] = None,
        mac_handoff: Optional[MacHandoffManager] = None,
        healthcheck: Optional[HealthCheckManager] = None,
        creator: Optional[EmbeddedCreatorManager] = None,
        floating_hud: Optional[FloatingHudManager] = None,
        bridge: Optional[ChromeBridgeManager] = None,
        bridge_token: Optional[str] = None,
        quiet: bool = False,
    ):
        self.store = store
        self.sync_token = sync_token
        self.static_dir = Path(static_dir)
        self.inbox_watcher = inbox_watcher
        self.mac_handoff = mac_handoff or MacHandoffManager(store, data_dir=store.db_path.parent)
        self.healthcheck = healthcheck or HealthCheckManager(store, config_path=store.db_path.parent / 'healthcheck_config.json')
        self.bridge = bridge or ChromeBridgeManager()
        self.bridge_token = bridge_token or secrets.token_urlsafe(32)
        self.creator = creator or EmbeddedCreatorManager(store, bridge=self.bridge)
        self.floating_hud = floating_hud or FloatingHudManager()
        self.quiet = quiet
        super().__init__(server_address, VSPhonePanelHandler)


class VSPhonePanelHandler(BaseHTTPRequestHandler):
    server: VSPhonePanelServer
    protocol_version = 'HTTP/1.1'

    def log_message(self, format: str, *args: Any) -> None:
        if self.server.quiet:
            return
        super().log_message(format, *args)

    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else ''

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode('utf-8')
        raw_cl = (self.headers.get('Content-Length') or '').strip() if getattr(self, 'headers', None) else ''
        has_unread_body = bool(raw_cl and raw_cl != '0' and not getattr(self, '_body_consumed', False))
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        origin = (self.headers.get('Origin') or '').strip() if getattr(self, 'headers', None) else ''
        req_path = urlparse(getattr(self, 'path', '') or '').path
        if req_path.startswith('/api/creator/bridge/') and origin and _is_bridge_origin(origin):
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')
        if has_unread_body:
            self.send_header('Connection', 'close')
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path) -> None:
        if not path.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': 'Arquivo não encontrado'})
            return
        data = path.read_bytes()
        ctype, _ = mimetypes.guess_type(str(path))
        if not ctype:
            ctype = 'application/octet-stream'
        if ctype.startswith('text/') or ctype in ('application/javascript', 'application/json'):
            ctype += '; charset=utf-8'
        self.send_response(HTTPStatus.OK)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        raw_len = self.headers.get('Content-Length')
        if raw_len is None:
            return None, 'Cabeçalho Content-Length ausente'
        try:
            length = int(raw_len)
        except ValueError:
            return None, 'Content-Length inválido'
        if length < 0 or length > MAX_BODY_BYTES:
            return None, f'Payload fora do limite (máx {MAX_BODY_BYTES} bytes)'
        raw = self.rfile.read(length) if length > 0 else b'{}'
        self._body_consumed = True
        try:
            parsed = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, ValueError) as err:
            return None, f'JSON inválido: {err}'
        if not isinstance(parsed, dict):
            return None, 'Corpo JSON deve ser um objeto'
        return parsed, None

    def _has_proxy_headers(self) -> bool:
        return any(bool((self.headers.get(h) or '').strip()) for h in _PROXY_HEADERS)

    def _require_localhost(self) -> bool:
        if (
            not _is_loopback_ip(self._client_ip())
            or self._has_proxy_headers()
            or not _is_localhost_host_header(self.headers.get('Host') or '')
        ):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {'ok': False, 'error': 'UI e credenciais só podem ser acessadas diretamente em localhost (127.0.0.1), nunca via túnel ou rede externa.'},
            )
            return False
        return True

    def _check_localhost_origin(self) -> bool:
        origin = self.headers.get('Origin') or ''
        if origin and not _is_localhost_origin(origin):
            self._send_json(HTTPStatus.FORBIDDEN, {'ok': False, 'error': 'Origem cross-site bloqueada'})
            return False
        return True

    def _require_sync_auth(self) -> bool:
        token = (self.headers.get('X-Sync-Token') or '').strip()
        if not token:
            auth = (self.headers.get('Authorization') or '').strip()
            if auth.lower().startswith('bearer '):
                token = auth[7:].strip()
        if not token or not hmac.compare_digest(token, self.server.sync_token):
            self._send_json(HTTPStatus.UNAUTHORIZED, {'ok': False, 'error': 'Token de sincronização inválido ou ausente'})
            return False
        return True

    def _require_bridge_auth(self) -> bool:
        if not self._require_localhost():
            return False
        origin = (self.headers.get('Origin') or '').strip()
        if origin and not _is_bridge_origin(origin):
            self._send_json(HTTPStatus.FORBIDDEN, {'ok': False, 'error': 'Origem não autorizada para ponte do Chrome'})
            return False
        tok = (self.headers.get('X-Bridge-Token') or '').strip()
        if not tok or not hmac.compare_digest(tok, self.server.bridge_token):
            self._send_json(HTTPStatus.UNAUTHORIZED, {'ok': False, 'error': 'Token da extensão Chrome inválido ou ausente'})
            return False
        return True

    def do_OPTIONS(self) -> None:
        parsed = urlparse(self.path)
        if not parsed.path.startswith('/api/creator/bridge/'):
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if not self._require_localhost():
            return
        origin = (self.headers.get('Origin') or '').strip()
        if origin and not _is_bridge_origin(origin):
            self._send_json(HTTPStatus.FORBIDDEN, {'ok': False, 'error': 'Origem não autorizada'})
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        if origin:
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, X-Bridge-Token')
        self.send_header('Access-Control-Max-Age', '600')
        self.send_header('Content-Length', '0')
        self.end_headers()

    @staticmethod
    def _extract_account_id(path: str) -> Optional[int]:
        prefix = '/api/accounts/'
        if not path.startswith(prefix):
            return None
        rest = path[len(prefix):].strip('/')
        if not rest.isdigit():
            return None
        return int(rest)

    @staticmethod
    def _extract_new_account_id(path: str) -> Optional[int]:
        prefix = '/api/new_accounts/'
        if not path.startswith(prefix):
            return None
        rest = path[len(prefix):].strip('/')
        if not rest.isdigit():
            return None
        return int(rest)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == '/api/telemetry/ping':
            if not self._require_sync_auth():
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'service': 'vsphone-panel'})
            return

        if path == '/api/mac_challenge/status':
            if not self._require_sync_auth():
                return
            job_id = (query.get('job_id') or [''])[0].strip()
            if not job_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'job_id obrigatório'})
                return
            job = self.server.mac_handoff.get_status(job_id)
            if job is None:
                self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': 'Job não encontrado'})
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'job': job})
            return

        if path == '/api/auto-rotate/config':
            has_token = bool((self.headers.get('X-Sync-Token') or '').strip() or (self.headers.get('Authorization') or '').strip())
            if has_token:
                if not self._require_sync_auth():
                    return
            elif not self._require_localhost():
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'config': self.server.store.get_auto_rotate_config()})
            return

        if not self._require_localhost():
            return

        if path in ('/', '/index.html'):
            self._send_file(self.server.static_dir / 'index.html')
            return

        if path in ('/creator-hud', '/creator-hud.html'):
            self._send_file(self.server.static_dir / 'creator_hud.html')
            return

        if path == '/api/health':
            self._send_json(HTTPStatus.OK, {'ok': True, 'service': 'vsphone-panel', 'db': str(self.server.store.db_path)})
            return

        if path == '/api/stats':
            payload = {
                'ok': True,
                'stats': self.server.store.stats(),
                'auto_rotate': self.server.store.get_auto_rotate_config(),
            }
            if self.server.inbox_watcher is not None:
                payload['inbox'] = self.server.inbox_watcher.get_status()
            if self.server.healthcheck is not None:
                payload['healthcheck'] = self.server.healthcheck.get_status()
            if self.server.creator is not None:
                payload['creator'] = self.server.creator.get_state()
            if self.server.floating_hud is not None:
                payload['hud'] = self.server.floating_hud.get_status()
            self._send_json(HTTPStatus.OK, payload)
            return

        if path == '/api/creator/bridge/poll':
            if not self._require_bridge_auth():
                return
            raw_to = (query.get('timeout') or ['25'])[0]
            try:
                timeout_s = float(raw_to)
            except ValueError:
                timeout_s = 25.0
            ext_ver = (query.get('v') or [''])[0].strip()
            cmds = self.server.bridge.poll_commands(timeout=timeout_s, extension_version=ext_ver)
            self._send_json(HTTPStatus.OK, {'ok': True, 'commands': cmds})
            return

        if path == '/api/creator/bridge/state':
            if not self._require_bridge_auth():
                return
            ext_ver = (query.get('v') or [''])[0].strip()
            self.server.bridge.touch_heartbeat(extension_version=ext_ver)
            self._send_json(HTTPStatus.OK, {'ok': True, 'state': self.server.creator.get_bridge_state()})
            return

        if path == '/api/creator/state':
            self._send_json(
                HTTPStatus.OK,
                {
                    'ok': True,
                    'creator': self.server.creator.get_state(),
                    'hud': self.server.floating_hud.get_status(),
                },
            )
            return

        if path == '/api/creator/sources':
            self._send_json(HTTPStatus.OK, {'ok': True, 'sources': discover_local_email_sources()})
            return

        if path == '/api/new_accounts':
            search = (query.get('q') or [''])[0].strip() or None
            items = self.server.store.list_new_accounts(search=search)
            self._send_json(HTTPStatus.OK, {'ok': True, 'new_accounts': items, 'total': len(items)})
            return

        if path.startswith('/api/new_accounts/'):
            na_id = self._extract_new_account_id(path)
            if na_id is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'ID de conta nova inválido'})
                return
            item = self.server.store.get_new_account(na_id)
            if item is None:
                self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': 'Conta nova não encontrada'})
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'new_account': item})
            return

        if path == '/api/healthcheck/status':
            status = self.server.healthcheck.get_status() if self.server.healthcheck is not None else {}
            self._send_json(HTTPStatus.OK, {'ok': True, 'healthcheck': status})
            return

        if path == '/api/auto-rotate/config':
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            cfg = self.server.store.set_auto_rotate_config(body)
            promoted = self.server.store.promote_ready_accounts() if cfg.get('enabled') else {'promoted': [], 'count': 0}
            self._send_json(
                HTTPStatus.OK,
                {
                    'ok': True,
                    'config': cfg,
                    'promoted': promoted.get('promoted', []),
                    'promoted_count': promoted.get('count', 0),
                },
            )
            return

        if path == '/api/healthcheck/config':
            cfg = self.server.healthcheck.get_config().to_dict() if self.server.healthcheck is not None else {}
            self._send_json(HTTPStatus.OK, {'ok': True, 'config': cfg})
            return

        if path == '/api/inbox/status':
            status = self.server.inbox_watcher.get_status() if self.server.inbox_watcher is not None else {}
            self._send_json(HTTPStatus.OK, {'ok': True, 'inbox': status})
            return

        if path == '/api/accounts':
            status_filter = (query.get('status') or [''])[0].strip().lower() or None
            health_filter = (query.get('health') or [''])[0].strip().lower() or None
            search = (query.get('q') or [''])[0].strip() or None
            only_myth = (query.get('mythical') or [''])[0].strip().lower() in ('1', 'true', 'yes', 'on')
            items = self.server.store.list_accounts(
                status=status_filter,
                health_filter=health_filter,
                search=search,
                only_mythical=only_myth,
                include_secrets=True,
            )
            self._send_json(HTTPStatus.OK, {'ok': True, 'accounts': items, 'stats': self.server.store.stats()})
            return

        if path.startswith('/api/accounts/'):
            acc_id = self._extract_account_id(path)
            if acc_id is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'ID de conta inválido'})
                return
            acc = self.server.store.get_account(acc_id, include_secrets=True)
            if acc is None:
                self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': 'Conta não encontrada'})
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'account': acc})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': 'Rota não encontrada'})

    def do_POST(self) -> None:
        self._body_consumed = False
        parsed = urlparse(self.path)
        path = parsed.path

        if path == '/api/telemetry/sync':
            if not self._require_sync_auth():
                return
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            try:
                res = self.server.store.upsert_telemetry(body)
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if path == '/api/accounts/pull-cookie':
            if not self._require_sync_auth():
                return
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            vm_label = str(body.get('vm_label') or '').strip()
            username = str(body.get('username') or '').strip() or None
            acc = self.server.store.pull_account_for_vm(vm_label=vm_label, username=username)
            if acc is None:
                msg = (
                    f'Conta "{username}" não encontrada ou sem cookie no painel.'
                    if username
                    else 'Nenhuma conta livre com cookie disponível em status "estoque".'
                )
                self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': msg})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    'ok': True,
                    'account': {
                        'id': acc['id'],
                        'username': acc['username'],
                        'cookies': acc['cookies'],
                        'vm_label': acc['vm_label'],
                        'status': acc['status'],
                    },
                },
            )
            return

        if path == '/api/accounts/rotate-finished':
            if not self._require_sync_auth():
                return
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            try:
                res = self.server.store.rotate_finished_account(
                    username=str(body.get('username') or ''),
                    vm_label=str(body.get('vm_label') or ''),
                    level=body.get('level'),
                    fighting_style=str(body.get('fighting_style') or ''),
                    fighting_style_mastery=body.get('fighting_style_mastery'),
                    fighting_styles=body.get('fighting_styles') if isinstance(body.get('fighting_styles'), dict) else None,
                    pull_next=body.get('pull_next') if 'pull_next' in body else None,
                )
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if path == '/api/accounts/mark-pull-invalid':
            if not self._require_sync_auth():
                return
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            acc = self.server.store.mark_pulled_cookie_invalid(
                str(body.get('username') or ''),
                health_status=str(body.get('health_status') or 'cookie_invalido'),
                detail=str(body.get('detail') or ''),
            )
            if acc is None:
                self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': 'Conta não encontrada'})
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'account': acc})
            return

        if path == '/api/mac_challenge/request':
            if not self._require_sync_auth():
                return
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            res = self.server.mac_handoff.submit(
                username=str(body.get('username') or ''),
                alias=str(body.get('alias') or 'main'),
                vm_label=str(body.get('vm_label') or 'VSPHONE'),
                blox_fruits_url=str(body.get('blox_fruits_url') or DEFAULT_BLOX_FRUITS_URL),
                reason=str(body.get('reason') or ''),
                cookie=str(body.get('cookie') or ''),
            )
            if not res.get('ok'):
                self._send_json(HTTPStatus.BAD_REQUEST, res)
                return
            self._send_json(HTTPStatus.ACCEPTED, res)
            return

        if path == '/api/creator/bridge/cookie':
            if not self._require_bridge_auth():
                return
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            raw_ck = extract_roblosecurity_cookie(str(body.get('cookie') or ''))
            source = str(body.get('source') or 'auto').strip()
            info = self.server.bridge.record_cookie(raw_ck, source=source)
            self._send_json(HTTPStatus.OK, {'ok': True, **info})
            return

        if path == '/api/creator/bridge/result':
            if not self._require_bridge_auth():
                return
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            cmd_id = str(body.get('id') or '').strip()
            result = body.get('result')
            if not isinstance(result, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'Campo "result" deve ser objeto JSON'})
                return
            if 'cookie' in result:
                result = {**result, 'cookie': extract_roblosecurity_cookie(str(result.get('cookie') or ''))}
            res = self.server.bridge.submit_command_result(cmd_id, result)
            self._send_json(HTTPStatus.OK, res)
            return

        if path == '/api/creator/bridge/event':
            if not self._require_bridge_auth():
                return
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            self.server.bridge.touch_heartbeat()
            try:
                st = self.server.creator.handle_bridge_event(body)
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'state': st})
            return

        if not self._require_localhost() or not self._check_localhost_origin():
            return

        if path == '/api/inbox/scan':
            if self.server.inbox_watcher is None:
                self._send_json(HTTPStatus.OK, {'ok': True, 'results': [], 'inbox': {}})
                return
            results = self.server.inbox_watcher.scan_once(check_stability=False)
            self._send_json(
                HTTPStatus.OK,
                {'ok': True, 'results': results, 'inbox': self.server.inbox_watcher.get_status()},
            )
            return

        if path == '/api/healthcheck/run':
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            if body.get('account_id') is not None:
                try:
                    acc_id = int(body['account_id'])
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'account_id inválido'})
                    return
                try:
                    res = self.server.healthcheck.run_single(acc_id)
                except KeyError as kerr:
                    self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': str(kerr)})
                    return
                except RuntimeError as rerr:
                    self._send_json(HTTPStatus.CONFLICT, {'ok': False, 'error': str(rerr)})
                    return
                self._send_json(HTTPStatus.OK, {**res, 'healthcheck': self.server.healthcheck.get_status()})
                return
            if body.get('sync'):
                res = self.server.healthcheck.run_batch(trigger='manual_all')
                code = HTTPStatus.CONFLICT if res.get('already_running') else HTTPStatus.OK
                self._send_json(code, {**res, 'healthcheck': self.server.healthcheck.get_status()})
                return
            res = self.server.healthcheck.trigger_batch_async(trigger='manual_all')
            self._send_json(HTTPStatus.ACCEPTED, {**res, 'healthcheck': self.server.healthcheck.get_status()})
            return

        if path == '/api/auto-rotate/config':
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            cfg = self.server.store.set_auto_rotate_config(body)
            promoted = self.server.store.promote_ready_accounts() if cfg.get('enabled') else {'promoted': [], 'count': 0}
            self._send_json(
                HTTPStatus.OK,
                {
                    'ok': True,
                    'config': cfg,
                    'promoted': promoted.get('promoted', []),
                    'promoted_count': promoted.get('count', 0),
                },
            )
            return

        if path == '/api/healthcheck/config':
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            try:
                cfg = self.server.healthcheck.update_config(body)
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            self._send_json(
                HTTPStatus.OK,
                {'ok': True, 'config': cfg.to_dict(), 'healthcheck': self.server.healthcheck.get_status()},
            )
            return

        if path == '/api/healthcheck/test-webhook':
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            url = body.get('discord_webhook_url') if 'discord_webhook_url' in body else None
            try:
                res = self.server.healthcheck.test_webhook(url)
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {'ok': False, 'error': f'Falha ao enviar para Discord: {exc}'})
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if path == '/api/creator/action':
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            try:
                st = self.server.creator.handle_action(body)
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'creator': st})
            return

        if path == '/api/creator/import_emails':
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            raw_min_id = body.get('min_email_id')
            min_email_id: Optional[int] = None
            if raw_min_id is not None and str(raw_min_id).strip() != '':
                try:
                    min_email_id = int(str(raw_min_id).strip())
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'min_email_id inválido'})
                    return
            try:
                if isinstance(body.get('entries'), list):
                    entries = body['entries']
                elif isinstance(body.get('local_source'), str) and body['local_source'].strip():
                    entries = load_entries_from_local_source(
                        body['local_source'].strip(),
                        min_email_id=min_email_id,
                    )
                elif isinstance(body.get('xlsx_base64'), str) and body['xlsx_base64'].strip():
                    entries = decode_xlsx_base64(
                        body['xlsx_base64'].strip(),
                        min_email_id=min_email_id,
                    )
                elif isinstance(body.get('text'), str):
                    entries = parse_email_queue_text(body['text'], min_email_id=min_email_id)
                else:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {'ok': False, 'error': 'Envie "text", "entries", "xlsx_base64" ou "local_source"'},
                    )
                    return
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': f'Erro ao interpretar e-mails: {verr}'})
                return
            res = self.server.creator.import_emails(entries)
            self._send_json(HTTPStatus.OK, {'ok': True, **res})
            return

        if path == '/api/creator/hud/open':
            if self.headers.get('Content-Length'):
                self._read_json_body()
            port = int(self.server.server_address[1])
            hud_url = f'http://127.0.0.1:{port}/creator-hud'
            try:
                res = self.server.floating_hud.open_or_focus(hud_url)
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {'ok': False, 'error': str(exc)})
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if path == '/api/creator/hud/close':
            if self.headers.get('Content-Length'):
                self._read_json_body()
            res = self.server.floating_hud.close()
            self._send_json(HTTPStatus.OK, res)
            return

        if path == '/api/creator/bridge/open-extension-folder':
            if self.headers.get('Content-Length'):
                self._read_json_body()
            port = int(self.server.server_address[1])
            ext_dir = self.server.bridge.extension_dir
            cfg_path = write_extension_bridge_config(ext_dir, port=port, bridge_token=self.server.bridge_token)
            opened = False
            if sys.platform == 'darwin':
                try:
                    proc = subprocess.run(['/usr/bin/open', str(ext_dir)], capture_output=True, timeout=5, check=False)
                    opened = proc.returncode == 0
                except Exception:
                    opened = False
            self._send_json(
                HTTPStatus.OK,
                {'ok': True, 'extension_dir': str(ext_dir), 'config_path': str(cfg_path), 'opened_finder': opened},
            )
            return

        if path == '/api/creator/bridge/inspect':
            body = {}
            if self.headers.get('Content-Length'):
                parsed_body, err = self._read_json_body()
                if err or parsed_body is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                    return
                body = parsed_body
            res = self.server.bridge.dispatch_command('inspect_roblox_dom', body, wait_seconds=8.0)
            self._send_json(HTTPStatus.OK, res)
            return

        if path == '/api/new_accounts':
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            try:
                raw_cookie = extract_roblosecurity_cookie(str(body.get('cookie') or body.get('cookies') or ''))
                if body.get('auto_stock') and raw_cookie:
                    acc = self.server.store.upsert_created_account_to_stock(
                        {**body, 'cookies': raw_cookie},
                        status='estoque',
                    )
                    self._send_json(
                        HTTPStatus.CREATED,
                        {'ok': True, 'destination': 'estoque', 'account': acc, 'new_account': acc},
                    )
                    return
                item = self.server.store.create_new_account({**body, 'cookie': raw_cookie})
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            self._send_json(HTTPStatus.CREATED, {'ok': True, 'destination': 'new_accounts', 'new_account': item})
            return

        if path.startswith('/api/new_accounts/') and path.rstrip('/').endswith('/promote'):
            raw_mid = path[len('/api/new_accounts/'):].rstrip('/')
            na_str = raw_mid[:-len('/promote')].strip('/')
            if not na_str.isdigit():
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'ID de conta nova inválido'})
                return
            body, err = self._read_json_body() if self.headers.get('Content-Length') else ({}, None)
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            target_status = str(body.get('status') or 'estoque').strip().lower() or 'estoque'
            remove_from_new = bool(body.get('remove_from_new', True))
            try:
                acc = self.server.store.promote_new_account_to_stock(
                    int(na_str),
                    status=target_status,
                    remove_from_new=remove_from_new,
                )
            except KeyError as kerr:
                self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': str(kerr)})
                return
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'account': acc})
            return

        if path == '/api/accounts':
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            try:
                acc = self.server.store.create_account(body)
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            self._send_json(HTTPStatus.CREATED, {'ok': True, 'account': acc})
            return

        if path.startswith('/api/accounts/') and path.endswith('/webmail-link'):
            acc_id = self._extract_account_id(path[: -len('/webmail-link')])
            if acc_id is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'ID de conta inválido'})
                return
            try:
                acc = self.server.store.generate_webmail_link(acc_id)
            except KeyError as kerr:
                self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': str(kerr)})
                return
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'account': acc})
            return

        if path == '/api/import':
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            default_status = str(body.get('default_status') or 'estoque').strip().lower()
            if isinstance(body.get('accounts'), list):
                entries = body['accounts']
            elif isinstance(body.get('text'), str):
                try:
                    entries = parse_bulk_text(body['text'], default_status=default_status)
                except ValueError as verr:
                    self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': f'Erro ao interpretar lote: {verr}'})
                    return
            else:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'Envie "text" ou lista "accounts"'})
                return
            result = self.server.store.bulk_import(entries, default_status=default_status)
            self._send_json(HTTPStatus.OK, {'ok': True, **result})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': 'Rota não encontrada'})

    def do_PUT(self) -> None:
        self._handle_update()

    def do_PATCH(self) -> None:
        self._handle_update()

    def _handle_update(self) -> None:
        self._body_consumed = False
        if not self._require_localhost() or not self._check_localhost_origin():
            return
        parsed = urlparse(self.path)
        if parsed.path == '/api/healthcheck/config':
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            try:
                cfg = self.server.healthcheck.update_config(body)
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            self._send_json(
                HTTPStatus.OK,
                {'ok': True, 'config': cfg.to_dict(), 'healthcheck': self.server.healthcheck.get_status()},
            )
            return
        if parsed.path.startswith('/api/new_accounts/'):
            na_id = self._extract_new_account_id(parsed.path)
            if na_id is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'ID de conta nova inválido'})
                return
            body, err = self._read_json_body()
            if err or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
                return
            if 'cookie' in body or 'cookies' in body:
                raw_c = body.get('cookie') if 'cookie' in body else body.get('cookies')
                body = {**body, 'cookie': extract_roblosecurity_cookie(str(raw_c or ''))}
            promote_if_cookie = bool(body.get('promote_if_cookie'))
            try:
                item = self.server.store.update_new_account(na_id, body)
                if promote_if_cookie and item.get('cookie'):
                    acc = self.server.store.promote_new_account_to_stock(na_id, status='estoque', remove_from_new=True)
                    self._send_json(HTTPStatus.OK, {'ok': True, 'promoted': True, 'account': acc})
                    return
            except KeyError as kerr:
                self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': str(kerr)})
                return
            except ValueError as verr:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'promoted': False, 'new_account': item})
            return
        acc_id = self._extract_account_id(parsed.path)
        if acc_id is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'ID de conta inválido'})
            return
        body, err = self._read_json_body()
        if err or body is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': err or 'Payload inválido'})
            return
        try:
            acc = self.server.store.update_account(acc_id, body)
        except KeyError as kerr:
            self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': str(kerr)})
            return
        except ValueError as verr:
            self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': str(verr)})
            return
        self._send_json(HTTPStatus.OK, {'ok': True, 'account': acc})

    def do_DELETE(self) -> None:
        if not self._require_localhost() or not self._check_localhost_origin():
            return
        parsed = urlparse(self.path)
        if parsed.path.startswith('/api/new_accounts/'):
            na_id = self._extract_new_account_id(parsed.path)
            if na_id is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'ID de conta nova inválido'})
                return
            deleted = self.server.store.delete_new_account(na_id)
            if not deleted:
                self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': 'Conta nova não encontrada'})
                return
            self._send_json(HTTPStatus.OK, {'ok': True, 'deleted_id': na_id})
            return
        acc_id = self._extract_account_id(parsed.path)
        if acc_id is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {'ok': False, 'error': 'ID de conta inválido'})
            return
        deleted = self.server.store.delete_account(acc_id)
        if not deleted:
            self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': 'Conta não encontrada'})
            return
        self._send_json(HTTPStatus.OK, {'ok': True, 'deleted_id': acc_id})


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Painel VSPhone independente (porta 8788 + inbox .txt + sync Tailscale)')
    p.add_argument('--host', default='0.0.0.0', help='Endereço de bind (padrão: 0.0.0.0; UI só responde em 127.0.0.1)')
    p.add_argument('--port', type=int, default=DEFAULT_PORT, help=f'Porta HTTP (padrão: {DEFAULT_PORT})')
    p.add_argument('--db', default=str(DEFAULT_DB_PATH), help='Caminho do banco SQLite')
    p.add_argument('--token-file', default=str(DEFAULT_TOKEN_PATH), help='Caminho do token de sync')
    p.add_argument('--watch-dir', default=str(DEFAULT_INBOX_DIR), help='Pasta monitorada para arquivos .txt de clones')
    p.add_argument('--watch-interval', type=float, default=3.0, help='Intervalo em segundos do monitor de pasta')
    p.add_argument('--quiet', action='store_true', help='Silencia logs HTTP por requisição')
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    store = AccountStore(Path(args.db), webmail_linker=make_store_linker())
    auto_promo = store.promote_ready_accounts()
    token = ensure_sync_token(Path(args.token_file))
    inbox = InboxFolderWatcher(
        Path(args.watch_dir),
        store,
        poll_interval_seconds=args.watch_interval,
        default_status='estoque',
    )
    inbox.start()
    healthcheck = HealthCheckManager(
        store,
        config_path=store.db_path.parent / 'healthcheck_config.json',
    )
    healthcheck.start()
    bridge_token = ensure_bridge_token(Path(args.token_file).parent / 'bridge_token.txt')
    bridge = ChromeBridgeManager(extension_dir=DEFAULT_EXTENSION_DIR)
    write_extension_bridge_config(DEFAULT_EXTENSION_DIR, port=int(args.port), bridge_token=bridge_token)
    creator = EmbeddedCreatorManager(store, bridge=bridge)
    floating_hud = FloatingHudManager()
    srv = VSPhonePanelServer(
        (args.host, int(args.port)),
        store=store,
        sync_token=token,
        static_dir=PANEL_ROOT / 'static',
        inbox_watcher=inbox,
        healthcheck=healthcheck,
        creator=creator,
        floating_hud=floating_hud,
        bridge=bridge,
        bridge_token=bridge_token,
        quiet=bool(args.quiet),
    )
    hc_cfg = healthcheck.get_config()
    ar_cfg = store.get_auto_rotate_config()
    promo_note = f' | promovidas agora: {auto_promo["count"]}' if auto_promo.get('count') else ''
    print('[painel-vsphone] Press and Hold automático: helper nativo integrado ao handoff do Mac.')
    print(
        f'[painel-vsphone] Meta Auto-Troca: {"ativa" if ar_cfg["enabled"] else "pausada"} '
        f'(Lv {ar_cfg["target_level"]}+'
        f'{" + Godhuman" if ar_cfg["require_godhuman"] else ""}'
        f'{" | auto-puxar estoque" if ar_cfg["auto_pull_next"] else ""}'
        f'{promo_note})'
    )
    print(
        f'[painel-vsphone] Healthcheck diário: {"ativo" if hc_cfg.enabled else "pausado"} '
        f'({hc_cfg.schedule_time} BRT · status={",".join(hc_cfg.target_statuses)} · catch-up {hc_cfg.catchup_hours:g}h)'
    )
    print(f'[painel-vsphone] UI local: http://127.0.0.1:{args.port}/')
    print(f'[painel-vsphone] Barra Flutuante (Criador): http://127.0.0.1:{args.port}/creator-hud')
    print(f'[painel-vsphone] Extensão Chrome (cookies auto/limpar): {DEFAULT_EXTENSION_DIR}')
    print(f'[painel-vsphone] Sync Tailscale: POST http://<IP-TAILSCALE>:{args.port}/api/telemetry/sync')
    print(f'[painel-vsphone] Pasta automática de clones (.txt): {inbox.watch_dir}')
    print(f'[painel-vsphone] Movidos após importar para:       {inbox.imported_dir}')
    print(f'[painel-vsphone] Banco SQLite: {store.db_path} (permissão 0600)')
    print(f'[painel-vsphone] Token de sync: {Path(args.token_file)} ({len(token)} chars)')
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n[painel-vsphone] Encerrando servidor...')
    finally:
        bridge.shutdown()
        floating_hud.close()
        healthcheck.stop()
        inbox.stop()
        srv.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

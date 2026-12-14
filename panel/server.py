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
import secrets
import sys
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from panel.inbox_watcher import InboxFolderWatcher, parse_bulk_text
from panel.mac_handoff import DEFAULT_BLOX_FRUITS_URL, MacHandoffManager
from panel.store import AccountStore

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
        quiet: bool = False,
    ):
        self.store = store
        self.sync_token = sync_token
        self.static_dir = Path(static_dir)
        self.inbox_watcher = inbox_watcher
        self.mac_handoff = mac_handoff or MacHandoffManager(store, data_dir=store.db_path.parent)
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
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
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

    @staticmethod
    def _extract_account_id(path: str) -> Optional[int]:
        prefix = '/api/accounts/'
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

        if not self._require_localhost():
            return

        if path in ('/', '/index.html'):
            self._send_file(self.server.static_dir / 'index.html')
            return

        if path == '/api/health':
            self._send_json(HTTPStatus.OK, {'ok': True, 'service': 'vsphone-panel', 'db': str(self.server.store.db_path)})
            return

        if path == '/api/stats':
            payload = {'ok': True, 'stats': self.server.store.stats()}
            if self.server.inbox_watcher is not None:
                payload['inbox'] = self.server.inbox_watcher.get_status()
            self._send_json(HTTPStatus.OK, payload)
            return

        if path == '/api/inbox/status':
            status = self.server.inbox_watcher.get_status() if self.server.inbox_watcher is not None else {}
            self._send_json(HTTPStatus.OK, {'ok': True, 'inbox': status})
            return

        if path == '/api/accounts':
            status_filter = (query.get('status') or [''])[0].strip().lower() or None
            search = (query.get('q') or [''])[0].strip() or None
            only_myth = (query.get('mythical') or [''])[0].strip().lower() in ('1', 'true', 'yes', 'on')
            items = self.server.store.list_accounts(
                status=status_filter,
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
        if not self._require_localhost() or not self._check_localhost_origin():
            return
        parsed = urlparse(self.path)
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
    store = AccountStore(Path(args.db))
    token = ensure_sync_token(Path(args.token_file))
    inbox = InboxFolderWatcher(
        Path(args.watch_dir),
        store,
        poll_interval_seconds=args.watch_interval,
        default_status='estoque',
    )
    inbox.start()
    srv = VSPhonePanelServer(
        (args.host, int(args.port)),
        store=store,
        sync_token=token,
        static_dir=PANEL_ROOT / 'static',
        inbox_watcher=inbox,
        quiet=bool(args.quiet),
    )
    print('[painel-vsphone] Press and Hold automático: helper nativo integrado ao handoff do Mac.')
    print(f'[painel-vsphone] UI local: http://127.0.0.1:{args.port}/')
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
        inbox.stop()
        srv.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

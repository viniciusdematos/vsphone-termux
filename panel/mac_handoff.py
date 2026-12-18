"""Fila de handoff automático no Roblox oficial do Mac (`/Applications/Roblox.app`) para VMs VSPhone.

Limpa sessão anterior do Roblox no Mac, autentica com o `.ROBLOSECURITY` da conta (vindo da VM
ou do banco SQLite do painel), abre o Blox Fruits no Mac com Press and Hold automático,
confirma a entrada passivamente pelos logs e encerra o Roblox no Mac
para a VM VSPhone reabrir o jogo.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Optional
import uuid

from panel import challenge, roblox_mac
from panel.store import AccountStore

DEFAULT_BLOX_FRUITS_URL = 'https://www.roblox.com/games/start?placeId=2753915549'
_PLACE_ID_RE = re.compile(r'placeId=(\d+)')


class HandoffAuthError(ValueError):
    """Erro de autenticação/sessão no handoff do Mac com error_code estruturado."""

    def __init__(self, message: str, *, error_code: str) -> None:
        super().__init__(message)
        self.error_code = error_code


def _extract_place_id(url: str) -> str:
    m = _PLACE_ID_RE.search(url or '')
    return m.group(1) if m else '2753915549'


def _notify_macos(title: str, message: str) -> None:
    try:
        safe_title = title.replace('"', '\\"')
        safe_msg = message.replace('"', '\\"')
        subprocess.run(
            ['/usr/bin/osascript', '-e', f'display notification "{safe_msg}" with title "{safe_title}"'],
            capture_output=True,
            timeout=5,
        )
    except Exception:
        pass


@contextmanager
def mac_handoff_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a', encoding='utf-8') as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def run_manual_mac_handoff(
    *,
    username: str,
    cookie: str,
    vm_label: str,
    blox_fruits_url: str = DEFAULT_BLOX_FRUITS_URL,
    join_timeout: float = 300.0,
    lock_path: Path,
    notify_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    log_cb = notify_fn or (lambda msg: print(f'[mac_handoff][{vm_label}:{username}] {msg}', flush=True))
    place_id = _extract_place_id(blox_fruits_url)
    clean_cookie = (cookie or '').strip()
    if not clean_cookie:
        raise ValueError(f'Cookie .ROBLOSECURITY ausente para "{username}"')

    with mac_handoff_lock(lock_path):
        verified = roblox_mac.verify_cookie(clean_cookie, expected_username=username)
        if not verified.get('valid'):
            reason = verified.get('reason') or verified.get('http_status')
            if verified.get('http_status') == 403 and verified.get('reason') == 'account_moderated_or_locked':
                raise HandoffAuthError(
                    f'Conta "{username}" bloqueada/moderada no Roblox (AccountLock/Moderação — HTTP 403); '
                    f'desbloqueie em https://www.roblox.com/not-approved',
                    error_code='account_moderated_or_locked',
                )
            raise HandoffAuthError(
                f'Cookie inválido para "{username}" ({reason})',
                error_code='cookie_invalid_or_expired',
            )
        if verified.get('matches_expected_username') is False:
            raise HandoffAuthError(
                f'Cookie pertence a "{verified.get("name")}", mas a conta espera "{username}"',
                error_code='cookie_username_mismatch',
            )

        log_cb('Verificando helper e permissões para Press and Hold automático...')
        controller = challenge.ChallengeController(
            challenge.build_helper(), challenge.ChallengeConfig(), notify_fn=log_cb,
        )
        controller.prepare()

        log_cb(f'Limpando sessão anterior do Roblox no Mac e abrindo {verified.get("name")} (place {place_id})...')
        roblox_mac.cleanup_roblox_mac()
        pre_logs = roblox_mac.snapshot_roblox_logs()
        started_at = time.time()
        launch_rep = roblox_mac.launch_mac_with_cookie(
            clean_cookie,
            place_id,
            expected_username=username,
            verify_fn=lambda *_args, **_kwargs: verified,
        )
        _notify_macos(
            f'VSPhone Handoff ({vm_label})',
            f'Roblox aberto para {verified.get("name")}. Press and Hold automático ativo; aguardando entrada no jogo.',
        )
        try:
            entry_rep = roblox_mac.wait_for_game_entry(
                place_id,
                pre_existing_logs=pre_logs,
                started_at=started_at,
                timeout_seconds=float(join_timeout),
                notify_fn=log_cb,
                challenge_controller=controller,
            )
            if not entry_rep.get('entered'):
                raise RuntimeError(f'Roblox encerrou antes de confirmar entrada ({entry_rep.get("reason")})')
            return {
                'ok': True,
                'username': verified.get('name') or username,
                'launch': launch_rep,
                'entry': entry_rep,
            }
        finally:
            try:
                roblox_mac.quit_roblox_player()
            except Exception:
                pass
            try:
                roblox_mac.clear_shared_studio_keychain()
            except Exception:
                pass


class MacHandoffManager:
    """Gerencia fila serializada de handoff automático no Mac para VMs VSPhone."""

    def __init__(
        self,
        store: AccountStore,
        *,
        data_dir: Path,
        runner_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        max_history: int = 100,
    ) -> None:
        self.store = store
        self.data_dir = Path(data_dir)
        self._lock_path = self.data_dir / '.mac_handoff.lock'
        self._runner_fn = runner_fn or (lambda **kw: run_manual_mac_handoff(lock_path=self._lock_path, **kw))
        self._max_history = max(10, int(max_history))
        self._lock = threading.Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vs-mac-handoff')

    def _resolve_cookie(self, username: str, payload_cookie: str) -> str:
        clean = (payload_cookie or '').strip()
        if clean.startswith('_|WARNING:') and len(clean) >= 50:
            return clean
        acc = self.store.get_by_username(username, include_secrets=True)
        if acc and isinstance(acc.get('cookies'), str) and acc['cookies'].strip():
            return acc['cookies'].strip()
        return ''

    def submit(
        self,
        *,
        username: str,
        alias: str = 'main',
        vm_label: str = 'VSPHONE',
        blox_fruits_url: str = DEFAULT_BLOX_FRUITS_URL,
        reason: str = '',
        cookie: str = '',
    ) -> Dict[str, Any]:
        clean_user = (username or '').strip()
        if not clean_user:
            return {'ok': False, 'error_code': 'invalid_username', 'error': 'username é obrigatório'}

        effective_cookie = self._resolve_cookie(clean_user, cookie)
        if not effective_cookie:
            return {
                'ok': False,
                'error_code': 'missing_cookie',
                'error': f'Cookie .ROBLOSECURITY não encontrado na requisição nem no painel para "{clean_user}"',
            }

        now = time.time()
        with self._lock:
            for existing in self._jobs.values():
                if existing['username'].lower() == clean_user.lower() and existing['status'] in ('queued', 'running'):
                    return {'ok': True, 'deduplicated': True, 'job': dict(existing)}

            job_id = uuid.uuid4().hex[:12]
            job: Dict[str, Any] = {
                'job_id': job_id,
                'status': 'queued',
                'username': clean_user,
                'alias': (alias or 'main').strip(),
                'vm_label': (vm_label or 'VSPHONE').strip(),
                'blox_fruits_url': (blox_fruits_url or DEFAULT_BLOX_FRUITS_URL).strip(),
                'reason': (reason or '').strip(),
                'manual_challenge': False,
                'created_at': now,
                'started_at': None,
                'finished_at': None,
                'error': None,
                'error_code': None,
                'result': None,
            }
            self._jobs[job_id] = job
            self._prune_locked()

        self._executor.submit(self._run_job, job_id, effective_cookie)
        return {'ok': True, 'deduplicated': False, 'job': dict(job)}

    def get_status(self, job_id: str) -> Optional[Dict[str, Any]]:
        clean_id = (job_id or '').strip()
        if not clean_id:
            return None
        with self._lock:
            job = self._jobs.get(clean_id)
            return dict(job) if job is not None else None

    def _prune_locked(self) -> None:
        if len(self._jobs) <= self._max_history:
            return
        finished = [
            (jid, j.get('finished_at') or j.get('created_at') or 0.0)
            for jid, j in self._jobs.items()
            if j.get('status') not in ('queued', 'running')
        ]
        finished.sort(key=lambda item: item[1])
        for jid, _ in finished[: max(0, len(self._jobs) - self._max_history)]:
            self._jobs.pop(jid, None)

    def _run_job(self, job_id: str, cookie: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job['status'] = 'running'
            job['started_at'] = time.time()
            username = job['username']
            vm_label = job['vm_label']
            blox_url = job['blox_fruits_url']

        try:
            res = self._runner_fn(
                username=username,
                cookie=cookie,
                vm_label=vm_label,
                blox_fruits_url=blox_url,
            )
            with self._lock:
                if job_id in self._jobs:
                    self._jobs[job_id]['status'] = 'completed'
                    self._jobs[job_id]['finished_at'] = time.time()
                    self._jobs[job_id]['result'] = res
        except HandoffAuthError as err:
            with self._lock:
                if job_id in self._jobs:
                    self._jobs[job_id]['status'] = 'failed'
                    self._jobs[job_id]['finished_at'] = time.time()
                    self._jobs[job_id]['error'] = str(err)
                    self._jobs[job_id]['error_code'] = err.error_code
        except Exception as err:
            with self._lock:
                if job_id in self._jobs:
                    self._jobs[job_id]['status'] = 'failed'
                    self._jobs[job_id]['finished_at'] = time.time()
                    self._jobs[job_id]['error'] = str(err)
                    self._jobs[job_id]['error_code'] = 'mac_handoff_failed'

"""macOS official /Applications/Roblox.app cleanup, cookie auth-ticket launch, and passive join watcher.

Verified against live macOS 26.5.2 /Applications/Roblox.app build 0.749.0.7491426:
- Apple NSHTTPCookieStorage 'cook' .binarycookies parsed by CFNetwork.framework.
- /v1/authentication-ticket + roblox-player:1+launchmode:play+gameinfo:<ticket>...
- Passive FLog watcher separating official Roblox from Opiumware and following
  Blox Fruits internal Sea teleports (e.g. 2753915549 -> 100117331123089).

Game-entry confirmation is read-only; optional native challenge input is coordinated by the watcher.
"""
from __future__ import annotations

from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import plistlib
import random
import re
import shutil
import signal
import struct
import subprocess
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set
from urllib.parse import quote


def _log_event(log_path: Optional[Path], event: str, **fields: Any) -> None:
    if log_path is None:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        record = {'at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'event': event, **fields}
        with log_path.open('a', encoding='utf-8') as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + '\n')
    except OSError:
        pass

ROBLOX_APP_PATH = Path('/Applications/Roblox.app')
ROBLOX_BUNDLE_ID = 'com.roblox.RobloxPlayer'
ROBLOX_EXEC_PATH = '/Applications/Roblox.app/Contents/MacOS/RobloxPlayer'
SHARED_STUDIO_KEYCHAIN_ACCOUNT = 'https://www.roblox.com/:SharedROBLOSECURITYForStudio'
_KEYCHAIN_ERR_ITEM_NOT_FOUND = 44

_APPLE_EPOCH_OFFSET = 978307200.0
_UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
_SESSION_KEYS = ('UserId', 'Username', 'AccountBlob', 'AccountSwitcherMetadataMap', 'PreviousAccountsList', 'WebLogin')

_RE_JOIN_POST = re.compile(r'GameJoinUtil::joinGamePostStandard:.*?"placeId"\s*:\s*(\d+)')
_RE_CHALLENGE_403 = re.compile(r'status:403\b.*gamejoin\.roblox\.com/v1/join-game', re.I)
_RE_JOINING = re.compile(r"\[FLog::Output\] ! Joining game '([^']+)' place (\d+) at ")
_RE_TELEPORT = re.compile(r'GameJoinUtil::initiateTeleportToPlace:.*?"placeId"\s*:\s*(\d+)')
_RE_JOIN_FAILED = re.compile(r"\[FLog::GameJoinUtil\]\s+Game join failed\.\s*(?:Here's why:\s*(.*))?")
_RE_LOST_CONN = re.compile(r'\[FLog::Network\]\s+Lost connection with reason\s*:\s*(.*)')
_RE_DISCONNECT = re.compile(r'\[FLog::Network\] Client has been disconnected with reason:\s*(.*)')
_RE_BENIGN_DISCONNECT = re.compile(r'\b285\b|DisconnectClientInitiated', re.I)


class CleanupError(ValueError):
    """Raised when pre-entry cleanup leaves RobloxPlayer processes or session files behind."""


class RecoverableJoinError(ValueError):
    """Raised when Roblox Mac join hits an HTTP, join, or disconnect error before game entry."""


def running_roblox_pids() -> List[int]:
    """Return sorted PIDs of official /Applications/Roblox.app RobloxPlayer processes only."""
    res = subprocess.run(['/bin/ps', '-axo', 'pid=,command='], capture_output=True, text=True, timeout=10)
    if res.returncode != 0:
        raise ValueError(f'Falha ao consultar processos RobloxPlayer (código {res.returncode})')
    pids: List[int] = []
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            cmd = parts[1]
            if cmd == ROBLOX_EXEC_PATH or cmd.startswith(ROBLOX_EXEC_PATH + ' '):
                pids.append(int(parts[0]))
    return sorted(pids)


def quit_roblox_player(
    *,
    grace_seconds: float = 2.0,
    force_seconds: float = 3.0,
    osascript_timeout: float = 3.0,
    pids_fn: Callable[[], List[int]] = running_roblox_pids,
    kill_fn: Callable[[int, int], None] = os.kill,
    osascript_fn: Optional[Callable[[], None]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    started = time.monotonic()
    initial = pids_fn()
    if not initial:
        return {'was_running': False, 'terminated_pids': [], 'method': 'none', 'elapsed_seconds': 0.0}

    method = 'osascript_quit'
    osascript_ok = True
    try:
        if osascript_fn is not None:
            osascript_fn()
        else:
            res = subprocess.run(
                ['/usr/bin/osascript', '-e', f'tell application id "{ROBLOX_BUNDLE_ID}" to quit'],
                capture_output=True,
                text=True,
                timeout=max(0.5, float(osascript_timeout)),
            )
            if res.returncode != 0:
                osascript_ok = False
    except (OSError, subprocess.SubprocessError):
        osascript_ok = False

    def wait_exit(limit: float) -> List[int]:
        end = time.monotonic() + max(0.0, limit)
        cur = pids_fn()
        while cur and time.monotonic() < end:
            sleep_fn(min(0.05, max(0.0, end - time.monotonic())))
            cur = pids_fn()
        return cur

    current = wait_exit(grace_seconds if osascript_ok else 0.0)
    for sig, name in ((signal.SIGTERM, 'sigterm'), (signal.SIGKILL, 'sigkill')):
        if not current:
            break
        method = name
        for pid in current:
            try:
                kill_fn(pid, sig)
            except ProcessLookupError:
                pass
        current = wait_exit(force_seconds / 2.0)

    if current:
        raise CleanupError(f'RobloxPlayer ainda ativo após encerramento forçado: PIDs {current}')
    return {
        'was_running': True,
        'terminated_pids': initial,
        'method': method,
        'elapsed_seconds': round(time.monotonic() - started, 3),
    }


def _is_session_key(key: str) -> bool:
    low = key.lower()
    return (
        key in _SESSION_KEYS
        or low.startswith('accountswitcher')
        or low.endswith('accountblob')
        or low in ('previousaccountslist', 'weblogin')
    )


def _session_targets(home: Path) -> List[Path]:
    lib = home / 'Library'
    paths: List[Path] = []
    http = lib / 'HTTPStorages'
    if http.exists():
        main_cookie = http / f'{ROBLOX_BUNDLE_ID}.binarycookies'
        if main_cookie.exists():
            paths.append(main_cookie)
        paths.extend(sorted(http.glob(f'{ROBLOX_BUNDLE_ID}.roblox-*.binarycookies')))
        http_dir = http / ROBLOX_BUNDLE_ID
        if http_dir.is_dir():
            paths.extend(sorted(http_dir.glob('httpstorages.sqlite*')))
    for folder, patterns in (
        (lib / 'WebKit', (ROBLOX_BUNDLE_ID, f'{ROBLOX_BUNDLE_ID}.roblox-*')),
        (lib / 'Caches', (f'{ROBLOX_BUNDLE_ID}.roblox-*',)),
        (lib / 'Preferences', (f'{ROBLOX_BUNDLE_ID}.roblox-*.plist',)),
    ):
        if folder.exists():
            for pat in patterns:
                paths.extend(sorted(folder.glob(pat)))
    return paths


def clear_shared_studio_keychain(
    *,
    account: str = SHARED_STUDIO_KEYCHAIN_ACCOUNT,
    max_deletes: int = 5,
    timeout: float = 5.0,
    run_fn: Callable[..., Any] = subprocess.run,
) -> Dict[str, Any]:
    """Remove SharedROBLOSECURITYForStudio from macOS Keychain to avoid ad-hoc CDHash ACL prompts."""
    deleted = 0
    for _ in range(max(1, int(max_deletes))):
        try:
            res = run_fn(
                ['/usr/bin/security', 'delete-generic-password', '-a', account],
                capture_output=True,
                text=True,
                timeout=max(1.0, float(timeout)),
            )
        except (OSError, subprocess.SubprocessError) as err:
            return {'ok': False, 'deleted': deleted, 'error': str(err)}
        rc = getattr(res, 'returncode', 1)
        if rc == 0:
            deleted += 1
            continue
        if rc == _KEYCHAIN_ERR_ITEM_NOT_FOUND:
            return {'ok': True, 'deleted': deleted}
        stderr = (getattr(res, 'stderr', '') or '').strip()
        return {'ok': False, 'deleted': deleted, 'returncode': rc, 'error': stderr or f'exit {rc}'}
    return {'ok': True, 'deleted': deleted}


def cleanup_roblox_mac(
    home: Optional[Path] = None,
    *,
    dry_run: bool = False,
    log_path: Optional[Path] = None,
    pids_fn: Callable[[], List[int]] = running_roblox_pids,
    quit_fn: Callable[..., Dict[str, Any]] = quit_roblox_player,
    keychain_fn: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Blocking pre-entry cleanup for com.roblox.RobloxPlayer only (preserves RobloxStudio/Chrome)."""
    root = Path(home) if home is not None else Path.home()
    quit_rep = (
        {'was_running': bool(pids_fn()), 'terminated_pids': [], 'method': 'dry_run', 'elapsed_seconds': 0.0}
        if dry_run
        else quit_fn(pids_fn=pids_fn)
    )
    targets = _session_targets(root)
    if not dry_run:
        for p in targets:
            if p.is_symlink() or p.is_file():
                p.unlink(missing_ok=True)
            elif p.is_dir():
                shutil.rmtree(p)

    storage = root / 'Library/Roblox/LocalStorage/appStorage.json'
    cleared_keys: List[str] = []
    if storage.exists():
        try:
            data = json.loads(storage.read_text(encoding='utf-8'))
        except Exception as err:
            raise CleanupError(f'appStorage.json ilegível; entrada bloqueada: {storage}') from err
        if not isinstance(data, dict):
            raise CleanupError(f'appStorage.json inválido: {storage}')
        cleared_keys = sorted(k for k in data if _is_session_key(k))
        if cleared_keys and not dry_run:
            for k in cleared_keys:
                del data[k]
            tmp = storage.with_name(storage.name + '.clean.tmp')
            tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
            tmp.replace(storage)

    if dry_run:
        return {
            'dry_run': True,
            'quit': quit_rep,
            'files': [str(p) for p in targets],
            'cleared_storage_keys': cleared_keys,
        }

    # Avoid touching the live macOS login Keychain during isolated tests with custom `home`.
    if keychain_fn is not None:
        keychain_rep = keychain_fn()
    elif home is None:
        keychain_rep = clear_shared_studio_keychain()
    else:
        keychain_rep = {'ok': True, 'deleted': 0, 'skipped': 'custom_home'}

    remaining_pids = pids_fn()
    remaining_files = [str(p) for p in _session_targets(root)]
    remaining_keys = []
    if storage.exists():
        data = json.loads(storage.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            remaining_keys = sorted(k for k in data if _is_session_key(k))
    clean = not remaining_pids and not remaining_files and not remaining_keys
    report = {
        'clean': clean,
        'quit': quit_rep,
        'removed_files': len(targets),
        'cleared_storage_keys': cleared_keys,
        'shared_keychain': keychain_rep,
    }
    _log_event(log_path, 'mac_pre_cleanup', **report)
    if not clean:
        raise CleanupError('Pré-limpeza do Roblox no Mac deixou resíduos; entrada bloqueada')
    return report


def normalize_cookie(raw: str) -> str:
    cleaned = (raw or '').strip()
    if cleaned.lower().startswith('.roblosecurity='):
        cleaned = cleaned.split('=', 1)[1].strip()
    if cleaned.endswith(';'):
        cleaned = cleaned[:-1].strip()
    if len(cleaned) < 20 or any(ch in cleaned for ch in ('\r', '\n', '\x00', ';')):
        raise ValueError('Cookie .ROBLOSECURITY inválido')
    return cleaned


def build_binarycookies(cookie_value: str, *, now: Optional[float] = None) -> bytes:
    """Build Apple NSHTTPCookieStorage 'cook' .binarycookies verified against macOS CFNetwork."""
    val = normalize_cookie(cookie_value)
    ts = time.time() if now is None else float(now)
    created_cf = ts - _APPLE_EPOCH_OFFSET
    expires_cf = (ts + 365 * 86400.0) - _APPLE_EPOCH_OFFSET

    url_b = b'.roblox.com\x00'
    name_b = b'.ROBLOSECURITY\x00'
    path_b = b'/\x00'
    val_b = val.encode('utf-8') + b'\x00'

    url_off = 56
    name_off = url_off + len(url_b)
    path_off = name_off + len(name_b)
    val_off = path_off + len(path_b)
    rec = struct.pack(
        '<IIIIIIIIQdd',
        val_off + len(val_b), 0, 0x5, 0, url_off, name_off, path_off, val_off, 0, expires_cf, created_cf
    ) + url_b + name_b + path_b + val_b

    page = struct.pack('<IIII', 0x00010000, 1, 16, 0) + rec
    checksum = sum(page[i] for i in range(0, len(page), 4)) & 0xFFFFFFFF
    bplist = plistlib.dumps({'NSHTTPCookieAcceptPolicy': 2}, fmt=plistlib.FMT_BINARY)
    return b'cook' + struct.pack('>II', 1, len(page)) + page + struct.pack('>I', checksum) + b'\x07\x17\x20\x05' + struct.pack('>I', len(bplist)) + bplist


def write_binarycookies(cookie_value: str, *, home: Optional[Path] = None) -> Path:
    root = Path(home) if home is not None else Path.home()
    target = root / 'Library/HTTPStorages' / f'{ROBLOX_BUNDLE_ID}.binarycookies'
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + '.tmp')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as fh:
        fh.write(build_binarycookies(cookie_value))
    tmp.replace(target)
    return target


def verify_cookie(
    cookie_value: str,
    *,
    expected_username: Optional[str] = None,
    timeout: float = 15.0,
    connection_cls: Any = http.client.HTTPSConnection,
) -> Dict[str, Any]:
    val = normalize_cookie(cookie_value)
    conn = connection_cls('users.roblox.com', timeout=timeout)
    try:
        conn.request(
            'GET',
            '/v1/users/authenticated',
            headers={'Cookie': f'.ROBLOSECURITY={val}', 'Accept': 'application/json', 'User-Agent': _UA},
        )
        resp = conn.getresponse()
        body = resp.read()
        if resp.status == 200:
            data = json.loads(body.decode('utf-8', errors='replace'))
            name = data.get('name', '')
            matches = None if not expected_username else name.lower() == expected_username.strip().lower()
            return {
                'valid': True,
                'user_id': data.get('id'),
                'name': name,
                'display_name': data.get('displayName'),
                'matches_expected_username': matches,
            }
        body_text = body.decode('utf-8', errors='replace')
        reason = 'cookie_invalid_or_expired'
        if resp.status == 403 and 'moderated' in body_text.lower():
            reason = 'account_moderated_or_locked'
        return {'valid': False, 'http_status': resp.status, 'reason': reason}
    finally:
        conn.close()


def request_auth_ticket(
    cookie_value: str,
    *,
    timeout: float = 15.0,
    connection_cls: Any = http.client.HTTPSConnection,
) -> str:
    val = normalize_cookie(cookie_value)
    headers = {
        'Cookie': f'.ROBLOSECURITY={val}',
        'Referer': 'https://www.roblox.com/',
        'Origin': 'https://www.roblox.com',
        'Content-Type': 'application/json',
        'Content-Length': '0',
        'User-Agent': _UA,
    }
    csrf = None
    for attempt in range(2):
        conn = connection_cls('auth.roblox.com', timeout=timeout)
        try:
            req_headers = headers if csrf is None else dict(headers, **{'x-csrf-token': csrf})
            conn.request('POST', '/v1/authentication-ticket', body=b'', headers=req_headers)
            resp = conn.getresponse()
            resp.read()
            ticket = resp.getheader('rbx-authentication-ticket')
            if resp.status == 200 and ticket:
                return ticket.strip()
            if attempt == 0 and resp.status == 403 and resp.getheader('x-csrf-token'):
                csrf = resp.getheader('x-csrf-token')
                continue
            raise ValueError(f'Falha ao emitir authentication-ticket (HTTP {resp.status}); cookie inválido/expirado')
        finally:
            conn.close()
    raise ValueError('Falha ao emitir authentication-ticket')


def build_launch_uri(ticket: str, place_id: str) -> str:
    if not place_id.isdigit():
        raise ValueError('place_id inválido')
    if not ticket.strip() or any(ch in ticket for ch in ('\r', '\n', ' ', '+')):
        raise ValueError('authentication-ticket inválido')
    ms = int(time.time() * 1000)
    tracker = random.randint(10**11, 10**12 - 1)
    launcher = (
        f'https://assetgame.roblox.com/game/PlaceLauncher.ashx'
        f'?request=RequestGame&browserTrackerId={tracker}&placeId={place_id}&isPlayTogetherGame=false'
    )
    return (
        f'roblox-player:1+launchmode:play+gameinfo:{ticket.strip()}+launchtime:{ms}'
        f'+placelauncherurl:{quote(launcher, safe="")}+browsertrackerid:{tracker}'
        '+robloxLocale:pt_br+gameLocale:pt_br+channel:+LaunchExp:InApp'
    )


def launch_mac_with_cookie(
    cookie_value: str,
    place_id: str,
    *,
    expected_username: Optional[str] = None,
    home: Optional[Path] = None,
    timeout_seconds: float = 30.0,
    log_path: Optional[Path] = None,
    verify_fn: Callable[..., Dict[str, Any]] = verify_cookie,
    ticket_fn: Callable[..., str] = request_auth_ticket,
    open_fn: Optional[Callable[[List[str]], Any]] = None,
    pids_fn: Callable[[], List[int]] = running_roblox_pids,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    if not ROBLOX_APP_PATH.is_dir():
        raise ValueError(f'Aplicativo Roblox oficial não encontrado em {ROBLOX_APP_PATH}')
    verified = verify_fn(cookie_value, expected_username=expected_username)
    if not verified.get('valid'):
        raise ValueError('Cookie .ROBLOSECURITY inválido ou expirado; atualize com `accounts set-cookie`')
    if verified.get('matches_expected_username') is False:
        raise ValueError(f'Cookie pertence a "{verified.get("name")}", mas a conta espera "{expected_username}"')

    cookie_file = write_binarycookies(cookie_value, home=home)
    uri = build_launch_uri(ticket_fn(cookie_value), place_id)
    argv = ['/usr/bin/open', '-a', str(ROBLOX_APP_PATH), uri]
    res = open_fn(argv) if open_fn is not None else subprocess.run(argv, capture_output=True, text=True, timeout=15)
    if getattr(res, 'returncode', 0) != 0:
        raise ValueError('Falha ao abrir /Applications/Roblox.app com authentication-ticket')

    deadline = time.monotonic() + max(5.0, timeout_seconds)
    pids: List[int] = []
    while time.monotonic() < deadline:
        pids = pids_fn()
        if pids:
            break
        sleep_fn(0.3)
    if not pids:
        raise TimeoutError('Tempo esgotado aguardando /Applications/Roblox.app iniciar')
    _log_event(log_path, 'mac_player_launched', place_id=place_id, user=verified.get('name'), pids=pids)
    return {
        'user_id': verified.get('user_id'),
        'username': verified.get('name'),
        'binarycookies': str(cookie_file),
        'player_pids': pids,
    }


@dataclass
class JoinState:
    challenge_seen: bool = False
    target_place_joined: bool = False
    active_place_id: Optional[str] = None
    active_job_id: Optional[str] = None
    teleport_count: int = 0
    teleport_in_progress: bool = False
    connection_accepted: bool = False
    replicator_created: bool = False
    join_snapshot_ready: bool = False
    server_prefix_seen: bool = False
    join_failed_reason: Optional[str] = None
    disconnected_reason: Optional[str] = None

    def snapshot_ready(self) -> bool:
        return (
            self.target_place_joined
            and not self.teleport_in_progress
            and self.connection_accepted
            and self.replicator_created
            and self.join_snapshot_ready
        )

    def fully_loaded(self) -> bool:
        return self.snapshot_ready() and self.server_prefix_seen


def _is_player_log(path: Path) -> bool:
    return path.name.endswith('_last.log') and '_Player_' in path.name and '_CrashHandler_' not in path.name


def snapshot_roblox_logs(home: Optional[Path] = None) -> Set[str]:
    logs_dir = (Path(home) if home is not None else Path.home()) / 'Library/Logs/Roblox'
    if not logs_dir.is_dir():
        return set()
    return {p.name for p in logs_dir.iterdir() if p.is_file() and _is_player_log(p)}


def discover_official_log(
    *,
    pids: Iterable[int] = (),
    pre_existing: Optional[Set[str]] = None,
    started_at: float = 0.0,
    home: Optional[Path] = None,
    run_fn: Callable[..., Any] = subprocess.run,
) -> Optional[Path]:
    logs_dir = (Path(home) if home is not None else Path.home()) / 'Library/Logs/Roblox'
    if not logs_dir.is_dir():
        return None
    pid_list = [str(int(p)) for p in pids if int(p) > 0]
    if pid_list:
        try:
            proc = run_fn(['/usr/sbin/lsof', '-a', '-p', ','.join(pid_list), '-Fn'], capture_output=True, text=True, timeout=5)
            if getattr(proc, 'returncode', 1) == 0:
                resolved = str(logs_dir.resolve())
                for line in (proc.stdout or '').splitlines():
                    if line.startswith('n'):
                        cand = Path(line[1:].strip())
                        if _is_player_log(cand) and str(cand.parent) in (str(logs_dir), resolved) and cand.is_file():
                            return cand
        except (OSError, subprocess.SubprocessError):
            pass

    known = pre_existing or set()
    candidates = [
        p for p in logs_dir.iterdir()
        if p.is_file() and _is_player_log(p) and p.name not in known
        and (started_at <= 0 or p.stat().st_mtime >= started_at - 3.0)
    ]
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for cand in candidates:
        try:
            head = cand.read_text(encoding='utf-8', errors='replace')[:16384]
        except OSError:
            continue
        if 'opiumware-multiroblox-cache' not in head.lower() and '/Applications/Roblox.app/' in head:
            return cand
    return None


def parse_join_log(lines: Iterable[str], *, target_place_id: Optional[str] = None) -> JoinState:
    st = JoinState()
    for line in lines:
        if not st.target_place_joined and (_RE_CHALLENGE_403.search(line) or '[DFLog::MacEmbeddedWebView]' in line):
            st.challenge_seen = True
        jf = _RE_JOIN_FAILED.search(line)
        if jf and not st.target_place_joined:
            st.join_failed_reason = (jf.group(1) or '').strip() or 'game_join_failed'
            continue
        tp = _RE_TELEPORT.search(line)
        if tp and st.target_place_joined:
            st.teleport_count += 1
            st.teleport_in_progress = True
            st.active_place_id = tp.group(1)
            st.connection_accepted = st.replicator_created = st.join_snapshot_ready = st.server_prefix_seen = False
            st.join_failed_reason = None
            st.disconnected_reason = None
            continue
        jm = _RE_JOINING.search(line)
        if jm:
            job_id, pid = jm.group(1), jm.group(2)
            if not st.target_place_joined:
                if target_place_id is None or pid == target_place_id:
                    st.target_place_joined = True
                    st.active_job_id, st.active_place_id = job_id, pid
                    st.connection_accepted = st.replicator_created = st.join_snapshot_ready = st.server_prefix_seen = False
                    st.join_failed_reason = None
                    st.disconnected_reason = None
            else:
                st.teleport_in_progress = False
                st.active_job_id, st.active_place_id = job_id, pid
                st.connection_accepted = st.replicator_created = st.join_snapshot_ready = st.server_prefix_seen = False
                st.join_failed_reason = None
                st.disconnected_reason = None
            continue
        if st.target_place_joined and not st.teleport_in_progress:
            if '[DFLog::NetworkClient] Connection accepted from ' in line:
                st.connection_accepted = True
            elif '[FLog::Network] Replicator created for player ' in line:
                st.replicator_created = True
            elif '[FLog::Network] Join snapshot timer:' in line:
                st.join_snapshot_ready = True
            elif '[FLog::Output] Server Prefix:' in line:
                st.server_prefix_seen = True
        if not st.teleport_in_progress:
            dm = _RE_DISCONNECT.search(line) or _RE_LOST_CONN.search(line)
            if dm:
                reason = dm.group(1).strip() or 'disconnected'
                if not _RE_BENIGN_DISCONNECT.search(reason):
                    st.disconnected_reason = reason
    return st


def wait_for_game_entry(
    place_id: str,
    *,
    pre_existing_logs: Optional[Set[str]] = None,
    started_at: Optional[float] = None,
    home: Optional[Path] = None,
    timeout_seconds: float = 300.0,
    teleport_grace_seconds: float = 0.6,
    post_join_settle_seconds: float = 0.4,
    snapshot_fallback_seconds: float = 0.8,
    log_path: Optional[Path] = None,
    notify_fn: Callable[[str], None] = print,
    pids_fn: Callable[[], List[int]] = running_roblox_pids,
    discover_fn: Callable[..., Optional[Path]] = discover_official_log,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    challenge_controller: Optional[Any] = None,
) -> Dict[str, Any]:
    launch_ts = time.time() if started_at is None else float(started_at)
    deadline = clock_fn() + max(5.0, float(timeout_seconds))
    rlog: Optional[Path] = None
    seen_challenge = seen_join = False
    seen_tp = 0
    seg_key = None
    snap_since = full_since = None

    mode = 'Press and Hold automático ativo' if challenge_controller is not None else 'modo manual'
    notify_fn(f'Aguardando entrada no Blox Fruits ({mode}); o handoff dispara após confirmação nos logs...')

    while True:
        now = clock_fn()
        pids = pids_fn()
        if rlog is None:
            rlog = discover_fn(pids=pids, pre_existing=pre_existing_logs, started_at=launch_ts, home=home)

        st = JoinState()
        if rlog is not None and rlog.is_file():
            try:
                content = rlog.read_text(encoding='utf-8', errors='replace')
            except OSError:
                content = ''
            st = parse_join_log(content.splitlines(), target_place_id=place_id)
            if st.challenge_seen and not seen_challenge and not st.target_place_joined:
                seen_challenge = True
                notify_fn(
                    'Indício de desafio nos logs; procurando o botão na janela do Roblox...'
                    if challenge_controller is not None else
                    'Verificação detectada no Roblox do Mac — conclua manualmente na tela; '
                    'assim que entrar no jogo o Mac fecha e reabre na VM VSPhone.'
                )
            if st.target_place_joined and not seen_join:
                seen_join = True
                notify_fn(f'Servidor Blox Fruits autorizado (place {st.active_place_id}); carregando...')
            if st.teleport_count > seen_tp:
                seen_tp = st.teleport_count
                notify_fn(f'Teleporte interno do Blox Fruits detectado (place {st.active_place_id}); aguardando conclusão...')

            key = (st.teleport_count, st.active_place_id, st.active_job_id)
            if key != seg_key:
                seg_key, snap_since, full_since = key, None, None
            if st.snapshot_ready() and snap_since is None:
                snap_since = now
            if st.fully_loaded() and full_since is None:
                full_since = now

            if st.snapshot_ready():
                wait_need = teleport_grace_seconds if st.teleport_count == 0 else post_join_settle_seconds
                by_prefix = full_since is not None and (now - full_since) >= wait_need
                by_snap = snap_since is not None and (now - snap_since) >= max(snapshot_fallback_seconds, wait_need)
                if by_prefix or by_snap:
                    notify_fn(f'Blox Fruits entrou no Mac (place {st.active_place_id}). Encerrando Mac para reabrir na VM VSPhone...')
                    rep = {
                        'entered': True,
                        'trigger': 'server_prefix' if by_prefix else 'join_snapshot_fallback',
                        'target_place_id': place_id,
                        'final_place_id': st.active_place_id,
                        'teleport_count': st.teleport_count,
                        'challenge_seen': st.challenge_seen,
                        'log_file': rlog.name,
                        'challenge_attempts': challenge_controller.attempts if challenge_controller is not None else 0,
                    }
                    _log_event(log_path, 'mac_game_entered', **rep)
                    return rep

            if st.join_failed_reason and not st.snapshot_ready():
                raise RecoverableJoinError(f'Falha HTTP/entrada no Roblox antes de entrar: {st.join_failed_reason}')
            if st.disconnected_reason and not st.snapshot_ready():
                raise RecoverableJoinError(f'Roblox desconectou no Mac antes de entrar: {st.disconnected_reason}')

        if not pids:
            return {'entered': False, 'reason': 'roblox_exited_before_join', 'log_file': rlog.name if rlog else None}
        if now >= deadline:
            raise TimeoutError('Tempo esgotado aguardando o Blox Fruits entrar no Mac')
        if challenge_controller is not None and not st.target_place_joined:
            challenge_controller.poll(pids, deadline - now)
        sleep_fn(min(0.15, max(0.05, deadline - clock_fn())))

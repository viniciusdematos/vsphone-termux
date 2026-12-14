"""Execução local no Android (Termux + su) para probe, telemetria, janelas freeform e relaunch.

Substitui a ponte ADB do Mac: roda comandos diretamente no container CloudBlue.
Apenas biblioteca padrão do Python 3.11+.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
import xml.etree.ElementTree as ET

DEFAULT_BLOX_FRUITS_URL = 'https://www.roblox.com/games/start?placeId=2753915549'
DEFAULT_ROBLOX_PACKAGE = 'free.noka9'
DEFAULT_AUTOEXEC_DIR = '/sdcard/Arceus X/Autoexec'
DEFAULT_WORKSPACE_DIR = '/sdcard/Arceus X/Workspace'
TELEMETRY_JSON_NAME = 'watchdog_telemetry.json'
TELEMETRY_SCRIPT_NAME = 'watchdog_telemetry.lua'

_PACKAGE_RE = re.compile(r'^[A-Za-z0-9_.]+$')
_DEEP_LINK_RE = re.compile(
    r'^(?:roblox://placeId=|https://www\.roblox\.com/games/start\?placeId=)'
    r'(\d+)(?:&[A-Za-z0-9_=.%~-]+)*$'
)

_WINDOW_MODE_CODES = {
    'fullscreen': 1,
    'freeform': 5,
}

_RE_LOG_TS = re.compile(r'(?:^|\s)(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)Z,')
_RE_LOG_FILENAME_TS = re.compile(r'_(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z_Player_', re.I)


def parse_log_filename_epoch(log_name: Optional[str]) -> Optional[int]:
    """Extrai o epoch UTC de criação do nome `*_YYYYMMDDTHHMMSSZ_Player_*_last.log` (imune a USAP pre-fork)."""
    if not log_name:
        return None
    m = _RE_LOG_FILENAME_TS.search(log_name)
    if not m:
        return None
    try:
        y, mo, d, hh, mm, ss = (int(v) for v in m.groups())
        return int(dt.datetime(y, mo, d, hh, mm, ss, tzinfo=dt.timezone.utc).timestamp())
    except ValueError:
        return None
_RE_JOINING = re.compile(
    r'\[FLog::Output\] ! Joining game \'([0-9a-f-]+)\' place (\d+) at ([0-9.]+)',
    re.I,
)
_RE_TELEPORT = re.compile(r'Initiating teleport to place (\d+)', re.I)
_RE_LOST_CONN = re.compile(r'\[FLog::Network\] Connection lost[^\n]*?:\s*(.+)$', re.I)
_RE_DISCONNECTED = re.compile(
    r'\[FLog::Network\] Disconnected from server[^\n]*?:\s*(.+)$',
    re.I,
)
_RE_HANDSHAKE_ERR = re.compile(
    r'\[FLog::Network\] Connection failed[^\n]*?:\s*(.+)$',
    re.I,
)
_RE_CHALLENGE_HTTP = re.compile(
    r'HttpError.*?(https://\S+)\s*(.*)$',
    re.I,
)
_RE_WEBVIEW_CMD = re.compile(r'\[FLog::WebView\] Sending command:\s*(\{.*?\})\s+to WebViewService')

_LOG_FIXED_FILTERS = (
    'Joining game',
    'Initiating teleport',
    'Join snapshot timer:',
    'Server Prefix:',
    'Connection lost',
    'Disconnected from server',
    'DisconnectClientInitiated',
    'Connection failed',
    'Connection attempt failed',
    'Session Transition FSM: Error Occurred.',
    'CoreGui.RobloxGui.Modules.ErrorPrompt',
    'status:524',
    'Error Code: 524',
    'Error Code: 279',
    'Join Error',
    'status:529',
    'Error Code: 529',
    'Http error has occurred',
    'Secure session is invalid or expired',
    'Invalid secure response',
    '[Chuoi Hub] Script updated',
    'Players service requests player disconnect',
    'Whitelist loader: load_exhausted',
    'Whitelist loader: /api/load_script HTTP_0',
    'challengedByGcs',
    'Rendering generic web challenge.',
    'Challenge is required to authorize the request',
    'WebViewService',
)


def valid_package(value: Optional[str]) -> bool:
    return isinstance(value, str) and bool(_PACKAGE_RE.fullmatch(value))


def to_root_storage_path(path: str) -> str:
    """Converte `/sdcard/...` ou `/storage/emulated/0/...` para `/data/media/0/...`.

    No VSPhone Android 12, comandos root chamados pelo Termux rodam no sandbox SELinux
    `u:r:xu_app_shell:s0`, onde o FUSE em `/sdcard` retorna EACCES (`Permission denied`),
    mas o diretório subjacente `/data/media/0` é totalmente acessível como root.
    """
    clean = str(path or '')
    for prefix in ('/sdcard/', '/storage/emulated/0/'):
        if clean.startswith(prefix):
            return '/data/media/0/' + clean[len(prefix):]
    if clean in ('/sdcard', '/storage/emulated/0'):
        return '/data/media/0'
    return clean


def shell_resolve_storage_var(var_name: str, path: str) -> str:
    """Gera trecho shell que escolhe `/data/media/0/...` quando existir (fallback para `path`)."""
    orig = str(path or '')
    alt = to_root_storage_path(orig)
    if alt == orig:
        return f'{var_name}={shlex.quote(orig)};'
    return f'if [ -d /data/media/0 ]; then {var_name}={shlex.quote(alt)}; else {var_name}={shlex.quote(orig)}; fi;'


def valid_deep_link(value: Optional[str]) -> bool:
    return isinstance(value, str) and bool(_DEEP_LINK_RE.fullmatch(value))


def normalize_window_bounds(raw: Any) -> Optional[List[int]]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        l, t, r, b = (int(x) for x in raw)
    except (TypeError, ValueError):
        return None
    if r <= l or b <= t or l < 0 or t < 0:
        return None
    return [l, t, r, b]


def normalize_window_mode(raw: Any, *, has_bounds: bool = False) -> Optional[str]:
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in _WINDOW_MODE_CODES:
            return val
    return 'freeform' if has_bounds else None


def telemetry_filename(username: Optional[str] = None) -> str:
    if isinstance(username, str) and username.strip():
        safe = re.sub(r'[^a-z0-9_.-]', '_', username.strip().lower())
        return f'watchdog_telemetry_{safe}.json'
    return TELEMETRY_JSON_NAME


def parse_log_epoch(line: str) -> Optional[float]:
    m = _RE_LOG_TS.search(line)
    if not m:
        return None
    ts_str = m.group(1)
    try:
        parsed = dt.datetime.fromisoformat(ts_str).replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


@dataclass
class AndroidLogState:
    in_game: bool = False
    active_job_id: Optional[str] = None
    active_place_id: Optional[str] = None
    join_count: int = 0
    last_join_epoch: Optional[float] = None
    teleport_in_progress: bool = False
    snapshot_ready: bool = False
    server_prefix_seen: bool = False
    disconnected: bool = False
    disconnect_reason: Optional[str] = None
    disconnect_epoch: Optional[float] = None
    error_prompt_seen: bool = False
    challenge_active: bool = False
    challenge_displayed: bool = False
    challenge_invalidated: bool = False
    challenge_type: Optional[str] = None
    challenge_url: Optional[str] = None
    challenge_first_epoch: Optional[float] = None
    challenge_last_epoch: Optional[float] = None
    script_loader_failed: bool = False
    script_loader_error: Optional[str] = None
    script_loader_error_epoch: Optional[float] = None
    last_event_epoch: Optional[float] = None


@dataclass
class AndroidProbeResult:
    device_epoch: int
    pid: Optional[int]
    rss_kb: Optional[int]
    process_start_epoch: Optional[int]
    in_foreground: bool
    autoexec_present: bool
    telemetry_mtime: Optional[int]
    telemetry: Optional[Dict[str, Any]]
    log_name: Optional[str]
    log_mtime: Optional[int]
    log_state: AndroidLogState
    memcg_rss_bytes: Optional[int] = None
    memcg_swap_bytes: Optional[int] = None
    memcg_cache_bytes: Optional[int] = None
    memcg_ram_limit_bytes: Optional[int] = None
    memcg_memsw_limit_bytes: Optional[int] = None
    host_swap_free_kb: Optional[int] = None
    raw_meta: Optional[Dict[str, str]] = None
    window_mode_actual: Optional[str] = None
    window_bounds_actual: Optional[List[int]] = None
    task_id: Optional[str] = None
    logged_in_username: Optional[str] = None


def _extract_webview_feature(line: str) -> Optional[Dict[str, Any]]:
    m = _RE_WEBVIEW_CMD.search(line)
    if not m:
        return None
    try:
        outer = json.loads(m.group(1))
    except (ValueError, TypeError):
        return None
    inner = outer.get('params')
    if isinstance(inner, dict) and isinstance(inner.get('params'), dict):
        inner = inner['params']
    if not isinstance(inner, dict):
        return None
    feature = inner.get('feature')
    if not isinstance(feature, str):
        return None
    return {'feature': feature, 'data': inner.get('data') if isinstance(inner.get('data'), dict) else {}}


def parse_android_player_log(
    lines: Iterable[str],
    *,
    min_epoch: Optional[float] = None,
) -> AndroidLogState:
    st = AndroidLogState()

    def mark_challenge(
        ts: Optional[float],
        *,
        displayed: bool = False,
        invalidated: bool = False,
        ctype: Optional[str] = None,
        url: Optional[str] = None,
    ) -> None:
        if not st.challenge_active:
            st.challenge_first_epoch = ts
        st.challenge_active = True
        if ts is not None:
            st.challenge_last_epoch = ts
        if displayed:
            st.challenge_displayed = True
        st.challenge_invalidated = invalidated
        if ctype:
            st.challenge_type = ctype
        if url:
            st.challenge_url = url

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        ts = parse_log_epoch(line)
        # Após um rejoin no mesmo PID (Leave/Cancel + am start), o Roblox continua gravando no mesmo
        # `*_Player_*_last.log`. Ignora linhas anteriores à ação atual para não reprisar desafio/erro velho.
        if (
            min_epoch is not None
            and ts is not None
            and abs(min_epoch - ts) < 86400
            and ts < (min_epoch - 0.25)
        ):
            continue
        if ts is not None:
            st.last_event_epoch = ts

        hm = _RE_CHALLENGE_HTTP.search(line)
        if hm:
            url = hm.group(1)
            tail = hm.group(2) or ''
            if 'gamejoin.roblox.com' in url or 'challengedByGcs' in tail:
                # Quando o desafio falha (`challengeInvalidated`), o Roblox loga ~10ms depois a resposta
                # HTTP 403 `challengedByGcs` da requisição encerrada e abre o modal de Join Error.
                trailing_after_invalidation = (
                    st.challenge_invalidated
                    and not st.challenge_active
                    and ts is not None
                    and st.challenge_last_epoch is not None
                    and 0.0 <= (ts - st.challenge_last_epoch) <= 2.5
                )
                if not trailing_after_invalidation:
                    mark_challenge(ts, url=url)
                continue

        if 'Rendering generic web challenge.' in line or 'Challenge is required to authorize the request' in line:
            mark_challenge(ts)
            continue

        wv = _extract_webview_feature(line)
        if wv is not None:
            feat = wv['feature']
            data = wv['data']
            ctype = data.get('challengeType') if isinstance(data.get('challengeType'), str) else None
            if feat in ('challengePageLoaded', 'challengeParsed', 'challengeInitialized'):
                mark_challenge(ts, ctype=ctype)
            elif feat == 'challengeDisplayed':
                mark_challenge(ts, displayed=True, ctype=ctype)
            elif feat == 'challengeInvalidated':
                st.challenge_active = False
                st.challenge_displayed = False
                st.challenge_invalidated = True
                st.challenge_type = ctype or st.challenge_type
                st.challenge_first_epoch = None
                st.challenge_last_epoch = ts
                st.error_prompt_seen = True
                st.disconnected = True
                st.disconnect_reason = 'challenge_invalidated'
                st.disconnect_epoch = ts
            elif feat == 'challengeCompleted':
                st.challenge_active = False
                st.challenge_displayed = False
                st.challenge_invalidated = False
                st.challenge_type = ctype or st.challenge_type
                st.challenge_first_epoch = None
                st.challenge_last_epoch = ts
            continue

        tp = _RE_TELEPORT.search(line)
        if tp:
            st.teleport_in_progress = True
            st.active_place_id = tp.group(1)
            st.snapshot_ready = False
            st.server_prefix_seen = False
            continue

        jm = _RE_JOINING.search(line)
        if jm:
            st.in_game = True
            st.active_job_id = jm.group(1)
            st.active_place_id = jm.group(2)
            st.join_count += 1
            st.last_join_epoch = ts
            st.teleport_in_progress = False
            st.snapshot_ready = False
            st.server_prefix_seen = False
            st.disconnected = False
            st.disconnect_reason = None
            st.disconnect_epoch = None
            st.error_prompt_seen = False
            st.script_loader_failed = False
            st.script_loader_error = None
            st.script_loader_error_epoch = None
            if st.challenge_active and (ts is None or st.challenge_last_epoch is None or ts >= st.challenge_last_epoch):
                st.challenge_active = False
                st.challenge_displayed = False
                st.challenge_invalidated = False
                st.challenge_first_epoch = None
            continue

        if '[FLog::Network] Join snapshot timer:' in line:
            st.snapshot_ready = True
            st.disconnected = False
            continue

        if '[FLog::Output] Server Prefix:' in line:
            st.server_prefix_seen = True
            continue

        if 'DisconnectClientInitiated' in line or 'Player: 285' in line:
            # Fechamento voluntário do socket anterior durante teleporte/hop de Sea.
            if st.disconnected and st.disconnect_reason:
                rlow = st.disconnect_reason.lower()
                is_teardown = (
                    'acktimeout 0' in rlow
                    or 'disconnect asap' in rlow
                    or rlow == 'lost_connection'
                )
                near_disc = (
                    ts is None
                    or st.disconnect_epoch is None
                    or abs(ts - st.disconnect_epoch) <= 3.0
                )
                if is_teardown and near_disc:
                    st.disconnected = False
                    st.disconnect_reason = None
                    st.disconnect_epoch = None
            continue

        lm = _RE_LOST_CONN.search(line)
        if lm:
            detail = lm.group(1).strip() or 'lost_connection'
            dlow = detail.lower()
            # Ao teleportar entre Seas (ex: Sea 1 -> Sea 2), o socket antigo fecha ~0.5s DEPOIS
            # da linha `! Joining game` do novo servidor, logando Disconnect ASAP / AckTimeout 0.
            post_join_teardown = (
                ('acktimeout 0' in dlow or 'disconnect asap' in dlow)
                and st.last_join_epoch is not None
                and ts is not None
                and 0.0 <= (ts - st.last_join_epoch) <= 8.0
            )
            if post_join_teardown:
                continue
            st.disconnected = True
            st.disconnect_reason = detail
            st.disconnect_epoch = ts
            continue

        dm = _RE_DISCONNECTED.search(line)
        if dm:
            detail = dm.group(1).strip() or 'disconnected'
            if 'DisconnectClientInitiated' in detail or 'Player: 285' in detail:
                continue
            st.disconnected = True
            st.disconnect_reason = detail
            st.disconnect_epoch = ts
            continue

        hm_err = _RE_HANDSHAKE_ERR.search(line)
        if hm_err:
            st.error_prompt_seen = True
            st.disconnected = True
            st.disconnect_reason = f'connection_failed:{hm_err.group(1).strip()}'
            st.disconnect_epoch = ts
            continue

        if 'Connection attempt failed' in line or 'Session Transition FSM: Error Occurred.' in line:
            st.error_prompt_seen = True
            if not st.disconnected:
                st.disconnected = True
                st.disconnect_reason = 'connection_attempt_failed'
                st.disconnect_epoch = ts
            continue

        if 'CoreGui.RobloxGui.Modules.ErrorPrompt' in line:
            st.error_prompt_seen = True
            if not st.disconnected:
                st.disconnected = True
                st.disconnect_reason = 'error_prompt'
                st.disconnect_epoch = ts
            continue

        if 'status:524' in line or 'Error Code: 524' in line or 'Error Code: 279' in line or 'Join Error' in line:
            st.error_prompt_seen = True
            if not st.disconnected or st.disconnect_reason == 'error_prompt':
                st.disconnected = True
                st.disconnect_reason = 'join_error_524' if '524' in line else 'join_error'
                st.disconnect_epoch = ts
            continue

        if 'status:529' in line or 'Error Code: 529' in line or 'Http error has occurred' in line:
            st.error_prompt_seen = True
            if not st.disconnected or st.disconnect_reason == 'error_prompt':
                st.disconnected = True
                st.disconnect_reason = 'http_529'
                st.disconnect_epoch = ts
            continue

        if 'Secure session is invalid or expired' in line:
            st.disconnected = True
            st.disconnect_reason = 'chuoi_hub_session_expired'
            st.disconnect_epoch = ts
            continue

        if '[Chuoi Hub] Invalid secure response' in line or 'Invalid secure response.' in line:
            st.disconnected = True
            st.disconnect_reason = 'chuoi_hub_invalid_response'
            st.disconnect_epoch = ts
            continue

        if '[Chuoi Hub] Script updated' in line:
            st.error_prompt_seen = True
            st.disconnected = True
            st.disconnect_reason = 'chuoi_hub_script_updated'
            st.disconnect_epoch = ts
            continue

        if 'Players service requests player disconnect' in line:
            st.error_prompt_seen = True
            if not st.disconnected or st.disconnect_reason not in ('chuoi_hub_script_updated',):
                st.disconnected = True
                st.disconnect_reason = 'player_kicked_disconnect'
                st.disconnect_epoch = ts
            continue

        if 'Whitelist loader: load_exhausted' in line:
            st.script_loader_failed = True
            st.script_loader_error = 'whitelist_load_exhausted'
            st.script_loader_error_epoch = ts
            continue

        if 'Whitelist loader: /api/load_script HTTP_0' in line:
            st.script_loader_failed = True
            if st.script_loader_error != 'whitelist_load_exhausted':
                st.script_loader_error = 'whitelist_http_0'
            st.script_loader_error_epoch = ts
            continue

    return st


# ---------------------------------------------------------------------------
# Execução local (Termux + su)
# ---------------------------------------------------------------------------

def _detect_su_prefix() -> List[str]:
    if os.geteuid() == 0:
        return []
    for candidate in (
        '/debug_ramdisk/su',
        '/sbin/su',
        '/system/sbin/su',
        '/system/bin/su',
        '/system/xbin/su',
        '/su/bin/su',
        '/system/bin/vu',
        'su',
    ):
        if candidate == 'su' or (Path(candidate).exists() and os.access(candidate, os.X_OK)):
            return [candidate]
    raise RuntimeError('Binário root (su ou /system/bin/vu) não encontrado; conceda root ao Termux')


def _clean_android_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Remove variáveis do Termux (LD_LIBRARY_PATH/LD_PRELOAD) que quebram binários /system/bin."""
    env = dict(os.environ if base_env is None else base_env)
    for key in ('LD_LIBRARY_PATH', 'LD_PRELOAD', 'DYLD_LIBRARY_PATH'):
        env.pop(key, None)
    env['PATH'] = '/system/bin:/system/xbin:' + env.get('PATH', '')
    return env


def run_shell(cmd: str, *, as_root: bool = False, timeout: float = 20.0) -> bytes:
    """Executa um comando shell localmente no Android (com su -c quando as_root=True)."""
    tmp_script: Optional[Path] = None
    try:
        if as_root and os.geteuid() != 0:
            su_bin = _detect_su_prefix()[0]
            if len(cmd.encode('utf-8')) >= 3400:
                with tempfile.NamedTemporaryFile(
                    mode='w',
                    encoding='utf-8',
                    prefix='cb_su_',
                    suffix='.sh',
                    delete=False,
                ) as tf:
                    tf.write(cmd)
                    tf.write('\n')
                    tmp_script = Path(tf.name)
                os.chmod(tmp_script, 0o644)
                argv = [su_bin, '-c', f'sh {shlex.quote(str(tmp_script))}']
            else:
                argv = [su_bin, '-c', cmd]
        else:
            argv = ['sh', '-c', cmd]
        env = _clean_android_env()
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=env)
        if proc.returncode != 0:
            err = proc.stderr.decode('utf-8', errors='replace').strip()
            raise RuntimeError(f'Falha shell (rc={proc.returncode}): {err or cmd[:80]}')
        return proc.stdout
    finally:
        if tmp_script is not None:
            try:
                tmp_script.unlink(missing_ok=True)
            except OSError:
                pass


def check_root_access() -> bool:
    try:
        out = run_shell('id', as_root=True, timeout=8.0).decode('utf-8', errors='replace')
        return 'uid=0(' in out
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


def _root_shell_snippet(inner_cmd: str) -> str:
    quoted = shlex.quote(inner_cmd)
    return (
        f'if [ "$(id -u)" -eq 0 ]; then sh -c {quoted}; '
        f'elif [ -x /debug_ramdisk/su ]; then /debug_ramdisk/su -c {quoted}; '
        f'elif [ -x /system/bin/vu ]; then /system/bin/vu -c {quoted}; '
        f'elif command -v su >/dev/null 2>&1; then su -c {quoted}; '
        f'else sh -c {quoted}; fi'
    )


def _build_probe_shell(
    pkg: str,
    autoexec_dir: str,
    workspace_dir: str,
    *,
    username: Optional[str] = None,
) -> str:
    q_pkg = shlex.quote(pkg)
    ae_base = autoexec_dir.rstrip('/')
    ws_base = workspace_dir.rstrip('/')
    has_user = isinstance(username, str) and bool(username.strip())
    q_user_telem_name = shlex.quote(telemetry_filename(username))
    q_legacy_telem_name = shlex.quote(TELEMETRY_JSON_NAME)
    q_telem_script = shlex.quote(TELEMETRY_SCRIPT_NAME)
    q_telem_script_alt = shlex.quote(f'00_{TELEMETRY_SCRIPT_NAME}')
    q_app_storage = shlex.quote(f'/data/data/{pkg}/files/appData/LocalStorage/appStorage.json')
    q_prefs_xml = shlex.quote(f'/data/data/{pkg}/shared_prefs/prefs.xml')
    grep_flags = ' '.join(f'-e {shlex.quote(p)}' for p in _LOG_FIXED_FILTERS)
    logs_dir = f'/data/data/{pkg}/files/appData/logs'
    q_logs_dir = shlex.quote(logs_dir)
    resolve_dirs = (
        shell_resolve_storage_var('_AE_DIR', ae_base)
        + shell_resolve_storage_var('_WS_DIR', ws_base)
    )

    root_log_cmd = (
        'if [ -f /dev/memcg/memory.stat ]; then '
        'awk \'/^(rss|swap|cache) /{printf "MEMCG_%s=%s\\n",toupper($1),$2}\' /dev/memcg/memory.stat 2>/dev/null;'
        '[ -f /dev/memcg/memory.limit_in_bytes ] && echo "MEMCG_RAM_LIMIT=$(cat /dev/memcg/memory.limit_in_bytes 2>/dev/null||echo 0)";'
        'if [ -f /dev/memcg/memory.memsw.limit_in_bytes ]; then echo "MEMCG_MEMSW_LIMIT=$(cat /dev/memcg/memory.memsw.limit_in_bytes 2>/dev/null||echo 0)";'
        'elif [ -f /dev/memcg/memory.limit_in_bytes ]; then echo "MEMCG_MEMSW_LIMIT=$(cat /dev/memcg/memory.limit_in_bytes 2>/dev/null||echo 0)"; fi;'
        'elif [ -r /proc/meminfo ]; then '
        'awk \'/^MemTotal:/{mt=$2}/^MemAvailable:/{ma=$2}/^Cached:/{mc=$2}/^SwapTotal:/{st=$2}/^SwapFree:/{sf=$2}'
        'END{if(mt>0){u=mt-ma;if(u<0)u=0;su=st-sf;if(su<0)su=0;'
        'printf "MEMCG_RSS=%d\\nMEMCG_SWAP=%d\\nMEMCG_CACHE=%d\\nMEMCG_RAM_LIMIT=%d\\nMEMCG_MEMSW_LIMIT=%d\\nHOST_SWAP_FREE_KB=%d\\n",u*1024,su*1024,mc*1024,mt*1024,(mt+st)*1024,sf}}\' /proc/meminfo 2>/dev/null;'
        'fi;'
        '[ -f /dev/memcg/memory.stat ] && [ -r /proc/swaps ] && awk \'NR>1{f+=($3-$4)}END{if(NR>1)printf "HOST_SWAP_FREE_KB=%d\\n",(f>0?f:0)}\' /proc/swaps 2>/dev/null;'
        f'LATEST=$(ls -1t {q_logs_dir}/*_Player_*_last.log 2>/dev/null|head -n 1);'
        'if [ -n "$LATEST" ]; then '
        'echo "LOG_NAME=$(basename "$LATEST")";'
        'echo "LOG_MTIME=$(stat -c %Y "$LATEST" 2>/dev/null||echo 0)";'
        'echo "===WD_LOG_LINES===";'
        f'grep -F {grep_flags} "$LATEST" 2>/dev/null|tail -n 200;'
        'elif [ -n "$PID" ]; then '
        'echo "LOG_NAME=logcat_pid_${PID}.log";'
        'echo "LOG_MTIME=$(date +%s)";'
        'echo "===WD_LOG_LINES===";'
        f'logcat -d --pid="$PID" 2>/dev/null|grep -F {grep_flags}|tail -n 200;'
        'fi'
    )

    return (
        'echo "===WD_META===";echo "NOW=$(date +%s)";PID="";RSS="";'
        'if command -v pidof >/dev/null 2>&1; then '
        f'for _p in $(pidof {q_pkg} 2>/dev/null); do '
        '_c=$(awk -v RS=\'\\0\' \'NR==1{print;exit}\' "/proc/$_p/cmdline" 2>/dev/null);'
        f'if [ "$_c" = {q_pkg} ]; then PID="$_p";RSS=$(awk \'/^VmRSS:/{{print $2;exit}}\' "/proc/$_p/status" 2>/dev/null);break;fi;'
        'done;'
        'else '
        f'eval "$(ps -A -o PID,RSS,ARGS 2>/dev/null|awk -v p={q_pkg} \'$3==p{{printf "PID=%s;RSS=%s",$1,$2;f=1;exit}}END{{if(!f)printf "PID=;RSS="}}\')";'
        'fi;'
        'if [ -z "$PID" ]; then '
        f'_MI=$(dumpsys meminfo -s {q_pkg} 2>/dev/null||true);'
        'PID=$(printf \'%s\\n\' "$_MI"|awk \'/\\*\\* MEMINFO in pid [0-9]+ \\[/ {for(i=1;i<=NF;i++) if($i=="pid"){print $(i+1);exit}}\');'
        'RSS=$(printf \'%s\\n\' "$_MI"|awk \'/TOTAL RSS:/ {for(i=1;i<=NF;i++) if($i=="RSS:"){print $(i+1);exit}}\');'
        'fi;'
        'if [ -n "$PID" ]; then echo "PID=$PID";echo "RSS=$RSS";echo "PSTART=$(stat -c %Y "/proc/$PID" 2>/dev/null||echo 0)";'
        'else echo "PID=";echo "RSS=";echo "PSTART=";fi;'
        f'{resolve_dirs}'
        f'if [ -f "$_AE_DIR"/{q_telem_script} ]||[ -f "$_AE_DIR"/{q_telem_script_alt} ]; then echo "AUTOEXEC=1";else echo "AUTOEXEC=0";fi;'
        'APP_USER="";'
        f'[ -f {q_prefs_xml} ] && APP_USER=$(grep \'name="username">\' {q_prefs_xml} 2>/dev/null|head -n 1|sed \'s/.*name="username">//;s/<.*//\');'
        f'[ -z "$APP_USER" ] && [ -f {q_app_storage} ] && APP_USER=$(grep -oE \'"Username"[[:space:]]*:[[:space:]]*"[^"]*"\' {q_app_storage} 2>/dev/null|head -n 1|sed \'s/.*:[[:space:]]*"//;s/"$//\');'
        'echo "APP_USER=$APP_USER";TELEM_FILE="";TELEM_MTIME="";'
        'if [ -n "$APP_USER" ]; then '
        'SU=$(printf \'%s\' "$APP_USER"|tr A-Z a-z|sed \'s/[^a-z0-9_.-]/_/g\');'
        'TF="$_WS_DIR/watchdog_telemetry_${SU}.json";[ -f "$TF" ] && TELEM_FILE="$TF";'
        'fi;'
        + (
            f'[ -z "$TELEM_FILE" ] && [ -f "$_WS_DIR"/{q_user_telem_name} ] && TELEM_FILE="$_WS_DIR"/{q_user_telem_name};'
            if has_user
            else ''
        )
        + f'LF="$_WS_DIR"/{q_legacy_telem_name};'
        + 'if [ -n "$TELEM_FILE" ]; then TELEM_MTIME=$(stat -c %Y "$TELEM_FILE" 2>/dev/null||echo 0); fi;'
        + 'if [ -f "$LF" ]; then '
        + 'L_MTIME=$(stat -c %Y "$LF" 2>/dev/null||echo 0);'
        + 'if [ -z "$TELEM_FILE" ] || [ "${L_MTIME:-0}" -gt "${TELEM_MTIME:-0}" ]; then TELEM_FILE="$LF"; TELEM_MTIME="$L_MTIME"; fi;'
        + 'fi;'
        + 'echo "TELEM_MTIME=$TELEM_MTIME";'
        'echo "===WD_STACKS===";am stack list 2>/dev/null||true;'
        'echo "===WD_LOG_META===";'
        f'{root_log_cmd};'
        'echo "===WD_TELEM===";[ -n "$TELEM_FILE" ] && cat "$TELEM_FILE" 2>/dev/null;'
        'echo "";echo "===WD_END==="'
    )


def _int_or_none(val: Any) -> Optional[int]:
    if val is None or val == '':
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _parse_stack_list_for_pkg(stack_text: str, pkg: str) -> Optional[Dict[str, Any]]:
    if not stack_text or not pkg:
        return None
    target = f'{pkg}/'
    best: Optional[Dict[str, Any]] = None
    in_root = False
    root_wmode = 'fullscreen'
    for idx, line in enumerate(stack_text.splitlines()):
        stripped = line.strip()
        if stripped.startswith('RootTask') or stripped.startswith('Stack #'):
            in_root = True
            root_wmode = 'freeform' if ('mWindowingMode=freeform' in line or 'windowingMode=freeform' in line) else 'fullscreen'
            continue
        if not in_root:
            continue
        if 'mWindowingMode=freeform' in line or 'windowingMode=freeform' in line:
            root_wmode = 'freeform'
        elif 'mWindowingMode=fullscreen' in line:
            root_wmode = 'fullscreen'
        m = re.search(
            r'taskId=(\d+):\s+(\S+)\s+bounds=\[(\d+),(\d+)\]\[(\d+),(\d+)\](?:\s+userId=\d+)?\s+visible=(\w+)\s+topActivity=ComponentInfo\{([^}]+)\}',
            stripped,
        )
        if not m:
            continue
        tid, pkg_name, l, t, r, b, vis, top_act = m.groups()
        if pkg_name != pkg and not top_act.startswith(target):
            continue
        wmode = 'freeform' if ('windowingMode=freeform' in line or root_wmode == 'freeform') else 'fullscreen'
        entry = {
            'task_id': tid,
            'bounds': [int(l), int(t), int(r), int(b)],
            'visible': vis.lower() == 'true',
            'window_mode': wmode,
            'top_activity': top_act,
            'above_launcher': True,
            'is_top': idx < 6,
        }
        if best is None or entry['visible']:
            best = entry
    return best


def parse_probe_output(
    raw_text: str,
    *,
    fallback_epoch: Optional[int] = None,
    pkg: Optional[str] = None,
    min_log_epoch: Optional[float] = None,
) -> AndroidProbeResult:
    sections: Dict[str, List[str]] = {}
    current: Optional[str] = None
    for line in raw_text.splitlines():
        tag = line.strip()
        if tag in ('===WD_META===', '===WD_STACKS===', '===WD_LOG_META===', '===WD_LOG_LINES===', '===WD_TELEM===', '===WD_END==='):
            current = tag
            sections.setdefault(current, [])
            continue
        if current is not None:
            sections[current].append(line)

    meta: Dict[str, str] = {}
    for line in sections.get('===WD_META===', []) + sections.get('===WD_LOG_META===', []):
        if '=' in line:
            k, v = line.split('=', 1)
            meta[k.strip()] = v.strip()

    now_epoch = _int_or_none(meta.get('NOW')) or fallback_epoch or int(time.time())
    pid = _int_or_none(meta.get('PID'))
    rss_kb = _int_or_none(meta.get('RSS'))
    pstart = _int_or_none(meta.get('PSTART'))
    autoexec_present = meta.get('AUTOEXEC') == '1'
    telem_mtime = _int_or_none(meta.get('TELEM_MTIME'))
    log_name = meta.get('LOG_NAME') or None
    log_mtime = _int_or_none(meta.get('LOG_MTIME'))

    stack_text = '\n'.join(sections.get('===WD_STACKS===', []))
    stack_info = _parse_stack_list_for_pkg(stack_text, pkg) if pkg else None
    in_foreground = bool(stack_info and stack_info.get('visible')) if stack_info is not None else (pid is not None)

    telem_raw = '\n'.join(sections.get('===WD_TELEM===', [])).strip()
    telemetry: Optional[Dict[str, Any]] = None
    if telem_raw:
        try:
            parsed = json.loads(telem_raw)
            if isinstance(parsed, dict):
                telemetry = parsed
        except ValueError:
            telemetry = None

    log_state = parse_android_player_log(sections.get('===WD_LOG_LINES===', []), min_epoch=min_log_epoch)

    return AndroidProbeResult(
        device_epoch=now_epoch,
        pid=pid,
        rss_kb=rss_kb,
        process_start_epoch=pstart,
        in_foreground=in_foreground,
        autoexec_present=autoexec_present,
        telemetry_mtime=telem_mtime,
        telemetry=telemetry,
        log_name=log_name,
        log_mtime=log_mtime,
        log_state=log_state,
        memcg_rss_bytes=_int_or_none(meta.get('MEMCG_RSS')),
        memcg_swap_bytes=_int_or_none(meta.get('MEMCG_SWAP')),
        memcg_cache_bytes=_int_or_none(meta.get('MEMCG_CACHE')),
        memcg_ram_limit_bytes=_int_or_none(meta.get('MEMCG_RAM_LIMIT')),
        memcg_memsw_limit_bytes=_int_or_none(meta.get('MEMCG_MEMSW_LIMIT')),
        host_swap_free_kb=_int_or_none(meta.get('HOST_SWAP_FREE_KB')),
        raw_meta=meta,
        window_mode_actual=stack_info.get('window_mode') if stack_info else None,
        window_bounds_actual=stack_info.get('bounds') if stack_info else None,
        task_id=stack_info.get('task_id') if stack_info else None,
        logged_in_username=(meta.get('APP_USER') or '').strip() or None,
    )


def probe_local_instance(
    cfg: Dict[str, Any],
    *,
    autoexec_dir: str = DEFAULT_AUTOEXEC_DIR,
    workspace_dir: str = DEFAULT_WORKSPACE_DIR,
    min_log_epoch: Optional[float] = None,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> AndroidProbeResult:
    pkg = cfg.get('roblox_package', DEFAULT_ROBLOX_PACKAGE)
    if not valid_package(pkg):
        raise ValueError(f'roblox_package inválido: {pkg!r}')
    script = _build_probe_shell(pkg, autoexec_dir, workspace_dir, username=cfg.get('username'))
    runner = shell_fn or (lambda cmd, **kw: run_shell(cmd, as_root=True, timeout=kw.get('timeout', 20.0)))
    raw = runner(script, timeout=20.0).decode('utf-8', errors='replace')
    return parse_probe_output(raw, fallback_epoch=int(time.time()), pkg=pkg, min_log_epoch=min_log_epoch)


def clear_telemetry_file(
    *,
    workspace_dir: str = DEFAULT_WORKSPACE_DIR,
    username: Optional[str] = None,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> None:
    ws = workspace_dir.rstrip('/')
    runner = shell_fn or (lambda cmd, **kw: run_shell(cmd, as_root=True, timeout=kw.get('timeout', 10.0)))
    fname = telemetry_filename(username) if (isinstance(username, str) and username.strip()) else TELEMETRY_JSON_NAME
    resolve = shell_resolve_storage_var('_WS_DIR', ws)
    cmd = f'{resolve} rm -f "$_WS_DIR"/{shlex.quote(fname)} 2>/dev/null || true'
    runner(cmd, timeout=10.0)


def detect_installed_roblox_packages(
    *,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> List[str]:
    """Retorna pacotes Arceus X / Roblox instalados na VM em ordem de prioridade."""
    runner = shell_fn or (lambda cmd, **kw: run_shell(cmd, as_root=True, timeout=kw.get('timeout', 15.0)))
    try:
        out = runner('pm list packages 2>/dev/null || true', timeout=15.0).decode('utf-8', errors='replace')
    except Exception:
        return []
    installed = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith('package:'):
            pkg = line[len('package:'):].strip()
            if valid_package(pkg):
                installed.append(pkg)
    installed_set = set(installed)
    preferred_order = ('free.noka9', 'com.roblox.client', 'free.noka10', 'free.noka11', 'free.noka12')
    result: List[str] = [p for p in preferred_order if p in installed_set]
    for pkg in sorted(installed_set):
        if pkg in result:
            continue
        low = pkg.lower()
        if low.startswith('free.noka') or 'roblox' in low or 'arceus' in low:
            result.append(pkg)
    return result


def deploy_lua_assets(
    lua_dir: Path,
    *,
    autoexec_dir: str = DEFAULT_AUTOEXEC_DIR,
    roblox_package: Optional[str] = None,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> List[str]:
    """Copia watchdog_telemetry.lua, 00_lite_optimizer.lua e ClientAppSettings.json."""
    runner = shell_fn or (lambda cmd, **kw: run_shell(cmd, as_root=True, timeout=kw.get('timeout', 15.0)))
    deployed: List[str] = []
    ae_base = autoexec_dir.rstrip('/')
    ae_parent_base = str(Path(ae_base).parent)
    resolve_ae = (
        shell_resolve_storage_var('_AE_DIR', ae_base)
        + shell_resolve_storage_var('_AE_PARENT', ae_parent_base)
    )
    runner(
        f'{resolve_ae} mkdir -p "$_AE_DIR" && '
        f'chown 1023:1023 "$_AE_PARENT" "$_AE_DIR" 2>/dev/null || true; '
        f'chmod 770 "$_AE_PARENT" "$_AE_DIR" 2>/dev/null || true',
        timeout=10.0,
    )
    for name in (TELEMETRY_SCRIPT_NAME, '00_lite_optimizer.lua'):
        src = lua_dir / name
        if src.is_file():
            q_name = shlex.quote(name)
            runner(
                f'{resolve_ae} cp -f {shlex.quote(str(src))} "$_AE_DIR"/{q_name} && '
                f'chown 1023:1023 "$_AE_DIR"/{q_name} 2>/dev/null || true; '
                f'chmod 660 "$_AE_DIR"/{q_name} 2>/dev/null || true',
                timeout=10.0,
            )
            deployed.append(name)
            if name == TELEMETRY_SCRIPT_NAME:
                # Remove cópias antigas com prefixo 00_ (em Autoexec e Script Hub do Arceus X)
                # que executariam antes em ordem alfabética e bloqueariam a versão nova via guard.
                q_dup = shlex.quote(f'00_{TELEMETRY_SCRIPT_NAME}')
                runner(
                    f'{resolve_ae} rm -f "$_AE_DIR"/{q_dup} "$_AE_PARENT/Script Hub"/{q_dup} 2>/dev/null || true',
                    timeout=10.0,
                )
    client_cfg = lua_dir / 'ClientAppSettings.json'
    if client_cfg.is_file():
        q_src = shlex.quote(str(client_cfg))
        runner(
            f'cp -f {q_src} /data/local/tmp/ClientAppSettings.json && chmod 644 /data/local/tmp/ClientAppSettings.json',
            timeout=10.0,
        )
        deployed.append('/data/local/tmp/ClientAppSettings.json')
        if roblox_package and valid_package(roblox_package):
            pkg_root = shlex.quote(f'/data/data/{roblox_package}')
            files_root = shlex.quote(f'/data/data/{roblox_package}/files')
            exe_root = shlex.quote(f'/data/data/{roblox_package}/files/exe')
            for sub in ('files/ClientSettings', 'files/exe/ClientSettings'):
                target_dir = shlex.quote(f'/data/data/{roblox_package}/{sub}')
                target_file = shlex.quote(f'/data/data/{roblox_package}/{sub}/ClientAppSettings.json')
                runner(
                    f'if [ -d {pkg_root} ]; then '
                    f'OWNER=$(stat -c %u:%g {pkg_root} 2>/dev/null || echo ""); '
                    f'mkdir -p {target_dir} && cp -f {q_src} {target_file} && '
                    f'chmod 755 {files_root} {target_dir} && '
                    f'if [ -d {exe_root} ]; then chmod 755 {exe_root}; fi && '
                    f'chmod 644 {target_file} && '
                    f'if [ -n "$OWNER" ]; then chown "$OWNER" {files_root} 2>/dev/null || true; '
                    f'if [ -d {exe_root} ]; then chown "$OWNER" {exe_root} 2>/dev/null || true; fi; '
                    f'chown -R "$OWNER" {target_dir}; fi; '
                    f'fi',
                    timeout=10.0,
                )
            deployed.append(f'ClientAppSettings.json->{roblox_package}')
    return deployed


def stop_package(pkg: str, *, shell_fn: Optional[Callable[..., bytes]] = None) -> None:
    if not valid_package(pkg):
        return
    runner = shell_fn or (lambda cmd, **kw: run_shell(cmd, as_root=True, timeout=kw.get('timeout', 15.0)))
    runner(f'am force-stop {shlex.quote(pkg)}', timeout=15.0)


def trim_package_memory(
    pkg: str,
    *,
    level: str = 'RUNNING_CRITICAL',
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> bool:
    if not valid_package(pkg):
        return False
    runner = shell_fn or (lambda cmd, **kw: run_shell(cmd, as_root=True, timeout=kw.get('timeout', 10.0)))
    try:
        runner(f'am send-trim-memory {shlex.quote(pkg)} {shlex.quote(level)} 2>/dev/null || true', timeout=10.0)
        return True
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


def _bounds_close_enough(actual: Optional[List[int]], target: Optional[List[int]], tol: int = 12) -> bool:
    if not actual or not target or len(actual) != 4 or len(target) != 4:
        return False
    al, at, ar, ab = (int(v) for v in actual)
    tl, tt, tr, tb = (int(v) for v in target)
    if all(abs(a - b) <= tol for a, b in zip((al, at, ar, ab), (tl, tt, tr, tb))):
        return True
    # Android freeform desloca o topo pela barra de status (ex: 38px) mantendo a mesma largura/altura.
    aw, ah = ar - al, ab - at
    tw, th = tr - tl, tb - tt
    if (
        abs(al - tl) <= tol
        and abs(ar - tr) <= tol
        and abs(aw - tw) <= tol
        and abs(ah - th) <= tol
        and tt <= 48
        and 0 <= (at - tt) <= 48
        and abs((ab - tb) - (at - tt)) <= tol
    ):
        return True
    return False


def _find_task_id(pkg: str, runner: Callable[..., bytes]) -> Optional[str]:
    stack_raw = runner('am stack list 2>/dev/null || true', timeout=10.0).decode('utf-8', errors='replace')
    info = _parse_stack_list_for_pkg(stack_raw, pkg)
    if info and info.get('task_id'):
        return info['task_id']
    dump = runner("dumpsys activity activities 2>/dev/null | grep -E 'TaskRecord\\{|Task\\{' || true", timeout=10.0).decode(
        'utf-8', errors='replace'
    )
    m = re.search(r'(?:TaskRecord|Task)\{[0-9a-f]+\s+#(\d+)\s+[^\n]*(?::|A=)' + re.escape(pkg) + r'\b', dump)
    return m.group(1) if m else None


def resize_freeform_task(
    cfg: Dict[str, Any],
    *,
    task_id: Optional[str] = None,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> bool:
    pkg = cfg.get('roblox_package', DEFAULT_ROBLOX_PACKAGE)
    bounds = normalize_window_bounds(cfg.get('window_bounds'))
    wmode = normalize_window_mode(cfg.get('window_mode'), has_bounds=(bounds is not None))
    if not valid_package(pkg) or wmode != 'freeform' or not bounds:
        return False
    runner = shell_fn or (lambda cmd, **kw: run_shell(cmd, as_root=True, timeout=kw.get('timeout', 12.0)))
    tid = task_id or _find_task_id(pkg, runner)
    if not tid:
        return False
    l, t, r, b = bounds
    runner(f'am task resize {shlex.quote(tid)} {l} {t} {r} {b} 2>/dev/null || true', timeout=10.0)
    return True


def bring_freeform_to_front(
    cfg: Dict[str, Any],
    *,
    force_focus: bool = False,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> bool:
    pkg = cfg.get('roblox_package', DEFAULT_ROBLOX_PACKAGE)
    bounds = normalize_window_bounds(cfg.get('window_bounds'))
    wmode = normalize_window_mode(cfg.get('window_mode'), has_bounds=(bounds is not None))
    if not valid_package(pkg):
        return False
    runner = shell_fn or (lambda cmd, **kw: run_shell(cmd, as_root=True, timeout=kw.get('timeout', 15.0)))
    if wmode != 'freeform':
        if not force_focus:
            return False
        stack_out = runner('am stack list 2>/dev/null || true', timeout=10.0).decode('utf-8', errors='replace')
        info = _parse_stack_list_for_pkg(stack_out, pkg)
        if info is not None and info['visible'] and bool(info.get('is_top')):
            return True
        top_act = info.get('top_activity') if info else None
        if top_act and top_act.startswith(f'{pkg}/'):
            runner(f'am start --activity-reorder-to-front -n {shlex.quote(top_act)}', timeout=15.0)
        else:
            runner(
                f'am start --activity-reorder-to-front -n {shlex.quote(pkg)}/com.roblox.client.startup.ActivitySplash '
                f'|| monkey -p {shlex.quote(pkg)} -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1 || true',
                timeout=15.0,
            )
        return True
    stack_out = runner('am stack list 2>/dev/null || true', timeout=10.0).decode('utf-8', errors='replace')
    info = _parse_stack_list_for_pkg(stack_out, pkg)
    if info is not None:
        tid = info['task_id']
        already_ok = (
            info['window_mode'] == 'freeform'
            and info['visible']
            and (not force_focus or bool(info.get('is_top')))
        )
        if already_ok:
            if bounds and not _bounds_close_enough(info.get('bounds'), bounds):
                l, t, r, b = bounds
                runner(f'am task resize {shlex.quote(tid)} {l} {t} {r} {b} 2>/dev/null || true', timeout=10.0)
            return True
    else:
        tid = _find_task_id(pkg, runner)
        if not tid:
            return False

    runner(f'am start --windowingMode 5 -n {shlex.quote(pkg)}/com.roblox.client.startup.ActivitySplash', timeout=15.0)
    if bounds:
        tid2 = _find_task_id(pkg, runner)
        if tid2:
            l, t, r, b = bounds
            runner(f'am task resize {shlex.quote(tid2)} {l} {t} {r} {b} 2>/dev/null || true', timeout=10.0)
    return True


def relaunch_blox_fruits(
    cfg: Dict[str, Any],
    *,
    workspace_dir: str = DEFAULT_WORKSPACE_DIR,
    stop_wait_seconds: float = 0.5,
    splash_wait_seconds: float = 28.0,
    shell_fn: Optional[Callable[..., bytes]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    pkg = cfg.get('roblox_package', DEFAULT_ROBLOX_PACKAGE)
    url = cfg.get('blox_fruits_url', DEFAULT_BLOX_FRUITS_URL)
    if not valid_package(pkg) or not valid_deep_link(url):
        raise ValueError('Pacote ou deep link Blox Fruits inválido')
    bounds = normalize_window_bounds(cfg.get('window_bounds'))
    wmode = normalize_window_mode(cfg.get('window_mode'), has_bounds=(bounds is not None))
    runner = shell_fn or (lambda cmd, **kw: run_shell(cmd, as_root=True, timeout=kw.get('timeout', 25.0)))

    if wmode == 'freeform':
        try:
            runner(
                'settings put global enable_freeform_support 1; '
                'settings put global force_resizable_activities 1; '
                'settings put system accelerometer_rotation 0; '
                'settings put system user_rotation 0',
                timeout=10.0,
            )
        except (RuntimeError, OSError, subprocess.SubprocessError):
            pass

    runner(f'am force-stop {shlex.quote(pkg)}', timeout=15.0)
    if stop_wait_seconds > 0:
        sleep_fn(stop_wait_seconds)

    # Não remover arquivos em /data/media/0/.../Workspace no relaunch: no Android 12,
    # unlink direto no lower-fs dessincroniza o FUSE do MediaProvider e faz writefile()
    # do Arceus X falhar silenciosamente para aquele nome de arquivo. O watchdog já
    # descarta telemetria anterior via effective_floor (launch/process_start_epoch).
    runner(
        f'rm -rf /data/data/{shlex.quote(pkg)}/cache/ContentProvider_* 2>/dev/null || true',
        timeout=10.0,
    )

    mode_flag = f'--windowingMode {_WINDOW_MODE_CODES[wmode]}' if (wmode and wmode != 'fullscreen') else ''
    launch_epoch = int(time.time())
    runner(
        f'am start {mode_flag} -a android.intent.action.VIEW -d {shlex.quote(url)} -p {shlex.quote(pkg)}',
        timeout=20.0,
    )

    deadline = clock_fn() + splash_wait_seconds
    cleared = False
    last_info: Optional[Dict[str, Any]] = None
    while clock_fn() < deadline:
        sleep_fn(0.6)
        stack_raw = runner('am stack list 2>/dev/null || true', timeout=10.0).decode('utf-8', errors='replace')
        info = _parse_stack_list_for_pkg(stack_raw, pkg)
        if info:
            last_info = info
            if wmode == 'freeform' and bounds and not _bounds_close_enough(info.get('bounds'), bounds):
                l, t, r, b = bounds
                runner(f'am task resize {shlex.quote(info["task_id"])} {l} {t} {r} {b} 2>/dev/null || true', timeout=10.0)
            top_act = info.get('top_activity') or ''
            is_transient = ('ActivitySplash' in top_act) or ('ActivityProtocolLaunch' in top_act)
            if top_act and f'{pkg}/' in top_act and not is_transient:
                cleared = True
                break

    if not cleared:
        # Reenvia deep link caso tenha parado na tela Home após ActivitySplash
        runner(
            f'am start {mode_flag} -a android.intent.action.VIEW -d {shlex.quote(url)} -p {shlex.quote(pkg)}',
            timeout=20.0,
        )
    if wmode == 'freeform' and bounds:
        already_sized = bool(last_info and _bounds_close_enough(last_info.get('bounds'), bounds) and cleared)
        if not already_sized:
            resize_freeform_task(cfg, task_id=(last_info.get('task_id') if last_info else None), shell_fn=runner)
        sleep_fn(0.6)
        stack_check = runner('am stack list 2>/dev/null || true', timeout=10.0).decode('utf-8', errors='replace')
        info2 = _parse_stack_list_for_pkg(stack_check, pkg)
        if info2 is None or not _bounds_close_enough(info2.get('bounds'), bounds):
            resize_freeform_task(cfg, task_id=(info2.get('task_id') if info2 else None), shell_fn=runner)

    return {
        'package': pkg,
        'launch_epoch': launch_epoch,
        'splash_cleared': cleared,
        'window_mode': wmode or 'fullscreen',
    }


_HOME_RETURN_FILTERS = (
    'returnToLuaApp',
    'App not yet initialized',
    'onLuaAppDidReturn',
    'setStage: (stage:LuaApp)',
    'DataModel Loading rbxasset://places/Mobile.rbxl',
    '[FLog::SessionTransitionFSM] Entered app session.',
    'Joining game',
    'leaveLuaApp',
    'launchUGCGame',
    'startUGCGame',
    'gamejoin.roblox.com',
)


def _to_roblox_protocol_url(url: str) -> str:
    """Converte deep link https://www.roblox.com/games/start?placeId=X para roblox://experiences/start?placeId=X."""
    m = _DEEP_LINK_RE.fullmatch(url or '')
    if not m:
        return url
    return f'roblox://experiences/start?placeId={m.group(1)}'


def classify_home_return_log(
    lines: Iterable[str],
    *,
    since_epoch: float,
) -> Tuple[bool, str]:
    """Analisa linhas do Player.log após clicar Cancel/Leave para saber se o Roblox já voltou à tela inicial (LuaApp)."""
    cold_lua_app = False
    lua_app_returned = False
    app_session_entered = False
    already_joining = False

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        ts = parse_log_epoch(line)
        if ts is not None and abs(since_epoch - ts) < 86400 and ts < (since_epoch - 1.5):
            continue
        if '! Joining game' in line and (ts is None or ts >= since_epoch):
            already_joining = True
        if 'App not yet initialized' in line or 'DataModel Loading rbxasset://places/Mobile.rbxl' in line:
            cold_lua_app = True
        if (
            'onLuaAppDidReturn' in line
            or 'setStage: (stage:LuaApp)' in line
            or 'returnToLuaApp: (in LuaApp stage)' in line
        ):
            lua_app_returned = True
        if '[FLog::SessionTransitionFSM] Entered app session.' in line:
            app_session_entered = True

    if already_joining:
        return True, 'already_joining'
    if cold_lua_app:
        return (True, 'lua_app_entered') if app_session_entered else (False, 'lua_app_booting')
    if app_session_entered:
        return True, 'lua_app_entered'
    if lua_app_returned:
        return True, 'lua_app_resumed'
    return False, 'waiting_lua_app'


def _has_join_started_since(lines: Iterable[str], *, since_epoch: float) -> bool:
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        ts = parse_log_epoch(line)
        if ts is not None and abs(since_epoch - ts) < 86400 and ts < (since_epoch - 0.5):
            continue
        if (
            'leaveLuaApp' in line
            or 'launchUGCGame' in line
            or 'startUGCGame' in line
            or '! Joining game' in line
            or 'gamejoin.roblox.com' in line
        ):
            return True
    return False


def _read_home_return_log_lines(pkg: str, runner: Callable[..., bytes]) -> Optional[List[str]]:
    logs_dir = shlex.quote(f'/data/data/{pkg}/files/appData/logs')
    q_pkg = shlex.quote(pkg)
    grep_flags = ' '.join(f'-e {shlex.quote(p)}' for p in _HOME_RETURN_FILTERS)
    cmd = (
        f'LATEST=$(ls -1t {logs_dir}/*_Player_*_last.log 2>/dev/null | head -n 1); '
        f'if [ -n "$LATEST" ]; then echo "===HOME_LOG==="; grep -F {grep_flags} "$LATEST" 2>/dev/null | tail -n 80; '
        f'else P=$(pidof {q_pkg} 2>/dev/null | awk \'{{print $1}}\'); '
        f'if [ -n "$P" ]; then echo "===HOME_LOG==="; logcat -d --pid="$P" 2>/dev/null | grep -F {grep_flags} | tail -n 80; fi; fi'
    )
    out = runner(cmd, timeout=10.0).decode('utf-8', errors='replace')
    if '===HOME_LOG===' not in out:
        return None
    _, tail = out.split('===HOME_LOG===', 1)
    return tail.splitlines()


def wait_for_roblox_home_after_cancel(
    pkg: str,
    *,
    cancel_epoch: float,
    max_wait_seconds: float = 20.0,
    poll_seconds: float = 0.25,
    shell_fn: Optional[Callable[..., bytes]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Tuple[bool, str, float]:
    """Aguarda ativamente o Roblox voltar para a tela inicial (LuaApp) após clicar em Cancel/Leave."""
    runner = shell_fn or (lambda cmd, **kw: run_shell(cmd, as_root=True, timeout=kw.get('timeout', 10.0)))
    t0 = clock_fn()
    deadline = t0 + max(0.0, max_wait_seconds)
    last_reason = 'timeout'

    while True:
        lines = _read_home_return_log_lines(pkg, runner)
        if lines is None:
            return False, 'no_log', max(0.0, clock_fn() - t0)
        ready, reason = classify_home_return_log(lines, since_epoch=cancel_epoch)
        last_reason = reason
        if ready:
            if reason == 'lua_app_entered':
                sleep_fn(0.6)
            elif reason == 'lua_app_resumed':
                sleep_fn(0.25)
            return True, reason, max(0.0, clock_fn() - t0)
        rem = deadline - clock_fn()
        if rem <= 0.0:
            return False, last_reason, max(0.0, clock_fn() - t0)
        sleep_fn(min(poll_seconds, rem))


def rejoin_blox_fruits(
    cfg: Dict[str, Any],
    *,
    workspace_dir: str = DEFAULT_WORKSPACE_DIR,
    leave_wait_seconds: float = 0.35,
    wait_for_home: bool = True,
    home_wait_seconds: float = 20.0,
    cancel_epoch: Optional[float] = None,
    shell_fn: Optional[Callable[..., bytes]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Reenvia o deep link do Blox Fruits sem fechar o Roblox (aguarda voltar à Home após Cancel/Leave)."""
    pkg = cfg.get('roblox_package', DEFAULT_ROBLOX_PACKAGE)
    url = cfg.get('blox_fruits_url', DEFAULT_BLOX_FRUITS_URL)
    if not valid_package(pkg) or not valid_deep_link(url):
        raise ValueError('Pacote ou deep link Blox Fruits inválido')
    bounds = normalize_window_bounds(cfg.get('window_bounds'))
    wmode = normalize_window_mode(cfg.get('window_mode'), has_bounds=(bounds is not None))
    runner = shell_fn or (lambda cmd, **kw: run_shell(cmd, as_root=True, timeout=kw.get('timeout', 25.0)))

    home_ready = False
    home_reason = 'skipped'
    home_wait_elapsed = 0.0
    if wait_for_home:
        ref_epoch = float(cancel_epoch) if cancel_epoch is not None else (time.time() - 1.0)
        home_ready, home_reason, home_wait_elapsed = wait_for_roblox_home_after_cancel(
            pkg,
            cancel_epoch=ref_epoch,
            max_wait_seconds=home_wait_seconds,
            shell_fn=runner,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
        )
        if not home_ready and home_reason == 'no_log' and leave_wait_seconds > 0:
            sleep_fn(leave_wait_seconds)
    elif leave_wait_seconds > 0:
        sleep_fn(leave_wait_seconds)

    clear_telemetry_file(workspace_dir=workspace_dir, username=cfg.get('username'), shell_fn=runner)
    mode_flag = f'--windowingMode {_WINDOW_MODE_CODES[wmode]}' if (wmode and wmode != 'fullscreen') else ''
    launch_ts = time.time()
    launch_epoch = int(launch_ts)
    if home_reason != 'already_joining':
        # Em app já aberto na Home (LuaApp), o protocolo nativo `roblox://experiences/start?placeId=...`
        # direcionado ao ActivityProtocolLaunch dispara `launchUGCGame` na 1ª tentativa (enquanto `https://`
        # frequentemente era ignorado pela instância ativa).
        proto_url = _to_roblox_protocol_url(url)
        first_cmd = (
            f'am start {mode_flag} -a android.intent.action.VIEW -d {shlex.quote(proto_url)} '
            f'-n {shlex.quote(pkg)}/com.roblox.client.ActivityProtocolLaunch'
            if proto_url.startswith('roblox://')
            else f'am start {mode_flag} -a android.intent.action.VIEW -d {shlex.quote(url)} -p {shlex.quote(pkg)}'
        )
        runner(first_cmd, timeout=20.0)
        if wait_for_home and home_reason != 'no_log':
            # Polling rápido (~0.35s até 2.1s) para sair assim que `launchUGCGame` / `Joining game` logar.
            confirm_deadline = clock_fn() + 2.1
            started = False
            while True:
                rem = confirm_deadline - clock_fn()
                if rem <= 0.0:
                    break
                sleep_fn(min(0.35, rem))
                post_lines = _read_home_return_log_lines(pkg, runner)
                if post_lines is None:
                    started = True
                    break
                if _has_join_started_since(post_lines, since_epoch=launch_ts):
                    started = True
                    break
            if not started:
                launch_ts = time.time()
                launch_epoch = int(launch_ts)
                runner(
                    f'am start {mode_flag} -a android.intent.action.VIEW -d {shlex.quote(url)} -p {shlex.quote(pkg)}',
                    timeout=20.0,
                )

    if wmode == 'freeform' and bounds:
        stack_raw = runner('am stack list 2>/dev/null || true', timeout=10.0).decode('utf-8', errors='replace')
        info = _parse_stack_list_for_pkg(stack_raw, pkg)
        if info is None or not _bounds_close_enough(info.get('bounds'), bounds):
            resize_freeform_task(cfg, task_id=(info.get('task_id') if info else None), shell_fn=runner)

    return {
        'package': pkg,
        'launch_epoch': launch_epoch,
        'launch_ts': launch_ts,
        'rejoin_only': True,
        'home_ready': home_ready,
        'home_reason': home_reason,
        'home_wait_elapsed': round(home_wait_elapsed, 2),
        'window_mode': wmode or 'fullscreen',
    }


def extract_roblox_cookie(
    cfg: Dict[str, Any],
    *,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> Optional[str]:
    """Extrai o cookie `.ROBLOSECURITY` do WebView SQLite do pacote Roblox no Android."""
    pkg = cfg.get('roblox_package') or DEFAULT_ROBLOX_PACKAGE
    if not valid_package(pkg):
        return None
    runner = shell_fn or (lambda cmd, timeout=15.0: run_shell(cmd, as_root=True, timeout=timeout))
    src_db = f'/data/data/{pkg}/app_webview/Default/Cookies'
    tmp_db = f'/data/local/tmp/_cb_ck_{pkg}_{os.getpid()}.db'
    copy_cmd = (
        f'if [ -f {shlex.quote(src_db)} ]; then '
        f'cp {shlex.quote(src_db)} {shlex.quote(tmp_db)} && chmod 644 {shlex.quote(tmp_db)}; '
        f'for suf in -wal -shm; do '
        f'if [ -f {shlex.quote(src_db)}"$suf" ]; then '
        f'cp {shlex.quote(src_db)}"$suf" {shlex.quote(tmp_db)}"$suf" && chmod 644 {shlex.quote(tmp_db)}"$suf"; '
        f'fi; done; '
        f'echo OK; fi'
    )
    try:
        out = runner(copy_cmd, timeout=15.0).decode('utf-8', errors='replace').strip()
        if 'OK' not in out or not Path(tmp_db).is_file():
            return None
        conn = sqlite3.connect(f'file:{tmp_db}?mode=ro', uri=True)
        try:
            row = conn.execute(
                "SELECT value FROM cookies WHERE host_key LIKE '%roblox.com' AND name = '.ROBLOSECURITY' "
                "ORDER BY last_access_utc DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            return None
        val = str(row[0]).strip()
        return val if val.startswith('_|WARNING:') else None
    except Exception:
        return None
    finally:
        try:
            runner(f'rm -f {shlex.quote(tmp_db)} {shlex.quote(tmp_db)}-wal {shlex.quote(tmp_db)}-shm', timeout=10.0)
        except Exception:
            pass


def parse_logged_in_username_from_probe_blobs(
    app_storage_raw: str,
    prefs_xml_raw: str = '',
) -> Optional[str]:
    """Extrai o Username atual de `appStorage.json` ou `shared_prefs/prefs.xml`."""
    if app_storage_raw and app_storage_raw.strip():
        try:
            data = json.loads(app_storage_raw)
            if isinstance(data, dict):
                uname = str(data.get('Username') or '').strip()
                if uname:
                    return uname
        except (ValueError, TypeError):
            pass
    if prefs_xml_raw and prefs_xml_raw.strip():
        try:
            root = ET.fromstring(prefs_xml_raw)
            for el in root.findall('string'):
                if el.attrib.get('name') == 'username':
                    uname = (el.text or '').strip()
                    if uname:
                        return uname
        except ET.ParseError:
            pass
    return None


def detect_logged_in_username(
    cfg: Dict[str, Any],
    *,
    shell_fn: Optional[Callable[..., bytes]] = None,
) -> Optional[str]:
    """Lê o Username logado atualmente no pacote Roblox via `appStorage.json` / `prefs.xml`."""
    pkg = cfg.get('roblox_package') or DEFAULT_ROBLOX_PACKAGE
    if not valid_package(pkg):
        return None
    runner = shell_fn or (lambda cmd, timeout=10.0: run_shell(cmd, as_root=True, timeout=timeout))
    st_path = f'/data/data/{pkg}/files/appData/LocalStorage/appStorage.json'
    pf_path = f'/data/data/{pkg}/shared_prefs/prefs.xml'
    cmd = (
        f'echo "===APPSTORAGE==="; '
        f'if [ -f {shlex.quote(st_path)} ]; then cat {shlex.quote(st_path)} 2>/dev/null; fi; '
        f'echo ""; echo "===PREFSXML==="; '
        f'if [ -f {shlex.quote(pf_path)} ]; then cat {shlex.quote(pf_path)} 2>/dev/null; fi'
    )
    try:
        raw = runner(cmd, timeout=10.0).decode('utf-8', errors='replace')
    except Exception:
        return None
    marker_a = '===APPSTORAGE==='
    marker_b = '===PREFSXML==='
    if marker_a not in raw or marker_b not in raw:
        return None
    after_a = raw.split(marker_a, 1)[1]
    st_raw, pf_raw = after_a.split(marker_b, 1)
    return parse_logged_in_username_from_probe_blobs(st_raw.strip(), pf_raw.strip())

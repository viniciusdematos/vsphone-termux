"""Healthchecker diário de contas Roblox para o Painel VSPhone.

Pure Python 3.9+ stdlib (urllib.request + threading + json + plistlib + subprocess).
- Verificação híbrida direto do Mac (com jitter aleatório entre contas e backoff em HTTP 429):
  1. Camada pública: `users.roblox.com/v1/usernames/users` (se faltar user_id) e
     `users.roblox.com/v1/users/{id}` (`isBanned`) para confirmar ban permanente mesmo sem cookie.
  2. Camada autenticada (quando há `.ROBLOSECURITY` salvo): `users.roblox.com/v1/users/authenticated`
     e `usermoderation.roblox.com/v1/not-approved` para diferenciar ban permanente, ban temporário /
     warning / AccountLock e cookie expirado/inválido.
- Transição de estado: move o status principal para `banida` somente em banimento permanente
  confirmado; moderação temporária, warning e cookie expirado mantêm o status atual com alerta visual.
- Scheduler diário embutido (horário BRT + catch-up automático se >24h) + CLI para `launchd`.
- Alertas via UI, Discord Webhook (imediato quando piora + resumo diário opcional) e macOS.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import datetime as dt
import json
import os
from pathlib import Path
import plistlib
import random
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from panel.store import AccountStore, HEALTH_ALERT_STATUSES, TZ, VALID_STATUSES

PANEL_ROOT = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = PANEL_ROOT / 'data'
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / 'accounts.sqlite3'
DEFAULT_CONFIG_PATH = DEFAULT_DATA_DIR / 'healthcheck_config.json'
DEFAULT_LAUNCHD_LOG_PATH = DEFAULT_DATA_DIR / 'healthcheck_launchd.log'

LAUNCHD_LABEL = 'com.vsphone.panel.healthcheck'
LAUNCHD_PLIST_PATH = Path.home() / 'Library' / 'LaunchAgents' / f'{LAUNCHD_LABEL}.plist'

BATCH_TRIGGERS = ('scheduled', 'catchup', 'manual_all', 'cli')
PROBLEM_HEALTH_STATUSES = frozenset({'banida', 'moderada', 'cookie_invalido'})

_USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)

_PERMANENT_PUNISHMENT_TOKENS = (
    'delete',
    'deleted',
    'terminate',
    'terminated',
    'permanent',
    'poison',
)

_TIME_RE = re.compile(r'^([01]?\d|2[0-3]):([0-5]\d)$')

COLOR_OK = 0x10B981
COLOR_WARN = 0xF97316
COLOR_ERROR = 0xDC2626
COLOR_INFO = 0x3B82F6

HttpResponse = Tuple[int, Dict[str, str], bytes]
HttpCallable = Callable[[str, str, Dict[str, str], Optional[bytes], float], HttpResponse]


def _now_brt() -> dt.datetime:
    return dt.datetime.now(TZ)


def _iso_brt(ts: Optional[dt.datetime] = None) -> str:
    return (ts or _now_brt()).astimezone(TZ).isoformat(timespec='seconds')


def _parse_iso(raw: str) -> Optional[dt.datetime]:
    s = (raw or '').strip()
    if not s:
        return None
    try:
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=TZ)
        return parsed.astimezone(TZ)
    except ValueError:
        return None


def normalize_cookie(raw: str) -> str:
    c = (raw or '').strip()
    if c.lower().startswith('.roblosecurity='):
        c = c.split('=', 1)[1].strip()
    if c.startswith('"') and c.endswith('"') and len(c) > 2:
        c = c[1:-1].strip()
    return c


def parse_schedule_time(raw: str) -> Tuple[int, int]:
    s = (raw or '').strip()
    m = _TIME_RE.match(s)
    if not m:
        raise ValueError(f'Horário inválido: {raw!r} (use HH:MM, ex: 09:00)')
    return int(m.group(1)), int(m.group(2))


def is_valid_discord_webhook(url: str) -> bool:
    s = (url or '').strip()
    if not s:
        return True
    return (
        s.startswith('https://discord.com/api/webhooks/')
        or s.startswith('https://discordapp.com/api/webhooks/')
    )


@dataclass
class HealthCheckConfig:
    enabled: bool = True
    schedule_time: str = '09:00'
    catchup_hours: float = 24.0
    target_statuses: Tuple[str, ...] = ('pronta', 'anunciada')
    jitter_min_seconds: float = 1.5
    jitter_max_seconds: float = 4.0
    request_timeout_seconds: float = 15.0
    discord_webhook_url: str = ''
    discord_notify_daily_summary: bool = False
    macos_notifications: bool = True

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d['target_statuses'] = list(self.target_statuses)
        return d

    @classmethod
    def from_dict(cls, raw: Optional[Dict[str, Any]]) -> 'HealthCheckConfig':
        if not isinstance(raw, dict):
            return cls()
        base = cls()

        enabled = bool(raw.get('enabled', base.enabled))

        raw_time = str(raw.get('schedule_time', base.schedule_time) or base.schedule_time).strip()
        h, m = parse_schedule_time(raw_time)
        schedule_time = f'{h:02d}:{m:02d}'

        try:
            catchup = float(raw.get('catchup_hours', base.catchup_hours))
        except (TypeError, ValueError):
            catchup = base.catchup_hours
        catchup = max(1.0, min(168.0, catchup))

        raw_targets = raw.get('target_statuses', base.target_statuses)
        if isinstance(raw_targets, (list, tuple)):
            targets = tuple(
                s.strip().lower()
                for s in raw_targets
                if isinstance(s, str) and s.strip().lower() in VALID_STATUSES
            )
        else:
            targets = base.target_statuses
        if not targets:
            targets = base.target_statuses

        try:
            j_min = float(raw.get('jitter_min_seconds', base.jitter_min_seconds))
        except (TypeError, ValueError):
            j_min = base.jitter_min_seconds
        try:
            j_max = float(raw.get('jitter_max_seconds', base.jitter_max_seconds))
        except (TypeError, ValueError):
            j_max = base.jitter_max_seconds
        j_min = max(0.0, min(60.0, j_min))
        j_max = max(j_min, min(120.0, j_max))

        try:
            req_timeout = float(raw.get('request_timeout_seconds', base.request_timeout_seconds))
        except (TypeError, ValueError):
            req_timeout = base.request_timeout_seconds
        req_timeout = max(3.0, min(60.0, req_timeout))

        webhook_url = str(raw.get('discord_webhook_url', base.discord_webhook_url) or '').strip()
        if webhook_url and not is_valid_discord_webhook(webhook_url):
            raise ValueError('URL do Discord Webhook deve começar com https://discord.com/api/webhooks/')

        return cls(
            enabled=enabled,
            schedule_time=schedule_time,
            catchup_hours=catchup,
            target_statuses=targets,
            jitter_min_seconds=j_min,
            jitter_max_seconds=j_max,
            request_timeout_seconds=req_timeout,
            discord_webhook_url=webhook_url,
            discord_notify_daily_summary=bool(raw.get('discord_notify_daily_summary', base.discord_notify_daily_summary)),
            macos_notifications=bool(raw.get('macos_notifications', base.macos_notifications)),
        )


def load_config(config_path: Path) -> HealthCheckConfig:
    path = Path(config_path)
    if not path.is_file():
        return HealthCheckConfig()
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        return HealthCheckConfig.from_dict(raw)
    except Exception:
        return HealthCheckConfig()


def save_config(config_path: Path, cfg: HealthCheckConfig) -> HealthCheckConfig:
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return cfg


def default_http_request(
    method: str,
    url: str,
    headers: Dict[str, str],
    body: Optional[bytes],
    timeout: float,
) -> HttpResponse:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        try:
            raw = err.read()
        except Exception:
            raw = b''
        return int(err.code), hdrs, raw


def _http_json_with_retry(
    http_fn: HttpCallable,
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
    max_429_retries: int = 2,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[int, Optional[Any], str]:
    req_headers = {
        'Accept': 'application/json',
        'User-Agent': _USER_AGENT,
        **(headers or {}),
    }
    body_bytes: Optional[bytes] = None
    if json_body is not None:
        body_bytes = json.dumps(json_body).encode('utf-8')
        req_headers.setdefault('Content-Type', 'application/json')

    for attempt in range(max_429_retries + 1):
        status, resp_headers, raw = http_fn(method, url, req_headers, body_bytes, timeout)
        text = raw.decode('utf-8', errors='replace')
        if status == 429 and attempt < max_429_retries:
            retry_after = 2.0 * (attempt + 1)
            raw_ra = resp_headers.get('retry-after', '').strip()
            if raw_ra:
                try:
                    retry_after = max(0.5, min(12.0, float(raw_ra)))
                except ValueError:
                    pass
            sleep_fn(retry_after)
            continue
        parsed: Optional[Any] = None
        if text.strip():
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
        return status, parsed, text

    return 429, None, 'Rate limited'


def _extract_roblox_error_text(parsed: Optional[Any], raw_text: str) -> str:
    if isinstance(parsed, dict):
        errs = parsed.get('errors')
        if isinstance(errs, list) and errs and isinstance(errs[0], dict):
            code = errs[0].get('code')
            msg = str(errs[0].get('message') or '').strip()
            if code is not None and msg:
                return f'code={code}: {msg}'
            if msg:
                return msg
    return (raw_text or '').strip()[:160]


def _classify_moderation_payload(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Interpreta payload de `usermoderation.roblox.com/v1/not-approved`.

    Retorna None quando não há punição ativa (`{}`), ou um dict com `permanent: bool`,
    `punishment_type`, `punishment_id`, `end_date`, `message`.
    """
    if not isinstance(payload, dict) or not payload:
        return None
    p_type = str(payload.get('punishmentTypeDescription') or '').strip()
    p_id = payload.get('punishmentId')
    msg = str(payload.get('messageToUser') or '').strip()
    begin_date = str(payload.get('beginDate') or '').strip()
    end_date = str(payload.get('endDate') or '').strip()
    if not any([p_type, p_id is not None, msg, begin_date, end_date]):
        return None

    low_type = p_type.lower()
    is_perm = any(tok in low_type for tok in _PERMANENT_PUNISHMENT_TOKENS) and not end_date
    return {
        'permanent': is_perm,
        'punishment_type': p_type or 'Moderação ativa',
        'punishment_id': str(p_id) if p_id is not None else '',
        'begin_date': begin_date,
        'end_date': end_date,
        'message': msg[:240],
    }


def check_roblox_account_health(
    account: Dict[str, Any],
    *,
    http_fn: HttpCallable = default_http_request,
    timeout: float = 15.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Executa checagem híbrida (pública + autenticada) de uma conta Roblox.

    Retorna dict com:
    - `health_status`: 'ativa' | 'banida' | 'moderada' | 'cookie_invalido' | 'erro'
    - `health_detail`: descrição legível
    - `is_permanent_ban`: bool (True somente quando ban permanente foi confirmado)
    - `roblox_user_id`: int | None
    - `meta`: metadados estruturados (sem jamais incluir o cookie)
    """
    username = str(account.get('username') or '').strip()
    cookie = normalize_cookie(str(account.get('cookies') or ''))
    user_id = account.get('roblox_user_id')
    try:
        user_id = int(user_id) if user_id is not None and str(user_id).strip() != '' else None
    except (TypeError, ValueError):
        user_id = None

    meta: Dict[str, Any] = {
        'has_cookie': bool(cookie),
        'check_mode': 'hybrid' if cookie else 'public_only',
    }
    errors: List[str] = []

    public_banned: Optional[bool] = None
    public_name: str = ''
    public_not_found = False

    def _query_public_profile(uid: int) -> None:
        nonlocal public_banned, public_name, public_not_found
        try:
            st, data, raw = _http_json_with_retry(
                http_fn,
                'GET',
                f'https://users.roblox.com/v1/users/{uid}',
                timeout=timeout,
                sleep_fn=sleep_fn,
            )
            meta['public_http_status'] = st
            if st == 200 and isinstance(data, dict):
                public_banned = bool(data.get('isBanned'))
                public_name = str(data.get('name') or '').strip()
                meta['public_is_banned'] = public_banned
                if public_name:
                    meta['public_name'] = public_name
            elif st == 404:
                public_not_found = True
            else:
                errors.append(f'Perfil público HTTP {st} ({_extract_roblox_error_text(data, raw)})')
        except Exception as exc:
            errors.append(f'Erro de rede no perfil público: {exc}')

    # 1. Resolve user_id via API pública se não existir no banco
    if user_id is None and username:
        try:
            st, data, raw = _http_json_with_retry(
                http_fn,
                'POST',
                'https://users.roblox.com/v1/usernames/users',
                json_body={'usernames': [username], 'excludeBannedUsers': False},
                timeout=timeout,
                sleep_fn=sleep_fn,
            )
            meta['lookup_http_status'] = st
            if st == 200 and isinstance(data, dict):
                rows = data.get('data') or []
                if isinstance(rows, list) and rows and isinstance(rows[0], dict) and rows[0].get('id') is not None:
                    user_id = int(rows[0]['id'])
                    public_name = str(rows[0].get('name') or '').strip()
                else:
                    public_not_found = True
            else:
                errors.append(f'Lookup username HTTP {st} ({_extract_roblox_error_text(data, raw)})')
        except Exception as exc:
            errors.append(f'Erro de rede ao resolver username: {exc}')

    if user_id is not None:
        _query_public_profile(user_id)

    # 2. Camada autenticada (quando há cookie salvo)
    auth_ok = False
    auth_cookie_invalid = False
    auth_moderated = False
    auth_mismatch = False
    auth_detail = ''
    mod_info: Optional[Dict[str, Any]] = None
    mod_checked_clean = False

    if cookie:
        cookie_hdr = {'Cookie': f'.ROBLOSECURITY={cookie}'}
        try:
            st_auth, data_auth, raw_auth = _http_json_with_retry(
                http_fn,
                'GET',
                'https://users.roblox.com/v1/users/authenticated',
                headers=cookie_hdr,
                timeout=timeout,
                sleep_fn=sleep_fn,
            )
            meta['auth_http_status'] = st_auth
            if st_auth == 200 and isinstance(data_auth, dict):
                auth_name = str(data_auth.get('name') or '').strip()
                auth_id = data_auth.get('id')
                if auth_name:
                    meta['auth_name'] = auth_name
                if auth_id is not None and user_id is None:
                    try:
                        user_id = int(auth_id)
                    except (TypeError, ValueError):
                        pass
                    if user_id is not None and public_banned is None:
                        _query_public_profile(user_id)
                if username and auth_name and auth_name.lower() != username.lower():
                    auth_mismatch = True
                    auth_detail = f'Cookie pertence à conta "{auth_name}", mas o cadastro espera "{username}"'
                else:
                    auth_ok = True
            elif st_auth == 403 and 'moderated' in raw_auth.lower():
                auth_moderated = True
                auth_detail = f'Conta moderada/bloqueada na API autenticada (HTTP 403: {_extract_roblox_error_text(data_auth, raw_auth)})'
            elif st_auth in (401, 403):
                auth_cookie_invalid = True
                err_txt = _extract_roblox_error_text(data_auth, raw_auth)
                auth_detail = f'Cookie expirado ou inválido (HTTP {st_auth}{f" — {err_txt}" if err_txt else ""})'
            else:
                errors.append(f'Auth HTTP {st_auth} ({_extract_roblox_error_text(data_auth, raw_auth)})')
        except Exception as exc:
            errors.append(f'Erro de rede na validação do cookie: {exc}')

        # Consulta endpoint de moderação se o cookie respondeu 200 ou 403 moderated
        if (auth_ok or auth_moderated) and not auth_mismatch:
            try:
                st_mod, data_mod, raw_mod = _http_json_with_retry(
                    http_fn,
                    'GET',
                    'https://usermoderation.roblox.com/v1/not-approved',
                    headers=cookie_hdr,
                    timeout=timeout,
                    sleep_fn=sleep_fn,
                )
                meta['moderation_http_status'] = st_mod
                if st_mod == 200 and isinstance(data_mod, dict):
                    parsed_mod = _classify_moderation_payload(data_mod)
                    if parsed_mod is not None:
                        mod_info = parsed_mod
                        meta['moderation'] = parsed_mod
                    else:
                        mod_checked_clean = True
                elif st_mod == 403 and 'moderated' in raw_mod.lower():
                    auth_moderated = True
                elif st_mod == 401:
                    if not auth_moderated:
                        auth_cookie_invalid = True
                        auth_detail = 'Cookie rejeitado no endpoint de moderação (HTTP 401)'
                elif st_mod not in (200, 404):
                    errors.append(f'Moderação HTTP {st_mod} ({_extract_roblox_error_text(data_mod, raw_mod)})')
            except Exception as exc:
                errors.append(f'Erro de rede na checagem de moderação: {exc}')

    # 3. Veredito determinístico
    if public_banned is True or (mod_info is not None and mod_info.get('permanent')):
        parts = []
        if public_banned is True:
            parts.append('isBanned=true no perfil público')
        if mod_info is not None:
            p_desc = mod_info.get('punishment_type') or 'Ban permanente'
            parts.append(p_desc)
            if mod_info.get('message'):
                parts.append(mod_info['message'])
        return {
            'health_status': 'banida',
            'health_detail': 'Banimento permanente confirmado: ' + ' · '.join(parts),
            'is_permanent_ban': True,
            'roblox_user_id': user_id,
            'meta': meta,
        }

    if mod_info is not None or auth_moderated:
        parts = []
        if mod_info is not None:
            parts.append(mod_info.get('punishment_type') or 'Moderação ativa')
            if mod_info.get('end_date'):
                parts.append(f'até {mod_info["end_date"]}')
            if mod_info.get('message'):
                parts.append(mod_info['message'])
        elif auth_detail:
            parts.append(auth_detail)
        else:
            parts.append('Moderação/AccountLock detectada (HTTP 403)')
        return {
            'health_status': 'moderada',
            'health_detail': ' · '.join(parts),
            'is_permanent_ban': False,
            'roblox_user_id': user_id,
            'meta': meta,
        }

    if auth_mismatch or auth_cookie_invalid:
        prefix = 'Perfil público ativo (isBanned=false), mas ' if public_banned is False else ''
        return {
            'health_status': 'cookie_invalido',
            'health_detail': prefix + (auth_detail or 'Cookie .ROBLOSECURITY inválido ou expirado'),
            'is_permanent_ban': False,
            'roblox_user_id': user_id,
            'meta': meta,
        }

    if errors:
        return {
            'health_status': 'erro',
            'health_detail': '; '.join(errors)[:500],
            'is_permanent_ban': False,
            'roblox_user_id': user_id,
            'meta': meta,
        }

    if public_not_found and not auth_ok:
        return {
            'health_status': 'erro',
            'health_detail': f'Usuário "{username}" não encontrado na API pública do Roblox',
            'is_permanent_ban': False,
            'roblox_user_id': user_id,
            'meta': meta,
        }

    if cookie and auth_ok and (mod_checked_clean or public_banned is False):
        return {
            'health_status': 'ativa',
            'health_detail': 'Ativa (perfil público, cookie e moderação OK)',
            'is_permanent_ban': False,
            'roblox_user_id': user_id,
            'meta': meta,
        }

    if public_banned is False and not cookie:
        return {
            'health_status': 'ativa',
            'health_detail': 'Ativa (checagem pública OK; sem cookie salvo para detectar ban temporário)',
            'is_permanent_ban': False,
            'roblox_user_id': user_id,
            'meta': meta,
        }

    return {
        'health_status': 'erro',
        'health_detail': 'Resultado inconclusivo na consulta à API do Roblox',
        'is_permanent_ban': False,
        'roblox_user_id': user_id,
        'meta': meta,
    }


def is_health_worsening(
    prev_health: str,
    new_health: str,
    prev_meta: Optional[Dict[str, Any]] = None,
    new_meta: Optional[Dict[str, Any]] = None,
) -> bool:
    """Retorna True somente quando uma conta entra em problema ou piora/muda de tipo de problema."""
    new_h = (new_health or '').strip().lower()
    prev_h = (prev_health or '').strip().lower()
    if new_h not in PROBLEM_HEALTH_STATUSES:
        return False
    if prev_h != new_h:
        return True
    if new_h == 'moderada':
        prev_pid = str(((prev_meta or {}).get('moderation') or {}).get('punishment_id') or '').strip()
        new_pid = str(((new_meta or {}).get('moderation') or {}).get('punishment_id') or '').strip()
        if new_pid and prev_pid and new_pid != prev_pid:
            return True
    return False


def send_discord_webhook(url: str, payload: Dict[str, Any], *, timeout: float = 10.0) -> int:
    clean_url = (url or '').strip()
    if not clean_url or not is_valid_discord_webhook(clean_url):
        raise ValueError('Discord Webhook URL inválida ou ausente')
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        clean_url,
        data=body,
        method='POST',
        headers={
            'Content-Type': 'application/json',
            'User-Agent': 'VSPhonePanelHealthcheck/1.0',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        if err.code == 429:
            retry_after = 2.0
            try:
                data = json.loads(err.read().decode('utf-8', errors='replace'))
                retry_after = min(10.0, float(data.get('retry_after', 2.0)))
            except Exception:
                pass
            time.sleep(retry_after)
            with urllib.request.urlopen(req, timeout=timeout) as resp2:
                return int(resp2.status)
        raise


def notify_macos(title: str, message: str) -> None:
    if sys.platform != 'darwin':
        return
    try:
        safe_title = title.replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ')
        safe_msg = message.replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ')
        subprocess.run(
            ['/usr/bin/osascript', '-e', f'display notification "{safe_msg}" with title "{safe_title}"'],
            capture_output=True,
            timeout=5,
        )
    except Exception:
        pass


_HEALTH_LABEL_PT = {
    'ativa': 'Ativa',
    'banida': 'Banida (permanente)',
    'moderada': 'Moderada / Ban temp.',
    'cookie_invalido': 'Cookie expirado/inválido',
    'erro': 'Erro na checagem',
}


def build_immediate_alert_payload(worsened_items: List[Dict[str, Any]], *, trigger: str) -> Dict[str, Any]:
    has_ban = any(item['health_status'] == 'banida' for item in worsened_items)
    color = COLOR_ERROR if has_ban else COLOR_WARN
    title = (
        f'🚨 Alerta de Saúde — {len(worsened_items)} conta(s) com novo problema'
        if has_ban
        else f'⚠️ Alerta de Saúde — {len(worsened_items)} conta(s) precisam de atenção'
    )
    fields: List[Dict[str, Any]] = []
    for item in worsened_items[:20]:
        hs = item['health_status']
        label = _HEALTH_LABEL_PT.get(hs, hs)
        moved_note = ' · status movido para **banida**' if item.get('moved_to_banned') else f' · status mantido (**{item.get("status")}**)'
        val = f'Resultado: **{label}**{moved_note}\nDetalhe: {str(item.get("health_detail") or "-")[:280]}'
        fields.append({'name': f'{item["username"]}', 'value': val[:1024], 'inline': False})
    if len(worsened_items) > 20:
        fields.append({
            'name': 'Mais contas',
            'value': f'+{len(worsened_items) - 20} conta(s) adicionais — abra o Painel VSPhone para ver todas.',
            'inline': False,
        })
    return {
        'username': 'Painel VSPhone · Healthcheck',
        'embeds': [
            {
                'title': title[:256],
                'description': f'Execução `{trigger}` detectou piora de saúde em contas monitoradas.',
                'color': color,
                'fields': fields,
                'timestamp': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
                'footer': {'text': 'Painel VSPhone Healthchecker'},
            }
        ],
    }


def build_daily_summary_payload(
    run_record: Dict[str, Any],
    *,
    persistent_problems: List[Dict[str, Any]],
) -> Dict[str, Any]:
    total = int(run_record.get('total_checked') or 0)
    active = int(run_record.get('active_count') or 0)
    banned = int(run_record.get('banned_count') or 0)
    moderated = int(run_record.get('moderated_count') or 0)
    invalid_c = int(run_record.get('invalid_cookie_count') or 0)
    err_c = int(run_record.get('error_count') or 0)
    has_issues = (banned + moderated + invalid_c + err_c) > 0
    color = COLOR_WARN if has_issues else COLOR_OK
    title = '📋 Resumo Diário de Saúde — Painel VSPhone'
    fields: List[Dict[str, Any]] = [
        {'name': 'Verificadas', 'value': str(total), 'inline': True},
        {'name': 'Ativas', 'value': str(active), 'inline': True},
        {'name': 'Banidas', 'value': str(banned), 'inline': True},
        {'name': 'Moderadas', 'value': str(moderated), 'inline': True},
        {'name': 'Cookie inválido', 'value': str(invalid_c), 'inline': True},
        {'name': 'Erros transitórios', 'value': str(err_c), 'inline': True},
    ]
    if persistent_problems:
        lines = [
            f'• **{p["username"]}** (`{p["status"]}`): {_HEALTH_LABEL_PT.get(p["health_status"], p["health_status"])} — {str(p.get("health_detail") or "")[:120]}'
            for p in persistent_problems[:12]
        ]
        if len(persistent_problems) > 12:
            lines.append(f'... e +{len(persistent_problems) - 12} conta(s).')
        fields.append({
            'name': f'Pendências ainda abertas ({len(persistent_problems)})',
            'value': '\n'.join(lines)[:1024],
            'inline': False,
        })
    return {
        'username': 'Painel VSPhone · Healthcheck',
        'embeds': [
            {
                'title': title,
                'description': f'Gatilho: `{run_record.get("trigger")}` · Concluído em `{run_record.get("finished_at")}`',
                'color': color,
                'fields': fields,
                'timestamp': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
                'footer': {'text': 'Painel VSPhone Healthchecker'},
            }
        ],
    }


def compute_next_scheduled_run(
    cfg: HealthCheckConfig,
    *,
    now: Optional[dt.datetime] = None,
    last_batch_run: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    if not cfg.enabled:
        return None
    cur = (now or _now_brt()).astimezone(TZ)
    hour, minute = parse_schedule_time(cfg.schedule_time)
    today_target = cur.replace(hour=hour, minute=minute, second=0, microsecond=0)

    last_dt = _parse_iso(str((last_batch_run or {}).get('finished_at') or ''))
    already_ran_today = last_dt is not None and last_dt.date() >= cur.date()
    if cur < today_target and not already_ran_today:
        return today_target.isoformat(timespec='seconds')
    if cur >= today_target and not already_ran_today:
        return cur.isoformat(timespec='seconds')
    tomorrow_target = today_target + dt.timedelta(days=1)
    return tomorrow_target.isoformat(timespec='seconds')


class HealthCheckManager:
    """Orquestra verificações manuais, scheduler diário com catch-up e notificações."""

    def __init__(
        self,
        store: AccountStore,
        *,
        config_path: Optional[Path] = None,
        check_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        discord_fn: Optional[Callable[[str, Dict[str, Any]], int]] = None,
        macos_notify_fn: Optional[Callable[[str, str], None]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], dt.datetime] = _now_brt,
        rng_fn: Callable[[float, float], float] = random.uniform,
        log_fn: Optional[Callable[[str], None]] = None,
        poll_interval_seconds: float = 30.0,
        startup_delay_seconds: float = 8.0,
    ) -> None:
        self.store = store
        self.config_path = Path(config_path) if config_path is not None else (store.db_path.parent / 'healthcheck_config.json')
        self._check_fn = check_fn or check_roblox_account_health
        self._discord_fn = discord_fn or send_discord_webhook
        self._macos_notify_fn = macos_notify_fn or notify_macos
        self._sleep = sleep_fn
        self._now = now_fn
        self._rng = rng_fn
        self._log = log_fn or (lambda msg: print(f'[healthcheck] {msg}', flush=True))
        self.poll_interval_seconds = max(0.5, float(poll_interval_seconds))
        self.startup_delay_seconds = max(0.0, float(startup_delay_seconds))

        self._cfg_lock = threading.RLock()
        self._config = load_config(self.config_path)

        self._run_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._running = False
        self._progress: Dict[str, Any] = {}
        self._last_error = ''

        self._stop_evt = threading.Event()
        self._sched_thread: Optional[threading.Thread] = None

    def get_config(self) -> HealthCheckConfig:
        with self._cfg_lock:
            return HealthCheckConfig.from_dict(self._config.to_dict())

    def update_config(self, patch: Dict[str, Any]) -> HealthCheckConfig:
        if not isinstance(patch, dict):
            raise ValueError('Configuração deve ser um objeto JSON')
        with self._cfg_lock:
            merged = self._config.to_dict()
            for k, v in patch.items():
                if k in merged:
                    merged[k] = v
            new_cfg = HealthCheckConfig.from_dict(merged)
            save_config(self.config_path, new_cfg)
            self._config = new_cfg
            return HealthCheckConfig.from_dict(new_cfg.to_dict())

    def test_webhook(self, webhook_url: Optional[str] = None) -> Dict[str, Any]:
        cfg = self.get_config()
        url = (webhook_url if webhook_url is not None else cfg.discord_webhook_url).strip()
        if not url:
            raise ValueError('Informe uma URL de Discord Webhook para testar')
        if not is_valid_discord_webhook(url):
            raise ValueError('URL do Discord Webhook deve começar com https://discord.com/api/webhooks/')
        payload = {
            'username': 'Painel VSPhone · Healthcheck',
            'embeds': [
                {
                    'title': '✅ Teste de Webhook — Painel VSPhone',
                    'description': 'Conexão do Healthchecker diário com o Discord configurada com sucesso.',
                    'color': COLOR_INFO,
                    'timestamp': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
                    'footer': {'text': 'Painel VSPhone Healthchecker'},
                }
            ],
        }
        status = self._discord_fn(url, payload)
        return {'ok': True, 'http_status': status}

    def _set_progress(self, **kwargs: Any) -> None:
        with self._state_lock:
            self._progress.update(kwargs)

    def _check_one_account_internal(
        self,
        acc: Dict[str, Any],
        cfg: HealthCheckConfig,
    ) -> Dict[str, Any]:
        checked_at = _iso_brt(self._now())
        verdict = self._check_fn(
            acc,
            timeout=cfg.request_timeout_seconds,
            sleep_fn=self._sleep,
        )
        health_status = str(verdict.get('health_status') or 'erro')
        health_detail = str(verdict.get('health_detail') or '')
        is_perm = bool(verdict.get('is_permanent_ban'))
        meta = dict(verdict.get('meta') or {})
        uid = verdict.get('roblox_user_id')

        saved = self.store.record_health_result(
            int(acc['id']),
            health_status=health_status,
            health_detail=health_detail,
            health_meta=meta,
            roblox_user_id=uid,
            auto_move_banned=is_perm,
            checked_at=checked_at,
        )
        worsened = is_health_worsening(
            saved['previous_health_status'],
            health_status,
            saved['previous_health_meta'],
            meta,
        )
        persistent = (not worsened) and (health_status in PROBLEM_HEALTH_STATUSES)
        return {
            'account_id': int(acc['id']),
            'username': acc['username'],
            'previous_status': saved['previous_status'],
            'status': saved['account']['status'],
            'previous_health_status': saved['previous_health_status'],
            'health_status': health_status,
            'health_detail': health_detail,
            'health_checked_at': checked_at,
            'moved_to_banned': saved['moved_to_banned'],
            'worsened': worsened,
            'persistent_problem': persistent,
            'account': saved['account'],
        }

    def _dispatch_notifications(
        self,
        *,
        cfg: HealthCheckConfig,
        trigger: str,
        run_record: Dict[str, Any],
        worsened_items: List[Dict[str, Any]],
        persistent_problems: List[Dict[str, Any]],
        is_batch: bool,
    ) -> Dict[str, bool]:
        sent = {'discord_immediate': False, 'discord_summary': False, 'macos': False}
        if worsened_items:
            if cfg.macos_notifications:
                names = ', '.join(x['username'] for x in worsened_items[:3])
                extra = f' (+{len(worsened_items) - 3})' if len(worsened_items) > 3 else ''
                try:
                    self._macos_notify_fn(
                        'Painel VSPhone — Alerta de Saúde',
                        f'{len(worsened_items)} conta(s) com problema: {names}{extra}',
                    )
                    sent['macos'] = True
                except Exception as exc:
                    self._log(f'Falha na notificação macOS: {exc}')

            if cfg.discord_webhook_url:
                try:
                    payload = build_immediate_alert_payload(worsened_items, trigger=trigger)
                    self._discord_fn(cfg.discord_webhook_url, payload)
                    sent['discord_immediate'] = True
                except Exception as exc:
                    self._log(f'Falha ao enviar alerta imediato Discord: {exc}')

        if is_batch and cfg.discord_webhook_url and cfg.discord_notify_daily_summary:
            try:
                payload = build_daily_summary_payload(run_record, persistent_problems=persistent_problems)
                self._discord_fn(cfg.discord_webhook_url, payload)
                sent['discord_summary'] = True
            except Exception as exc:
                self._log(f'Falha ao enviar resumo diário Discord: {exc}')

        return sent

    def run_single(self, account_id: int) -> Dict[str, Any]:
        acc = self.store.get_account(int(account_id), include_secrets=True)
        if acc is None:
            raise KeyError(f'Conta id={account_id} não encontrada')
        cfg = self.get_config()
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError('Já existe uma verificação de saúde em andamento')
        started_at = _iso_brt(self._now())
        try:
            with self._state_lock:
                self._running = True
                self._last_error = ''
                self._progress = {
                    'trigger': 'manual_single',
                    'started_at': started_at,
                    'total': 1,
                    'completed': 0,
                    'current_username': acc['username'],
                }
            res = self._check_one_account_internal(acc, cfg)
            finished_at = _iso_brt(self._now())
            hs = res['health_status']
            run_rec = self.store.record_health_run(
                trigger='manual_single',
                started_at=started_at,
                finished_at=finished_at,
                total_checked=1,
                active_count=1 if hs == 'ativa' else 0,
                banned_count=1 if hs == 'banida' else 0,
                moderated_count=1 if hs == 'moderada' else 0,
                invalid_cookie_count=1 if hs == 'cookie_invalido' else 0,
                error_count=1 if hs == 'erro' else 0,
                auto_moved_banned=1 if res['moved_to_banned'] else 0,
                summary={'usernames': [acc['username']], 'worsened': [acc['username']] if res['worsened'] else []},
            )
            worsened = [res] if res['worsened'] else []
            notified = self._dispatch_notifications(
                cfg=cfg,
                trigger='manual_single',
                run_record=run_rec,
                worsened_items=worsened,
                persistent_problems=[],
                is_batch=False,
            )
            self._set_progress(completed=1, current_username='')
            return {'ok': True, 'result': res, 'run': run_rec, 'notified': notified}
        finally:
            with self._state_lock:
                self._running = False
            self._run_lock.release()

    def run_batch(
        self,
        *,
        trigger: str = 'manual_all',
        statuses: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        cfg = self.get_config()
        target_statuses = tuple(statuses) if statuses is not None else cfg.target_statuses
        if not self._run_lock.acquire(blocking=False):
            return {'ok': False, 'already_running': True, 'error': 'Já existe uma verificação de saúde em andamento'}

        started_at = _iso_brt(self._now())
        try:
            targets = self.store.list_accounts(statuses=target_statuses, include_secrets=True)
            total = len(targets)
            with self._state_lock:
                self._running = True
                self._last_error = ''
                self._progress = {
                    'trigger': trigger,
                    'started_at': started_at,
                    'total': total,
                    'completed': 0,
                    'current_username': '',
                }

            results: List[Dict[str, Any]] = []
            counts = {'ativa': 0, 'banida': 0, 'moderada': 0, 'cookie_invalido': 0, 'erro': 0}
            auto_moved = 0
            worsened_items: List[Dict[str, Any]] = []
            persistent_problems: List[Dict[str, Any]] = []

            for idx, acc in enumerate(targets):
                if self._stop_evt.is_set() and trigger in ('scheduled', 'catchup'):
                    break
                self._set_progress(completed=idx, current_username=acc['username'])
                try:
                    item = self._check_one_account_internal(acc, cfg)
                except Exception as exc:
                    self._log(f'Erro inesperado ao checar {acc["username"]}: {exc}')
                    item = {
                        'account_id': int(acc['id']),
                        'username': acc['username'],
                        'status': acc['status'],
                        'health_status': 'erro',
                        'health_detail': f'Erro interno: {exc}',
                        'moved_to_banned': False,
                        'worsened': False,
                        'persistent_problem': False,
                    }
                results.append(item)
                hs = item['health_status']
                counts[hs] = counts.get(hs, 0) + 1
                if item.get('moved_to_banned'):
                    auto_moved += 1
                if item.get('worsened'):
                    worsened_items.append(item)
                elif item.get('persistent_problem'):
                    persistent_problems.append(item)
                self._set_progress(completed=idx + 1)

                if idx + 1 < total and cfg.jitter_max_seconds > 0:
                    delay = self._rng(cfg.jitter_min_seconds, cfg.jitter_max_seconds)
                    if delay > 0:
                        if self._stop_evt.wait(delay) and trigger in ('scheduled', 'catchup'):
                            break

            finished_at = _iso_brt(self._now())
            run_rec = self.store.record_health_run(
                trigger=trigger,
                started_at=started_at,
                finished_at=finished_at,
                total_checked=len(results),
                active_count=counts['ativa'],
                banned_count=counts['banida'],
                moderated_count=counts['moderada'],
                invalid_cookie_count=counts['cookie_invalido'],
                error_count=counts['erro'],
                auto_moved_banned=auto_moved,
                summary={
                    'target_statuses': list(target_statuses),
                    'worsened': [x['username'] for x in worsened_items],
                    'persistent_problems': [x['username'] for x in persistent_problems],
                },
            )
            notified = self._dispatch_notifications(
                cfg=cfg,
                trigger=trigger,
                run_record=run_rec,
                worsened_items=worsened_items,
                persistent_problems=persistent_problems,
                is_batch=True,
            )
            self._log(
                f'Concluído ({trigger}): {len(results)} checada(s) -> '
                f'{counts["ativa"]} ativas, {counts["banida"]} banidas, '
                f'{counts["moderada"]} moderadas, {counts["cookie_invalido"]} cookie inválido, '
                f'{counts["erro"]} erros (movidas p/ banida: {auto_moved}).'
            )
            return {
                'ok': True,
                'run': run_rec,
                'results': results,
                'worsened': worsened_items,
                'persistent_problems': persistent_problems,
                'notified': notified,
            }
        except Exception as exc:
            with self._state_lock:
                self._last_error = str(exc)
            self._log(f'Falha na rotina {trigger}: {exc}')
            raise
        finally:
            with self._state_lock:
                self._running = False
                self._progress['current_username'] = ''
            self._run_lock.release()

    def trigger_batch_async(self, *, trigger: str = 'manual_all') -> Dict[str, Any]:
        with self._state_lock:
            if self._running:
                return {'ok': True, 'started': False, 'already_running': True, 'status': self.get_status()}
        t = threading.Thread(
            target=self.run_batch,
            kwargs={'trigger': trigger},
            name=f'vsphone-healthcheck-{trigger}',
            daemon=True,
        )
        t.start()
        return {'ok': True, 'started': True, 'already_running': False}

    def should_run_catchup(self, now: Optional[dt.datetime] = None) -> bool:
        cfg = self.get_config()
        if not cfg.enabled:
            return False
        eligible = self.store.list_accounts(statuses=cfg.target_statuses, include_secrets=False)
        if not eligible:
            return False
        last_run = self.store.get_last_health_run(triggers=BATCH_TRIGGERS)
        if last_run is None:
            return True
        last_dt = _parse_iso(str(last_run.get('finished_at') or ''))
        if last_dt is None:
            return True
        cur = (now or self._now()).astimezone(TZ)
        elapsed_hours = (cur - last_dt).total_seconds() / 3600.0
        return elapsed_hours >= cfg.catchup_hours

    def should_run_scheduled(self, now: Optional[dt.datetime] = None) -> bool:
        cfg = self.get_config()
        if not cfg.enabled:
            return False
        eligible = self.store.list_accounts(statuses=cfg.target_statuses, include_secrets=False)
        if not eligible:
            return False
        cur = (now or self._now()).astimezone(TZ)
        hour, minute = parse_schedule_time(cfg.schedule_time)
        today_target = cur.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if cur < today_target:
            return False
        last_run = self.store.get_last_health_run(triggers=BATCH_TRIGGERS)
        if last_run is None:
            return True
        last_dt = _parse_iso(str(last_run.get('finished_at') or ''))
        if last_dt is None:
            return True
        return last_dt.date() < cur.date()

    def start(self) -> None:
        if self._sched_thread is not None and self._sched_thread.is_alive():
            return
        self._stop_evt.clear()
        self._sched_thread = threading.Thread(
            target=self._scheduler_loop,
            name='vsphone-healthcheck-scheduler',
            daemon=True,
        )
        self._sched_thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._sched_thread is not None:
            self._sched_thread.join(timeout=2.0)

    def _scheduler_loop(self) -> None:
        if self.startup_delay_seconds > 0:
            if self._stop_evt.wait(self.startup_delay_seconds):
                return
        try:
            if self.should_run_catchup():
                self._log('Última verificação de saúde ausente ou com mais de 24h; iniciando catch-up automático...')
                self.run_batch(trigger='catchup')
        except Exception as exc:
            self._log(f'Aviso no catch-up de saúde: {exc}')

        while not self._stop_evt.is_set():
            try:
                if self.should_run_scheduled():
                    self._log('Horário diário atingido; iniciando verificação programada...')
                    self.run_batch(trigger='scheduled')
            except Exception as exc:
                self._log(f'Aviso no scheduler de saúde: {exc}')
            self._stop_evt.wait(self.poll_interval_seconds)

    def get_status(self) -> Dict[str, Any]:
        cfg = self.get_config()
        eligible = self.store.list_accounts(statuses=cfg.target_statuses, include_secrets=False)
        alerts = [
            a for a in self.store.list_accounts(health_filter='alerts', include_secrets=False)
            if a.get('status') != 'vendida'
        ]
        last_batch = self.store.get_last_health_run(triggers=BATCH_TRIGGERS)
        recent_runs = self.store.list_health_runs(limit=15)
        with self._state_lock:
            running = self._running
            progress = dict(self._progress)
            last_error = self._last_error
        return {
            'running': running,
            'progress': progress,
            'last_error': last_error,
            'config': cfg.to_dict(),
            'eligible_count': len(eligible),
            'alert_count': len(alerts),
            'alerts_preview': [
                {
                    'id': a['id'],
                    'username': a['username'],
                    'status': a['status'],
                    'health_status': a['health_status'],
                    'health_detail': a['health_detail'],
                    'health_checked_at': a['health_checked_at'],
                }
                for a in alerts[:20]
            ],
            'last_batch_run': last_batch,
            'recent_runs': recent_runs,
            'next_run_at': compute_next_scheduled_run(cfg, now=self._now(), last_batch_run=last_batch),
            'launchd_installed': LAUNCHD_PLIST_PATH.is_file(),
        }


def build_launchd_plist(
    cfg: HealthCheckConfig,
    *,
    repo_root: Path = REPO_ROOT,
    python_executable: str = sys.executable,
    db_path: Path = DEFAULT_DB_PATH,
    config_path: Path = DEFAULT_CONFIG_PATH,
    log_path: Path = DEFAULT_LAUNCHD_LOG_PATH,
) -> Dict[str, Any]:
    hour, minute = parse_schedule_time(cfg.schedule_time)
    return {
        'Label': LAUNCHD_LABEL,
        'ProgramArguments': [
            str(python_executable),
            '-m',
            'panel.healthcheck',
            '--run-once',
            '--db',
            str(db_path),
            '--config',
            str(config_path),
        ],
        'WorkingDirectory': str(repo_root),
        'StartCalendarInterval': {'Hour': hour, 'Minute': minute},
        'StandardOutPath': str(log_path),
        'StandardErrorPath': str(log_path),
        'RunAtLoad': False,
    }


def install_launchd_agent(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    db_path: Path = DEFAULT_DB_PATH,
    plist_path: Path = LAUNCHD_PLIST_PATH,
) -> Path:
    if sys.platform != 'darwin':
        raise RuntimeError('launchd só é suportado no macOS')
    cfg = load_config(config_path)
    plist_obj = build_launchd_plist(cfg, db_path=db_path, config_path=config_path)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    with plist_path.open('wb') as fh:
        plistlib.dump(plist_obj, fh)
    uid = os.getuid()
    subprocess.run(['/bin/launchctl', 'bootout', f'gui/{uid}', str(plist_path)], capture_output=True, timeout=10)
    res = subprocess.run(['/bin/launchctl', 'bootstrap', f'gui/{uid}', str(plist_path)], capture_output=True, text=True, timeout=10)
    if res.returncode != 0:
        # Fallback para macOS mais antigo
        res2 = subprocess.run(['/bin/launchctl', 'load', '-w', str(plist_path)], capture_output=True, text=True, timeout=10)
        if res2.returncode != 0:
            raise RuntimeError(f'Falha ao registrar no launchctl: {res.stderr.strip() or res2.stderr.strip()}')
    return plist_path


def uninstall_launchd_agent(*, plist_path: Path = LAUNCHD_PLIST_PATH) -> bool:
    if sys.platform == 'darwin' and plist_path.exists():
        uid = os.getuid()
        subprocess.run(['/bin/launchctl', 'bootout', f'gui/{uid}', str(plist_path)], capture_output=True, timeout=10)
        subprocess.run(['/bin/launchctl', 'unload', '-w', str(plist_path)], capture_output=True, timeout=10)
    if plist_path.exists():
        plist_path.unlink()
        return True
    return False


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Healthchecker diário de contas Roblox do Painel VSPhone')
    p.add_argument('--db', default=str(DEFAULT_DB_PATH), help='Caminho do accounts.sqlite3')
    p.add_argument('--config', default=str(DEFAULT_CONFIG_PATH), help='Caminho do healthcheck_config.json')
    p.add_argument('--run-once', action='store_true', help='Executa agora a checagem das contas em pronta/anunciada')
    p.add_argument('--account', default='', help='Checa uma conta específica pelo username')
    p.add_argument('--status', action='store_true', help='Exibe configuração, último run e status do launchd')
    p.add_argument('--install-launchd', action='store_true', help='Instala agente diário no launchd do macOS')
    p.add_argument('--uninstall-launchd', action='store_true', help='Remove agente diário do launchd do macOS')
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    db_path = Path(args.db)
    cfg_path = Path(args.config)

    if args.install_launchd:
        p = install_launchd_agent(config_path=cfg_path, db_path=db_path)
        cfg = load_config(cfg_path)
        print(f'[healthcheck] Agente launchd instalado em {p} (horário diário {cfg.schedule_time} BRT).')
        return 0

    if args.uninstall_launchd:
        removed = uninstall_launchd_agent()
        print('[healthcheck] Agente launchd removido.' if removed else '[healthcheck] Nenhum agente launchd instalado.')
        return 0

    store = AccountStore(db_path)
    mgr = HealthCheckManager(store, config_path=cfg_path)

    if args.account:
        acc = store.get_by_username(args.account, include_secrets=False)
        if acc is None:
            print(f'[healthcheck] Conta "{args.account}" não encontrada em {db_path}.', file=sys.stderr)
            return 1
        out = mgr.run_single(int(acc['id']))
        r = out['result']
        print(f"{r['username']}: {r['health_status']} (status={r['status']}) — {r['health_detail']}")
        return 0

    if args.run_once:
        out = mgr.run_batch(trigger='cli')
        run = out.get('run') or {}
        print(
            f"[healthcheck] Concluído: {run.get('total_checked', 0)} checadas | "
            f"ativas={run.get('active_count', 0)} banidas={run.get('banned_count', 0)} "
            f"moderadas={run.get('moderated_count', 0)} cookie_invalido={run.get('invalid_cookie_count', 0)} "
            f"erros={run.get('error_count', 0)}"
        )
        return 0

    status = mgr.get_status()
    safe_status = dict(status)
    safe_cfg = dict(safe_status.get('config') or {})
    if safe_cfg.get('discord_webhook_url'):
        safe_cfg['discord_webhook_url'] = '***configurado***'
    safe_status['config'] = safe_cfg
    print(json.dumps(safe_status, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

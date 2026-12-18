#!/usr/bin/env python3
"""Watchdog local para VSPhone rodando diretamente no Termux (1 conta por VM).

Monitora a instância do Roblox/Arceus X no VSPhone:
- Lê telemetria real gravada por `watchdog_telemetry.lua` (Level, Exp, Beli, Fragments,
  Stats, Leaderstats, Tools/Mastery, Inventory, Kaitun mission/engine, GuiService errors).
- Protege contra falsos restarts durante teleporte de Sea, server hops, quests sem XP,
  escritas parciais de JSON e logs antigos de sessões anteriores (incluindo USAP pre-fork).
- Sincroniza telemetria em tempo real com o painel no Mac (porta 8787 via Tailscale)
  e envia alertas de farm/status para o Discord Webhook.
- Quando detecta desafio de verificação nos logs do Roblox, solicita o handoff automático
  ao servidor do Mac (para conclusão na tela do Mac) e reabre o Blox Fruits na VM após a entrada.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time
import traceback
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.error
import urllib.request

import android_local
import discord_webhook
import login_cookie
import panel_sync

ROOT = Path(__file__).resolve().parent

ACTION_NONE = 'none'
ACTION_RESTART_ANDROID = 'restart_android'
ACTION_LOCAL_CHALLENGE = 'local_challenge'
ACTION_AUTO_ROTATE = 'auto_rotate'

_NON_XP_QUEST_KEYWORDS = (
    'soul guitar',
    'full moon',
    'mirage',
    'pull lever',
    'trial',
    'race v4',
    'cursed dual katana',
    'cdk',
    'tushita',
    'yama',
    'rip indra',
    'dough king',
    'leviathan',
    'prehistoric',
    'draco',
    'puzzle',
    'torch',
    'shrine',
    'kitsune island',
    'sanguine',
    'shark anchor',
    'terror shark',
    'sea event',
    'dark fragment',
    'waiting',
)

_INV_BUCKETS = ('fruits', 'swords', 'guns', 'wear', 'materials', 'other')
_INV_LABELS = {
    'fruits': 'Fruit',
    'swords': 'Sword',
    'guns': 'Gun',
    'wear': 'Wear',
    'materials': 'Material',
    'other': 'Item',
}


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec='seconds')


def _finite_number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _fmt_num(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f'{val:.2f}'


def log_event(log_path: Optional[Path], event: str, **fields: Any) -> None:
    if log_path is None:
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    record = {'at': _now_iso(), 'event': event, **fields}
    with open(log_path, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(record, ensure_ascii=False, default=str) + '\n')


def _write_json_atomic(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')
    os.replace(tmp, path)


_RE_MISMATCH_ACTUAL = re.compile(r'Cookie pertence a\s+"([^"]+)"', re.I)


def _cookie_fingerprint(cookie: Optional[str]) -> str:
    clean = (cookie or '').strip()
    if not clean:
        return ''
    return hashlib.sha256(clean.encode('utf-8', errors='replace')).hexdigest()


def _verify_local_cookie_status(cookie: Optional[str], *, timeout: float = 8.0) -> Tuple[str, str]:
    """Valida localmente `.ROBLOSECURITY` contra users.roblox.com.

    Retorna `(status, detail)` onde `status` ∈ `{'missing', 'valid', 'invalid', 'moderated', 'unknown'}`.
    """
    clean = (cookie or '').strip()
    if not clean:
        return 'missing', 'Cookie .ROBLOSECURITY ausente no WebView (conta deslogada)'
    req = urllib.request.Request(
        'https://users.roblox.com/v1/users/authenticated',
        headers={
            'Cookie': f'.ROBLOSECURITY={clean}',
            'Accept': 'application/json',
            'User-Agent': 'Mozilla/5.0',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode('utf-8', errors='replace'))
        name = str(body.get('name') or '').strip() if isinstance(body, dict) else ''
        return ('valid', name) if name else ('unknown', 'Resposta inesperada da API Roblox')
    except urllib.error.HTTPError as err:
        raw = ''
        try:
            raw = err.read().decode('utf-8', errors='replace')
        except Exception:
            raw = ''
        low = raw.lower()
        if err.code == 403 and 'moderated' in low:
            return 'moderated', 'Conta moderada/bloqueada na Roblox (HTTP 403)'
        if err.code in (401, 403):
            detail = ''
            try:
                parsed = json.loads(raw)
                errs = parsed.get('errors') if isinstance(parsed, dict) else None
                if isinstance(errs, list) and errs and isinstance(errs[0], dict):
                    code = errs[0].get('code')
                    msg = str(errs[0].get('message') or '').strip()
                    if code is not None or msg:
                        detail = f' (code={code}: {msg})' if code is not None else f' ({msg})'
            except Exception:
                detail = ''
            return 'invalid', f'Cookie .ROBLOSECURITY inválido ou expirado (HTTP {err.code}{detail})'
        return 'unknown', f'HTTP {err.code}'
    except Exception as err:
        return 'unknown', str(err)


def _classify_mac_auth_failure(error_code: str, error_msg: str) -> Optional[str]:
    code = (error_code or '').strip().lower()
    msg = (error_msg or '').strip().lower()
    if code in ('cookie_invalid_or_expired', 'account_moderated_or_locked', 'cookie_username_mismatch'):
        return code
    if 'account_moderated_or_locked' in msg or 'bloqueada/moderada' in msg or 'accountlock' in msg:
        return 'account_moderated_or_locked'
    if 'cookie_invalid_or_expired' in msg or 'cookie inválido' in msg or 'cookie invalido' in msg:
        return 'cookie_invalid_or_expired'
    if 'cookie pertence a "' in msg and 'mas a conta espera' in msg:
        return 'cookie_username_mismatch'
    return None


def _extract_mismatch_actual_username(error_msg: str) -> Optional[str]:
    m = _RE_MISMATCH_ACTUAL.search(error_msg or '')
    return m.group(1).strip() if m and m.group(1).strip() else None


@dataclass(frozen=True)
class ChallengeConfig:
    enabled: bool = True
    use_mac: bool = True
    mac_url: str = ''
    mac_timeout_seconds: float = 360.0
    mac_poll_interval_seconds: float = 2.0

    @classmethod
    def from_config(cls, raw: Dict[str, Any]) -> 'ChallengeConfig':
        value = raw.get('challenge', {})
        if not isinstance(value, dict):
            raise ValueError('challenge deve ser um objeto JSON')
        fields = set(cls.__dataclass_fields__)
        filtered = {k: v for k, v in value.items() if k in fields}
        return cls(**filtered)


@dataclass(frozen=True)
class WatchdogConfig:
    poll_interval_seconds: float = 10.0
    stall_timeout_seconds: float = 360.0
    boot_grace_seconds: float = 360.0
    join_grace_seconds: float = 120.0
    disconnect_grace_seconds: float = 45.0
    heartbeat_stale_seconds: float = 180.0
    challenge_confirm_seconds: float = 6.0
    challenge_cooldown_seconds: float = 60.0
    restart_cooldown_seconds: float = 45.0
    trim_interval_seconds: float = 180.0
    sequential_launch: bool = True
    autoexec_dir: str = android_local.DEFAULT_AUTOEXEC_DIR
    workspace_dir: str = android_local.DEFAULT_WORKSPACE_DIR

    @classmethod
    def from_config(cls, raw: Dict[str, Any]) -> 'WatchdogConfig':
        value = raw.get('watchdog', {})
        if not isinstance(value, dict):
            raise ValueError('watchdog deve ser um objeto JSON')
        fields = set(cls.__dataclass_fields__)
        filtered = {k: v for k, v in value.items() if k in fields}
        return cls(**filtered)


@dataclass(frozen=True)
class AutoRotateConfig:
    enabled: bool = True
    target_level: int = 2800
    require_godhuman: bool = True
    auto_pull_next: bool = True
    stock_poll_interval_seconds: float = 30.0
    explicit_local_override: bool = False

    @classmethod
    def from_config(cls, raw: Dict[str, Any]) -> 'AutoRotateConfig':
        value = raw.get('auto_rotate')
        if value is None:
            return cls(explicit_local_override=False)
        if not isinstance(value, dict):
            raise ValueError('auto_rotate deve ser um objeto JSON')
        raw_lvl = _finite_number(value.get('target_level'))
        target_level = max(1, min(10000, int(round(raw_lvl)))) if raw_lvl is not None else 2800
        raw_poll = _finite_number(value.get('stock_poll_interval_seconds'))
        stock_poll = max(5.0, float(raw_poll)) if raw_poll is not None else 30.0
        return cls(
            enabled=bool(value.get('enabled', True)),
            target_level=target_level,
            require_godhuman=bool(value.get('require_godhuman', True)),
            auto_pull_next=bool(value.get('auto_pull_next', True)),
            stock_poll_interval_seconds=stock_poll,
            explicit_local_override=('enabled' in value),
        )


_RACE_STAGE_RANK = {'V1': 1, 'V2': 2, 'V3': 3, 'V4': 4}


def _normalize_race_stage(raw_stage: Any) -> str:
    if raw_stage is None or isinstance(raw_stage, bool):
        return ''
    if isinstance(raw_stage, (int, float)):
        n = int(round(float(raw_stage)))
        return f'V{n}' if 1 <= n <= 4 else ''
    s = str(raw_stage).strip().upper()
    if s in _RACE_STAGE_RANK:
        return s
    for tag in ('V4', 'V3', 'V2', 'V1'):
        if tag in s:
            return tag
    return ''


@dataclass(frozen=True)
class ProgressSnapshot:
    ts: int
    username: str
    place_id: str
    job_id: str
    level: Optional[float]
    exp: Optional[float]
    beli: Optional[float]
    fragments: Optional[float]
    devil_fruit: str
    race: str
    data_numeric: Dict[str, float]
    stats_numeric: Dict[str, float]
    leaderstats_numeric: Dict[str, float]
    tools: Dict[str, Dict[str, float]]
    inventory: Dict[str, Dict[str, Dict[str, float]]]
    inventory_ok: bool
    inventory_count: int
    error_message: Optional[str] = None
    team: str = ''
    kaitun_mission: str = ''
    kaitun_engine: str = ''
    uptime_sec: Optional[float] = None
    inventory_source: str = ''
    recent_notifications: Tuple[Tuple[int, str], ...] = ()
    user_id: Optional[int] = None
    tool_tooltips: Dict[str, str] = field(default_factory=dict)
    race_stage: str = ''
    race_evolved: Optional[bool] = None

    def summary_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            'ts': self.ts,
            'username': self.username,
            'team': self.team,
            'place_id': self.place_id,
            'job_id': self.job_id,
            'level': self.level,
            'exp': self.exp,
            'beli': self.beli,
            'fragments': self.fragments,
            'devil_fruit': self.devil_fruit,
            'race': self.race,
            'tools_count': len(self.tools),
            'uptime_sec': self.uptime_sec,
        }
        if self.race_stage:
            out['race_stage'] = self.race_stage
        if self.kaitun_mission:
            out['kaitun_mission'] = self.kaitun_mission
        if self.kaitun_engine:
            out['kaitun_engine'] = self.kaitun_engine
        return out


def is_non_xp_quest(snap: Optional[ProgressSnapshot]) -> bool:
    if snap is None:
        return False
    eng = (snap.kaitun_engine or '').strip().lower()
    if eng == 'itemcontroller':
        return True
    mission = (snap.kaitun_mission or '').strip().lower()
    combined = f'{mission} {eng}'.strip()
    if not combined:
        return False
    return any(kw in combined for kw in _NON_XP_QUEST_KEYWORDS)


def snapshot_has_godhuman(snap: Optional[ProgressSnapshot]) -> bool:
    if snap is None:
        return False
    tools = snap.tools or {}
    for tname in tools.keys():
        if str(tname or '').strip().lower() in ('godhuman', 'ghm'):
            return True
    style_name, _mast, styles_map = panel_sync.extract_fighting_style(tools, snap.tool_tooltips)
    if str(style_name or '').strip().lower() in ('godhuman', 'ghm'):
        return True
    for sname in (styles_map or {}).keys():
        if str(sname or '').strip().lower() in ('godhuman', 'ghm'):
            return True
    return False


def is_snapshot_farm_complete(
    snap: Optional[ProgressSnapshot],
    *,
    target_level: int = 2800,
    require_godhuman: bool = True,
    seen_godhuman_same_user: bool = False,
) -> bool:
    if snap is None or snap.level is None:
        return False
    if int(round(snap.level)) < int(target_level):
        return False
    if require_godhuman and not (snapshot_has_godhuman(snap) or seen_godhuman_same_user):
        return False
    return True


def extract_progress_snapshot(
    raw: Any,
    *,
    expected_username: Optional[str] = None,
) -> Optional[ProgressSnapshot]:
    """Extrai ProgressSnapshot a partir do JSON real gravado por `watchdog_telemetry.lua`."""
    if isinstance(raw, android_local.AndroidProbeResult):
        raw = raw.telemetry
    if not isinstance(raw, dict):
        return None

    username = str(raw.get('username') or '').strip()
    if not username:
        return None
    if expected_username and username.lower() != expected_username.strip().lower():
        return None

    ts_num = _finite_number(raw.get('ts'))
    if ts_num is None:
        ts_num = _finite_number(raw.get('updated_at'))
    ts = int(ts_num) if ts_num is not None and ts_num >= 0 else 0

    data_raw = raw.get('data') if isinstance(raw.get('data'), dict) else {}
    data_numeric: Dict[str, float] = {}
    for k, v in data_raw.items():
        num = _finite_number(v)
        if num is not None:
            data_numeric[str(k)] = num

    # Fallback para formato plano caso algum script antigo grave chaves no topo
    for flat_k, norm_k in (('level', 'Level'), ('exp', 'Exp'), ('beli', 'Beli'), ('fragments', 'Fragments')):
        if norm_k not in data_numeric:
            num = _finite_number(raw.get(flat_k))
            if num is not None:
                data_numeric[norm_k] = num

    stats_raw = raw.get('stats') if isinstance(raw.get('stats'), dict) else {}
    stats_numeric: Dict[str, float] = {}
    for sk, sv in stats_raw.items():
        num = _finite_number(sv)
        if num is not None:
            stats_numeric[str(sk)] = num
        elif isinstance(sv, dict):
            for sub_k, sub_v in sv.items():
                sub_num = _finite_number(sub_v)
                if sub_num is not None:
                    stats_numeric[f'{sk}.{sub_k}'] = sub_num

    ls_raw = raw.get('leaderstats') if isinstance(raw.get('leaderstats'), dict) else {}
    leaderstats_numeric: Dict[str, float] = {}
    for k, v in ls_raw.items():
        num = _finite_number(v)
        if num is not None:
            leaderstats_numeric[str(k)] = num

    tools_raw = raw.get('tools') if isinstance(raw.get('tools'), dict) else {}
    tools: Dict[str, Dict[str, float]] = {}
    tool_tooltips: Dict[str, str] = {}
    for tname, tinfo in tools_raw.items():
        vals: Dict[str, float] = {}
        if isinstance(tinfo, dict):
            tip = tinfo.get('tooltip')
            if isinstance(tip, str) and tip.strip():
                tool_tooltips[str(tname)] = tip.strip()
            raw_vals = tinfo.get('values') if isinstance(tinfo.get('values'), dict) else tinfo
            for vk, vv in raw_vals.items():
                num = _finite_number(vv)
                if num is not None:
                    vals[str(vk)] = num
        tools[str(tname)] = vals

    inv_raw = raw.get('inventory') if isinstance(raw.get('inventory'), dict) else {}
    inventory: Dict[str, Dict[str, Dict[str, float]]] = {}
    total_inv = 0
    for bucket in _INV_BUCKETS:
        b_raw = inv_raw.get(bucket) if isinstance(inv_raw.get(bucket), dict) else {}
        b_clean: Dict[str, Dict[str, float]] = {}
        for iname, iinfo in b_raw.items():
            if not isinstance(iinfo, dict):
                continue
            raw_type = str(iinfo.get('type') or '')
            if discord_webhook.is_wardrobe_or_cosmetic(str(iname), bucket=bucket, category=raw_type):
                continue
            metrics: Dict[str, float] = {}
            for mk in ('count', 'mastery', 'value', 'rarity'):
                mval = _finite_number(iinfo.get(mk))
                if mval is not None:
                    metrics[mk] = mval
            if 'count' not in metrics:
                metrics['count'] = 1.0
            b_clean[str(iname)] = metrics
            total_inv += 1
        inventory[bucket] = b_clean

    err_msg = raw.get('error_message')
    clean_err = err_msg.strip() if isinstance(err_msg, str) and err_msg.strip() else None
    up_num = _finite_number(raw.get('uptime'))
    if up_num is None:
        up_num = _finite_number(raw.get('uptime_sec'))

    notifs_clean: List[Tuple[int, str]] = []
    raw_notifs = raw.get('recent_notifications')
    if isinstance(raw_notifs, list):
        for item in raw_notifs[-20:]:
            if isinstance(item, dict):
                txt = str(item.get('text') or '').strip()
                nts = _finite_number(item.get('ts'))
                if txt:
                    notifs_clean.append((int(nts) if nts is not None else 0, txt[:180]))
            elif isinstance(item, str) and item.strip():
                notifs_clean.append((0, item.strip()[:180]))

    uid_num = _finite_number(raw.get('user_id'))
    user_id = int(uid_num) if uid_num is not None and uid_num > 0 else None
    race_stage = _normalize_race_stage(
        raw.get('race_stage') or data_raw.get('RaceStage') or data_raw.get('RaceVersion')
    )
    raw_race_evolved = raw.get('race_evolved')
    race_evolved = raw_race_evolved if isinstance(raw_race_evolved, bool) else None

    return ProgressSnapshot(
        ts=ts,
        username=username,
        place_id=str(raw.get('place_id') or ''),
        job_id=str(raw.get('job_id') or ''),
        level=data_numeric.get('Level'),
        exp=data_numeric.get('Exp'),
        beli=data_numeric.get('Beli'),
        fragments=data_numeric.get('Fragments'),
        devil_fruit=str(data_raw.get('DevilFruit') or '').strip(),
        race=str(data_raw.get('Race') or '').strip(),
        data_numeric=data_numeric,
        stats_numeric=stats_numeric,
        leaderstats_numeric=leaderstats_numeric,
        tools=tools,
        inventory=inventory,
        inventory_ok=bool(raw.get('inventory_ok')),
        inventory_count=total_inv,
        error_message=clean_err,
        team=str(raw.get('team') or '').strip(),
        kaitun_mission=str(raw.get('kaitun_mission') or '').strip()[:140],
        kaitun_engine=str(raw.get('kaitun_engine') or '').strip()[:64],
        uptime_sec=up_num,
        inventory_source=str(raw.get('inventory_source') or '').strip(),
        recent_notifications=tuple(notifs_clean),
        user_id=user_id,
        tool_tooltips=tool_tooltips,
        race_stage=race_stage,
        race_evolved=race_evolved,
    )


def diff_progress(
    prev: ProgressSnapshot,
    curr: ProgressSnapshot,
    *,
    seen_tools: Optional[set] = None,
) -> List[str]:
    deltas: List[str] = []

    core_keys = (
        ('Level', prev.level, curr.level),
        ('Exp', prev.exp, curr.exp),
        ('Beli', prev.beli, curr.beli),
        ('Fragments', prev.fragments, curr.fragments),
    )
    for label, old_v, new_v in core_keys:
        if old_v is not None and new_v is not None and new_v > old_v:
            diff = new_v - old_v
            if label == 'Level':
                deltas.append(f'Level +{_fmt_num(diff)} ({_fmt_num(old_v)}->{_fmt_num(new_v)})')
            else:
                deltas.append(f'{label} +{_fmt_num(diff)}')

    core_names = {'Level', 'Exp', 'Beli', 'Fragments'}
    for k, new_v in sorted(curr.data_numeric.items()):
        if k in core_names:
            continue
        old_v = prev.data_numeric.get(k)
        if old_v is not None and new_v > old_v:
            deltas.append(f'Data.{k} +{_fmt_num(new_v - old_v)}')

    if prev.devil_fruit and curr.devil_fruit and curr.devil_fruit != prev.devil_fruit:
        deltas.append(f'DevilFruit {prev.devil_fruit}->{curr.devil_fruit}')
    elif not prev.devil_fruit and curr.devil_fruit:
        deltas.append(f'DevilFruit +{curr.devil_fruit}')

    if prev.race and curr.race and curr.race != prev.race:
        deltas.append(f'Race {prev.race}->{curr.race}')

    for k, new_v in sorted(curr.stats_numeric.items()):
        old_v = prev.stats_numeric.get(k)
        if old_v is not None and new_v > old_v:
            deltas.append(f'Stat.{k} +{_fmt_num(new_v - old_v)}')

    for k, new_v in sorted(curr.leaderstats_numeric.items()):
        old_v = prev.leaderstats_numeric.get(k)
        # No Blox Fruits, `Bounty/Honor` lê 0 logo após boot/hop antes de replicar o time;
        # ignorar hidratação 0 -> N evita falso progresso que zera `idle` e mascara stall em HopWhenIdle.
        if old_v is not None and old_v > 0 and new_v > old_v:
            deltas.append(f'{k} +{_fmt_num(new_v - old_v)}')

    known_tools = seen_tools if seen_tools is not None else set(prev.tools.keys())
    for tname, curr_vals in sorted(curr.tools.items()):
        if tname not in known_tools:
            if known_tools:
                deltas.append(f'Tool +{tname}')
            continue
        prev_vals = prev.tools.get(tname) or {}
        for vk, new_v in sorted(curr_vals.items()):
            old_v = prev_vals.get(vk)
            if old_v is not None and new_v > old_v:
                deltas.append(f'Tool:{tname}.{vk} +{_fmt_num(new_v - old_v)}')

    if prev.inventory_ok and curr.inventory_ok:
        for bucket in _INV_BUCKETS:
            label = _INV_LABELS[bucket]
            prev_items = prev.inventory.get(bucket, {})
            curr_items = curr.inventory.get(bucket, {})
            if panel_sync._is_polluted_gc_fruits(curr.inventory_source, bucket, curr_items):
                continue
            for iname, cmetrics in sorted(curr_items.items()):
                if iname not in prev_items:
                    cnt = cmetrics.get('count', 1.0)
                    deltas.append(f'{label} +{iname}' + (f' x{_fmt_num(cnt)}' if cnt > 1 else ''))
                    continue
                pmetrics = prev_items[iname]
                old_cnt = pmetrics.get('count', 0.0)
                new_cnt = cmetrics.get('count', 0.0)
                if new_cnt > old_cnt:
                    deltas.append(f'{label}:{iname} +{_fmt_num(new_cnt - old_cnt)}')
                old_m = pmetrics.get('mastery')
                new_m = cmetrics.get('mastery')
                if old_m is not None and new_m is not None and new_m > old_m:
                    deltas.append(
                        f'{label}:{iname} Mastery +{_fmt_num(new_m - old_m)} ({_fmt_num(old_m)}->{_fmt_num(new_m)})'
                    )

    if (
        prev.kaitun_mission
        and curr.kaitun_mission
        and curr.kaitun_mission != prev.kaitun_mission
        and is_non_xp_quest(curr)
    ):
        deltas.append(f'Quest {curr.kaitun_mission}')

    return deltas


def _advance_snapshot(prev: ProgressSnapshot, curr: ProgressSnapshot) -> ProgressSnapshot:
    merged_tools = dict(prev.tools)
    for tname, tvals in curr.tools.items():
        merged_tools[tname] = dict(tvals)
    inv_ok = curr.inventory_ok or prev.inventory_ok
    prev_inv = prev.inventory
    if prev.inventory_ok and panel_sync._is_polluted_gc_fruits(
        prev.inventory_source, 'fruits', prev_inv.get('fruits') or {}
    ):
        prev_inv = {b: ({} if b == 'fruits' else dict(prev_inv.get(b) or {})) for b in _INV_BUCKETS}
    curr_inv = curr.inventory
    if curr.inventory_ok and panel_sync._is_polluted_gc_fruits(
        curr.inventory_source, 'fruits', curr_inv.get('fruits') or {}
    ):
        curr_inv = {b: ({} if b == 'fruits' else dict(curr_inv.get(b) or {})) for b in _INV_BUCKETS}

    # commf_getInventory é autoritativo; gc_cache faz merge para resistir a oscilações parciais
    if curr.inventory_ok and curr.inventory_source == 'commf_getInventory':
        inv = {b: {k: dict(v) for k, v in (curr_inv.get(b) or {}).items()} for b in _INV_BUCKETS}
        inv_cnt = sum(len(v) for v in inv.values())
    elif curr.inventory_ok and prev.inventory_ok:
        inv: Dict[str, Dict[str, Dict[str, float]]] = {}
        inv_cnt = 0
        for bucket in _INV_BUCKETS:
            if bucket == 'fruits' and curr.inventory_source == 'commf_getInventoryFruits':
                merged_b = {k: dict(v) for k, v in (curr_inv.get(bucket) or {}).items()}
            else:
                merged_b = {k: dict(v) for k, v in prev_inv.get(bucket, {}).items()}
                for iname, cmetrics in curr_inv.get(bucket, {}).items():
                    if iname in merged_b:
                        merged_m = dict(merged_b[iname])
                        merged_m.update(cmetrics)
                        merged_m['count'] = max(merged_b[iname].get('count', 0.0), cmetrics.get('count', 0.0))
                        merged_b[iname] = merged_m
                    else:
                        merged_b[iname] = dict(cmetrics)
            inv[bucket] = merged_b
            inv_cnt += len(merged_b)
    elif curr.inventory_ok:
        inv = curr_inv
        inv_cnt = sum(len(v) for v in inv.values())
    else:
        inv = prev_inv
        inv_cnt = sum(len(v) for v in inv.values())
    merged_leaderstats = dict(prev.leaderstats_numeric)
    for k, v in curr.leaderstats_numeric.items():
        if v > 0 or k not in merged_leaderstats:
            merged_leaderstats[k] = v
    merged_tooltips = dict(prev.tool_tooltips)
    merged_tooltips.update(curr.tool_tooltips)
    final_race = curr.race or prev.race
    same_race = (not curr.race) or (not prev.race) or (curr.race.strip().lower() == prev.race.strip().lower())
    if same_race:
        if _RACE_STAGE_RANK.get(curr.race_stage, 0) >= _RACE_STAGE_RANK.get(prev.race_stage, 0):
            final_race_stage = curr.race_stage or prev.race_stage
        else:
            final_race_stage = prev.race_stage
        final_race_evolved = curr.race_evolved if curr.race_evolved is not None else prev.race_evolved
    else:
        final_race_stage = curr.race_stage
        final_race_evolved = curr.race_evolved

    return ProgressSnapshot(
        ts=curr.ts,
        username=curr.username,
        place_id=curr.place_id,
        job_id=curr.job_id,
        level=curr.level if curr.level is not None else prev.level,
        exp=curr.exp if curr.exp is not None else prev.exp,
        beli=curr.beli if curr.beli is not None else prev.beli,
        fragments=curr.fragments if curr.fragments is not None else prev.fragments,
        devil_fruit=curr.devil_fruit or prev.devil_fruit,
        race=final_race,
        data_numeric=curr.data_numeric if curr.data_numeric else prev.data_numeric,
        stats_numeric=curr.stats_numeric if curr.stats_numeric else prev.stats_numeric,
        leaderstats_numeric=merged_leaderstats,
        tools=merged_tools,
        inventory=inv,
        inventory_ok=inv_ok,
        inventory_count=inv_cnt,
        error_message=curr.error_message,
        team=curr.team or prev.team,
        kaitun_mission=curr.kaitun_mission or prev.kaitun_mission,
        kaitun_engine=curr.kaitun_engine or prev.kaitun_engine,
        uptime_sec=curr.uptime_sec if curr.uptime_sec is not None else prev.uptime_sec,
        inventory_source=curr.inventory_source or prev.inventory_source,
        recent_notifications=curr.recent_notifications if curr.recent_notifications else prev.recent_notifications,
        user_id=curr.user_id if curr.user_id is not None else prev.user_id,
        tool_tooltips=merged_tooltips,
        race_stage=final_race_stage,
        race_evolved=final_race_evolved,
    )


@dataclass(frozen=True)
class EvaluationDecision:
    action: str
    state: str
    reason: str
    progress_delta: Optional[str] = None
    deltas: Tuple[str, ...] = field(default_factory=tuple)
    idle_seconds: float = 0.0
    snapshot: Optional[ProgressSnapshot] = None


class AccountWatcher:
    def __init__(
        self,
        alias: str,
        cfg: WatchdogConfig,
        *,
        challenge_enabled: bool = True,
        account_cfg: Optional[Dict[str, Any]] = None,
        now: float = 0.0,
    ):
        self.alias = alias
        self.cfg = cfg
        self.challenge_enabled = challenge_enabled
        self.account_cfg = account_cfg or {}

        self.process_pid: Optional[int] = None
        self.pid_change_device_epoch: Optional[int] = None
        self.session_started_mono: float = now
        self.last_action_device_epoch: Optional[int] = None
        self.last_action_log_cutoff: Optional[float] = None
        self.last_restart_mono: float = -1e9
        self.last_challenge_mono: float = -1e9
        self.last_solved_challenge_epoch: Optional[float] = None
        self.consecutive_restarts: int = 0
        self.consecutive_rejoins: int = 0
        self.consecutive_challenge_failures: int = 0
        self.total_restarts: int = 0
        self.total_challenges: int = 0

        self.baseline: Optional[ProgressSnapshot] = None
        self.latest_snapshot: Optional[ProgressSnapshot] = None
        self.seen_tools: set = set()
        self.last_progress_mono: float = now
        self.last_progress_deltas: List[str] = []

        self.challenge_detected_mono: Optional[float] = None
        self.disconnect_first_seen_mono: Optional[float] = None
        self.post_challenge_pending: bool = False
        self.post_challenge_since_mono: Optional[float] = None
        self.window_drift_since_mono: Optional[float] = None
        self.telemetry_missing_since_mono: Optional[float] = None
        self.seen_join_count: int = 0
        self.seen_place_id: Optional[str] = None
        self.seen_job_id: Optional[str] = None
        self.hop_stale_job_id: Optional[str] = None
        self.hops_since_progress: int = 0
        self.last_join_transition_mono: float = now
        self.server_prefix_since_mono: Optional[float] = None

        self.last_state: str = 'init'
        self.last_reason: str = 'inicializando'

        self.auth_invalid: bool = False
        self.auth_invalid_code: Optional[str] = None
        self.auth_invalid_reason: Optional[str] = None
        self.auth_invalid_since_mono: Optional[float] = None
        self.auth_invalid_device_epoch: Optional[int] = None
        self.auth_invalid_cookie_fp: Optional[str] = None

        self.seen_godhuman_user: str = ''
        self.waiting_for_stock: bool = False
        self.completed_username: Optional[str] = None
        self.last_rotate_attempt_mono: float = -1e9
        self.last_stock_poll_mono: float = -1e9
        self.stock_empty_notified: bool = False

    def mark_auth_invalid(
        self,
        now: float,
        *,
        error_code: str,
        reason: str,
        device_epoch: Optional[int] = None,
        cookie_fp: Optional[str] = None,
    ) -> None:
        self.auth_invalid = True
        self.auth_invalid_code = error_code
        self.auth_invalid_reason = reason
        self.auth_invalid_since_mono = now
        self.auth_invalid_device_epoch = device_epoch
        self.auth_invalid_cookie_fp = cookie_fp or ''
        self.challenge_detected_mono = None
        self.disconnect_first_seen_mono = None
        self.last_state = 'auth_expired'
        self.last_reason = reason

    def clear_auth_invalid(self, now: float) -> None:
        if not self.auth_invalid:
            return
        self.auth_invalid = False
        self.auth_invalid_code = None
        self.auth_invalid_reason = None
        self.auth_invalid_since_mono = None
        self.auth_invalid_device_epoch = None
        self.auth_invalid_cookie_fp = None
        self.consecutive_restarts = 0
        self.consecutive_challenge_failures = 0
        self.last_challenge_mono = -1e9
        self.last_restart_mono = -1e9
        self._reset_session(now)

    def _reset_session(self, now: float) -> None:
        self.session_started_mono = now
        self.baseline = None
        self.latest_snapshot = None
        self.seen_tools = set()
        self.last_progress_mono = now
        self.last_progress_deltas = []
        self.challenge_detected_mono = None
        self.last_solved_challenge_epoch = None
        self.disconnect_first_seen_mono = None
        self.post_challenge_pending = False
        self.post_challenge_since_mono = None
        self.window_drift_since_mono = None
        self.telemetry_missing_since_mono = None
        self.seen_join_count = 0
        self.seen_place_id = None
        self.seen_job_id = None
        self.hop_stale_job_id = None
        self.hops_since_progress = 0
        self.last_join_transition_mono = now
        self.server_prefix_since_mono = None
        self.seen_godhuman_user = ''

    def shift_timers(self, delta: float) -> None:
        """Desloca apenas graces curtos de confirmação quando outra instância bloqueou o loop.

        Não desloca timers de wall-clock de sessão/boot/telemetria/stall (`session_started_mono`,
        `last_join_transition_mono`, `telemetry_missing_since_mono`, `server_prefix_since_mono`,
        `last_progress_mono`), pois o processo Android da irmã continua rodando em tempo real:
        deslocá-los congelava `boot_timeout`/`stall_timeout` por 15–25+ min quando a irmã entrava em loop.
        """
        if delta <= 0.0:
            return
        if self.challenge_detected_mono is not None:
            self.challenge_detected_mono += delta
        if self.post_challenge_since_mono is not None:
            self.post_challenge_since_mono += delta
        if self.disconnect_first_seen_mono is not None:
            self.disconnect_first_seen_mono += delta
        if self.window_drift_since_mono is not None:
            self.window_drift_since_mono += delta

    def effective_restart_cooldown(self) -> float:
        base = self.cfg.restart_cooldown_seconds
        if self.consecutive_restarts < 3:
            return base
        cap = min(900.0, max(base * 8.0, 300.0))
        return min(cap, base * (2 ** min(self.consecutive_restarts - 2, 4)))

    def record_restart(self, now: float, *, device_epoch: Optional[int] = None, launch_ts: Optional[float] = None) -> None:
        self.last_restart_mono = now
        self.total_restarts += 1
        self.consecutive_restarts += 1
        self.consecutive_rejoins = 0
        if device_epoch is not None:
            self.last_action_device_epoch = device_epoch
        if launch_ts is not None:
            self.last_action_log_cutoff = float(launch_ts)
        elif device_epoch is not None:
            self.last_action_log_cutoff = float(device_epoch)
        self.pid_change_device_epoch = None
        self.process_pid = None
        self._reset_session(now)

    def record_rejoin(self, now: float, *, device_epoch: Optional[int] = None, launch_ts: Optional[float] = None) -> None:
        """Registra reenvio rápido do deep link (após clicar Leave/Cancel) sem contar como crash/backoff."""
        prev_solved = self.last_solved_challenge_epoch
        self.last_restart_mono = now
        self.last_challenge_mono = -1e9
        self.consecutive_rejoins += 1
        if device_epoch is not None:
            self.last_action_device_epoch = device_epoch
        cutoff = float(launch_ts) if launch_ts is not None else (float(device_epoch) if device_epoch is not None else None)
        if cutoff is not None:
            self.last_action_log_cutoff = cutoff
        self._reset_session(now)
        if prev_solved is not None or cutoff is not None:
            self.last_solved_challenge_epoch = max(
                float(prev_solved or 0.0),
                float(cutoff or 0.0),
            )
        self.post_challenge_pending = True
        self.post_challenge_since_mono = now

    def record_challenge_attempt(
        self,
        now: float,
        *,
        solved: bool,
        challenge_epoch: Optional[float] = None,
    ) -> None:
        self.last_challenge_mono = now
        if solved:
            self.total_challenges += 1
            self.consecutive_restarts = 0
            self.consecutive_challenge_failures = 0
            self.post_challenge_pending = True
            self.post_challenge_since_mono = now
            if challenge_epoch is not None:
                self.last_solved_challenge_epoch = challenge_epoch
            self.challenge_detected_mono = None
        else:
            self.consecutive_challenge_failures += 1
            self.challenge_detected_mono = None

    def evaluate(self, probe: android_local.AndroidProbeResult, now: float) -> EvaluationDecision:
        # Primeiro ciclo real com processo já vivo ou troca de PID (ex.: Android auto-respawn pós-LMK)
        if probe.pid is not None:
            if self.process_pid is None and self.last_state == 'init':
                self.process_pid = probe.pid
                self.pid_change_device_epoch = None
                self._reset_session(now)
            elif self.process_pid is not None and probe.pid != self.process_pid:
                # No Android 12 (USAP pre-fork), `stat -c %Y /proc/$PID` pode ser anterior à morte do PID antigo.
                # Gravamos o epoch real da troca de PID para nunca herdar o `*_Player_*_last.log` do processo morto.
                self.process_pid = probe.pid
                self.pid_change_device_epoch = probe.device_epoch
                self._reset_session(now)
            else:
                self.process_pid = probe.pid

        floor_vals = [
            v
            for v in (probe.process_start_epoch, self.last_action_device_epoch, self.pid_change_device_epoch)
            if v is not None
        ]
        effective_floor = max(floor_vals) if floor_vals else None

        log_created_epoch = android_local.parse_log_filename_epoch(probe.log_name)
        log_belongs_to_previous_pid = (
            log_created_epoch is not None
            and self.pid_change_device_epoch is not None
            and abs(probe.device_epoch - log_created_epoch) < 86400
            and log_created_epoch < (self.pid_change_device_epoch - 5)
        )
        log_fresh = (
            probe.log_mtime is not None
            and not log_belongs_to_previous_pid
            and (effective_floor is None or probe.log_mtime >= effective_floor - 3)
        )
        log = probe.log_state if log_fresh else android_local.AndroidLogState()

        if log.in_game:
            self.post_challenge_pending = False
            self.post_challenge_since_mono = None
            self.consecutive_rejoins = 0
            first_join_from_home = (
                self.seen_join_count == 0
                and log.join_count > 0
                and self.last_state in (
                    'joining',
                    'not_in_game',
                    'booting',
                    'challenge_pending',
                    'challenge_detected',
                )
            )
            join_changed = (
                first_join_from_home
                or (self.seen_join_count > 0 and log.join_count > self.seen_join_count)
                or (bool(log.active_place_id) and bool(self.seen_place_id) and log.active_place_id != self.seen_place_id)
                or (bool(log.active_job_id) and bool(self.seen_job_id) and log.active_job_id != self.seen_job_id)
            )
            if join_changed:
                if first_join_from_home:
                    self.session_started_mono = now
                self.last_join_transition_mono = now
                self.telemetry_missing_since_mono = None
                self.server_prefix_since_mono = None
                if self.latest_snapshot is not None:
                    self.hops_since_progress += 1
                    if self.latest_snapshot.job_id and self.latest_snapshot.job_id != log.active_job_id:
                        self.hop_stale_job_id = self.latest_snapshot.job_id
            if log.join_count > self.seen_join_count:
                self.seen_join_count = log.join_count
            if log.active_place_id:
                self.seen_place_id = log.active_place_id
            if log.active_job_id:
                self.seen_job_id = log.active_job_id
            if log.server_prefix_seen and self.server_prefix_since_mono is None:
                self.server_prefix_since_mono = now

        expected_user = (self.account_cfg.get('username') or '').strip().lower()
        telem_user = (
            str(probe.telemetry.get('username') or '').strip().lower()
            if isinstance(probe.telemetry, dict)
            else ''
        )
        telem_user_ok = (not expected_user) or (bool(telem_user) and telem_user == expected_user)
        telem_fresh = (
            probe.telemetry is not None
            and probe.telemetry_mtime is not None
            and telem_user_ok
            and (effective_floor is None or probe.telemetry_mtime >= effective_floor - 3)
            and not (log_fresh and not log.in_game)
        )
        if telem_fresh and probe.telemetry is not None and log.in_game and log.active_job_id:
            telem_job = str(probe.telemetry.get('job_id') or '').strip()
            if telem_job and telem_job != log.active_job_id:
                same_clock = (
                    log.last_join_epoch is not None
                    and abs(probe.device_epoch - log.last_join_epoch) < 86400
                )
                if (self.hop_stale_job_id is not None and telem_job == self.hop_stale_job_id) or (
                    same_clock and probe.telemetry_mtime is not None and probe.telemetry_mtime < int(log.last_join_epoch) - 3
                ):
                    telem_fresh = False
                    if self.hop_stale_job_id is None:
                        self.hop_stale_job_id = telem_job

        hb_age = (
            max(0, probe.device_epoch - (probe.telemetry_mtime or probe.device_epoch))
            if (telem_fresh and probe.telemetry_mtime is not None)
            else None
        )
        telem_alive = telem_fresh and hb_age is not None and hb_age < 45

        if self.waiting_for_stock:
            self.last_state = 'waiting_stock'
            self.last_reason = f'conta_pronta ({self.completed_username or "anterior"}); aguardando estoque'
            return EvaluationDecision(ACTION_NONE, 'waiting_stock', self.last_reason)

        if self.auth_invalid:
            recovered_in_game = (
                log_fresh
                and log.in_game
                and (
                    self.auth_invalid_device_epoch is None
                    or log.last_join_epoch is None
                    or abs(probe.device_epoch - log.last_join_epoch) >= 86400
                    or log.last_join_epoch > (self.auth_invalid_device_epoch + 1)
                )
            )
            if recovered_in_game or telem_alive:
                self.clear_auth_invalid(now)
            else:
                self.last_state = 'auth_expired'
                self.last_reason = self.auth_invalid_reason or 'cookie_invalid_or_expired'
                return EvaluationDecision(ACTION_NONE, 'auth_expired', self.last_reason)

        restart_cooldown = self.effective_restart_cooldown()
        restart_cooldown_elapsed = now - self.last_restart_mono
        restart_cooldown_ok = restart_cooldown_elapsed >= restart_cooldown
        backoff_rem = int(max(1.0, restart_cooldown - restart_cooldown_elapsed)) if not restart_cooldown_ok else 0

        # 1. Processo ausente
        if probe.pid is None:
            self.process_pid = None
            self.challenge_detected_mono = None
            self.disconnect_first_seen_mono = None
            self.last_state = 'process_missing'
            self.last_reason = 'roblox_nao_esta_rodando'
            if restart_cooldown_ok:
                return EvaluationDecision(ACTION_RESTART_ANDROID, 'process_missing', 'Processo do Roblox não está rodando')
            reason = (
                f'cooldown_backoff ({backoff_rem}s | seq={self.consecutive_restarts})'
                if self.consecutive_restarts >= 3
                else 'Aguardando cooldown de restart'
            )
            return EvaluationDecision(ACTION_NONE, 'cooldown', reason)

        # 2. Desafio ativo tem prioridade sobre a telemetria do servidor anterior.
        challenge_already_solved_same_event = (
            self.last_solved_challenge_epoch is not None
            and log.challenge_last_epoch is not None
            and log.challenge_last_epoch <= self.last_solved_challenge_epoch
            and (now - self.last_challenge_mono) < 120.0
        )
        log_cutoff = self.last_action_log_cutoff if self.last_action_log_cutoff is not None else self.last_action_device_epoch
        challenge_predates_last_action = (
            log_cutoff is not None
            and log.challenge_last_epoch is not None
            and abs(probe.device_epoch - log.challenge_last_epoch) < 86400
            and log.challenge_last_epoch < (float(log_cutoff) - 0.25)
        )
        if (
            self.challenge_enabled
            and log.challenge_active
            and not challenge_already_solved_same_event
            and not challenge_predates_last_action
        ):
            if self.challenge_detected_mono is None:
                self.challenge_detected_mono = now
            wait_elapsed = now - self.challenge_detected_mono
            confirmed = (
                self.cfg.challenge_confirm_seconds <= 0.0
                or ((log.challenge_displayed or log.challenge_invalidated) and wait_elapsed >= self.cfg.challenge_confirm_seconds)
                or wait_elapsed >= max(self.cfg.challenge_confirm_seconds, 2.0)
            )
            cooldown_ch_ok = (now - self.last_challenge_mono) >= self.cfg.challenge_cooldown_seconds
            detail = log.challenge_type or 'press_and_hold'
            if confirmed and cooldown_ch_ok:
                self.last_state = 'challenge_detected'
                self.last_reason = f'press_and_hold:{detail}'
                return EvaluationDecision(
                    ACTION_LOCAL_CHALLENGE,
                    'challenge_detected',
                    f'Press & Hold / {detail} detectado na janela do CloudBlue',
                )
            self.last_state = 'challenge_pending'
            self.last_reason = f'Desafio {detail} carregando ({wait_elapsed:.0f}s)'
            return EvaluationDecision(ACTION_NONE, 'challenge_pending', self.last_reason)
        self.challenge_detected_mono = None

        # 3. Desconexão / ErrorPrompt (cruzado com telemetria viva para evitar falsos restarts)
        disconnect_reason: Optional[str] = None
        if telem_fresh and probe.telemetry:
            gui_err = probe.telemetry.get('error_message')
            if isinstance(gui_err, str) and gui_err.strip():
                disconnect_reason = f'gui_error: {gui_err.strip()}'

        if disconnect_reason is None and log.disconnected and not log.teleport_in_progress:
            # Se a telemetria da própria conta está batendo heartbeat vivo DEPOIS do timestamp
            # do suposto disconnect no log (e sem erro de GuiService), o player está vivo no jogo!
            superseded_by_live_telem = False
            if telem_alive and probe.telemetry_mtime is not None:
                if log.disconnect_epoch is not None:
                    same_clock = abs(probe.device_epoch - log.disconnect_epoch) < 86400
                    if same_clock and probe.telemetry_mtime >= int(log.disconnect_epoch) + 5:
                        superseded_by_live_telem = True
                elif (
                    log.active_job_id
                    and isinstance(probe.telemetry, dict)
                    and str(probe.telemetry.get('job_id') or '') == log.active_job_id
                ):
                    superseded_by_live_telem = True
            if not superseded_by_live_telem:
                disconnect_reason = log.disconnect_reason or 'disconnected'

        if disconnect_reason is not None:
            if self.disconnect_first_seen_mono is None:
                self.disconnect_first_seen_mono = now
            disc_elapsed = now - self.disconnect_first_seen_mono
            self.last_state = 'disconnected'
            self.last_reason = disconnect_reason
            fast_kick_reasons = (
                'chuoi_hub_script_updated',
                'chuoi_hub_session_expired',
                'chuoi_hub_invalid_response',
                'player_kicked_disconnect',
            )
            if not log.in_game:
                # ErrorPrompt / Join Error 529/524/279 fora do jogo nunca fecha sozinho: age imediatamente (0s)!
                effective_disc_grace = (
                    0.0
                    if log.error_prompt_seen
                    else min(
                        self.cfg.disconnect_grace_seconds,
                        1.5 if self.post_challenge_pending else 4.0,
                    )
                )
            elif (
                disconnect_reason in fast_kick_reasons
                or disconnect_reason.startswith('gui_error:')
                or log.error_prompt_seen
            ):
                # Modal de ErrorPrompt / GuiService (Kick 267, Security kick, Disconnect 277, etc.)
                # nunca fecha sozinho: usa grace curto de 3s em vez de esperar 45s parado na tela de erro.
                effective_disc_grace = min(self.cfg.disconnect_grace_seconds, 3.0)
            elif not telem_alive and self.latest_snapshot is None:
                # Desconexão durante o boot inicial (ex: Peer Disconnected antes da 1ª telemetria)
                effective_disc_grace = min(self.cfg.disconnect_grace_seconds, 5.0)
            else:
                effective_disc_grace = self.cfg.disconnect_grace_seconds
            if disc_elapsed >= effective_disc_grace and restart_cooldown_ok:
                return EvaluationDecision(
                    ACTION_RESTART_ANDROID,
                    'disconnected',
                    f'Desconectado há {int(disc_elapsed)}s: {disconnect_reason}',
                )
            return EvaluationDecision(
                ACTION_NONE,
                'disconnect_grace',
                f'Aguardando reconexão ({int(disc_elapsed)}s/{int(effective_disc_grace)}s): {disconnect_reason}',
            )
        self.disconnect_first_seen_mono = None

        # 3.5. Janela freeform escapou para fullscreen (cobrindo a irmã)
        if self.account_cfg.get('window_mode') == 'freeform' and probe.window_mode_actual == 'fullscreen':
            if self.window_drift_since_mono is None:
                self.window_drift_since_mono = now
            drift_elapsed = now - self.window_drift_since_mono
            if drift_elapsed >= 30.0 and restart_cooldown_ok:
                self.last_state = 'window_drift'
                self.last_reason = f'fullscreen_drift_{int(drift_elapsed)}s'
                return EvaluationDecision(
                    ACTION_RESTART_ANDROID,
                    'window_drift',
                    f'Janela escapou para fullscreen há {int(drift_elapsed)}s; reabrindo em freeform',
                )
        else:
            self.window_drift_since_mono = None

        # 4. Telemetria fresca em jogo -> checa heartbeat e progresso real
        session_age = now - self.session_started_mono
        if telem_fresh and probe.telemetry is not None:
            snap = extract_progress_snapshot(
                probe.telemetry,
                expected_username=self.account_cfg.get('username'),
            )
            if snap is not None:
                self.latest_snapshot = snap
                self.hop_stale_job_id = None
                self.telemetry_missing_since_mono = None
                cur_hb_age = max(0, probe.device_epoch - (probe.telemetry_mtime or probe.device_epoch))

                if cur_hb_age >= self.cfg.heartbeat_stale_seconds:
                    self.last_state = 'telemetry_frozen'
                    self.last_reason = f'heartbeat_parado_{cur_hb_age}s'
                    hop_age = now - self.last_join_transition_mono
                    hop_grace = min(self.cfg.boot_grace_seconds, self.cfg.heartbeat_stale_seconds)
                    already_stale_before_reload = (
                        self.hops_since_progress == 0
                        and session_age < self.cfg.boot_grace_seconds
                        and probe.process_start_epoch is not None
                        and (probe.device_epoch - probe.process_start_epoch) >= self.cfg.boot_grace_seconds
                        and cur_hb_age >= self.cfg.heartbeat_stale_seconds
                        and (
                            log.last_join_epoch is None
                            or abs(probe.device_epoch - log.last_join_epoch) >= 86400
                            or (probe.device_epoch - log.last_join_epoch) >= hop_grace
                        )
                    )
                    if (
                        not log.teleport_in_progress
                        and (session_age >= self.cfg.boot_grace_seconds or already_stale_before_reload)
                        and (hop_age >= hop_grace or already_stale_before_reload)
                        and restart_cooldown_ok
                    ):
                        return EvaluationDecision(
                            ACTION_RESTART_ANDROID,
                            'telemetry_frozen',
                            f'Telemetria congelada há {cur_hb_age}s',
                            idle_seconds=float(cur_hb_age),
                            snapshot=snap,
                        )
                    return EvaluationDecision(
                        ACTION_NONE,
                        'telemetry_frozen',
                        self.last_reason,
                        idle_seconds=float(cur_hb_age),
                        snapshot=snap,
                    )

                deltas: List[str] = []
                if self.baseline is None:
                    self.baseline = snap
                    self.seen_tools.update(snap.tools.keys())
                    self.last_progress_mono = now
                    self.last_progress_deltas = ['baseline_inicial']
                    self.hops_since_progress = 0
                    deltas = ['baseline_inicial']
                else:
                    deltas = diff_progress(self.baseline, snap, seen_tools=self.seen_tools)
                    self.seen_tools.update(snap.tools.keys())
                    self.baseline = _advance_snapshot(self.baseline, snap)
                    if deltas:
                        self.last_progress_mono = now
                        self.last_progress_deltas = deltas
                        self.consecutive_restarts = 0
                        self.hops_since_progress = 0

                idle_for = max(0.0, now - self.last_progress_mono)
                hop_age = max(0.0, now - self.last_join_transition_mono)
                non_xp_quest = is_non_xp_quest(snap)
                script_not_loaded = (
                    not snap.team
                    and not snap.kaitun_engine
                    and not snap.kaitun_mission
                    and not non_xp_quest
                )

                # Falha explícita do loader do script (Whitelist loader: /api/load_script HTTP_0 / load_exhausted)
                # SOMENTE quando a conta continua sem time e sem Kaitun (evita falso positivo em sessões saudáveis pós-hop).
                if script_not_loaded and log.script_loader_failed and not deltas and not log.teleport_in_progress:
                    loader_grace = 15.0 if log.script_loader_error == 'whitelist_load_exhausted' else 60.0
                    if idle_for >= loader_grace:
                        err_label = log.script_loader_error or 'script_loader_failed'
                        self.last_state = 'script_loader_failed'
                        self.last_reason = f'{err_label}_{int(idle_for)}s'
                        if restart_cooldown_ok:
                            return EvaluationDecision(
                                ACTION_RESTART_ANDROID,
                                'script_loader_failed',
                                f'Loader do script falhou ({err_label}) sem entrar em time há {int(idle_for)}s',
                                idle_seconds=idle_for,
                                snapshot=snap,
                            )
                        return EvaluationDecision(
                            ACTION_NONE,
                            'script_loader_failed',
                            f'cooldown_restart ({err_label} há {int(idle_for)}s)',
                            idle_seconds=idle_for,
                            snapshot=snap,
                        )

                if non_xp_quest:
                    effective_stall_timeout = max(
                        self.cfg.stall_timeout_seconds,
                        min(900.0, self.cfg.stall_timeout_seconds * 3.0),
                    )
                elif script_not_loaded:
                    # Sem time e sem Kaitun: evita esperar o TeleportReconnect aos 240s + pos_hop de 270s (~10 min parado).
                    effective_stall_timeout = min(self.cfg.stall_timeout_seconds, 180.0)
                else:
                    effective_stall_timeout = self.cfg.stall_timeout_seconds

                max_grace_hops = 6 if non_xp_quest else (0 if script_not_loaded else (3 if not snap.team else 2))
                post_hop_stall_grace = (
                    0.0
                    if script_not_loaded
                    else min(effective_stall_timeout, 270.0 if not snap.team else 180.0)
                )
                in_post_hop_grace = (
                    self.hops_since_progress > 0
                    and self.hops_since_progress <= max_grace_hops
                    and hop_age < post_hop_stall_grace
                    and idle_for < (effective_stall_timeout + post_hop_stall_grace)
                )

                # Permite detectar stall mais cedo se o processo já estava vivo há > boot_grace_seconds antes do watchdog iniciar
                proc_age = (
                    max(0, probe.device_epoch - probe.process_start_epoch)
                    if probe.process_start_epoch is not None
                    else 0
                )
                boot_ready = (
                    session_age >= self.cfg.boot_grace_seconds
                    or proc_age >= self.cfg.boot_grace_seconds
                    or script_not_loaded
                )

                if (
                    not log.teleport_in_progress
                    and not in_post_hop_grace
                    and idle_for >= effective_stall_timeout
                    and boot_ready
                ):
                    self.last_state = 'stalled'
                    self.last_reason = f'sem_progresso_{int(idle_for)}s'
                    if restart_cooldown_ok:
                        stall_msg = (
                            f'Sem time/Kaitun carregado há {int(idle_for)}s'
                            if script_not_loaded
                            else f'Sem ganho de XP/Beli/Fragmentos/Level/Itens há {int(idle_for)}s'
                        )
                        return EvaluationDecision(
                            ACTION_RESTART_ANDROID,
                            'stalled',
                            stall_msg,
                            idle_seconds=idle_for,
                            snapshot=snap,
                        )
                    return EvaluationDecision(
                        ACTION_NONE,
                        'stalled',
                        f'cooldown_restart ({int(idle_for)}s sem progresso)',
                        idle_seconds=idle_for,
                        snapshot=snap,
                    )

                self.last_state = 'farming'
                delta_str = ', '.join(deltas) if deltas else None
                if delta_str:
                    self.last_reason = delta_str
                elif idle_for >= effective_stall_timeout and (log.teleport_in_progress or in_post_hop_grace):
                    self.last_reason = (
                        'teleporte_em_andamento'
                        if log.teleport_in_progress
                        else f'pos_hop_{int(hop_age)}s/{int(post_hop_stall_grace)}s (idle_{int(idle_for)}s)'
                    )
                elif non_xp_quest and idle_for >= self.cfg.stall_timeout_seconds:
                    qlabel = (snap.kaitun_mission or snap.kaitun_engine)[:42]
                    self.last_reason = f'quest:{qlabel} (idle_{int(idle_for)}s/{int(effective_stall_timeout)}s)'
                elif script_not_loaded:
                    self.last_reason = f'sem_time_idle_{int(idle_for)}s/{int(effective_stall_timeout)}s'
                else:
                    self.last_reason = f'idle_{int(idle_for)}s'
                return EvaluationDecision(
                    ACTION_NONE,
                    'farming',
                    self.last_reason,
                    progress_delta=delta_str,
                    deltas=tuple(deltas),
                    idle_seconds=idle_for,
                    snapshot=snap,
                )

        # 5. Sem telemetria fresca ainda
        if not log.in_game:
            post_ch_age = (
                max(0.0, now - self.post_challenge_since_mono)
                if (self.post_challenge_pending and self.post_challenge_since_mono is not None)
                else None
            )
            effective_join_grace = (
                min(self.cfg.join_grace_seconds, 25.0)
                if post_ch_age is not None
                else self.cfg.join_grace_seconds
            )
            wait_age = post_ch_age if post_ch_age is not None else session_age
            self.last_state = 'not_in_game'
            self.last_reason = f'fora_do_jogo_{int(wait_age)}s'
            if wait_age >= effective_join_grace and restart_cooldown_ok:
                prefix = 'Pós-desafio fora do jogo' if post_ch_age is not None else 'Roblox aberto mas fora do jogo'
                return EvaluationDecision(
                    ACTION_RESTART_ANDROID,
                    'not_in_game',
                    f'{prefix} há {int(wait_age)}s',
                )
            return EvaluationDecision(
                ACTION_NONE,
                'joining',
                f'Aguardando entrada no jogo ({int(wait_age)}s/{int(effective_join_grace)}s)',
            )

        if not probe.autoexec_present:
            self.last_state = 'autoexec_missing'
            self.last_reason = 'watchdog_telemetry.lua ausente no Autoexec'
            return EvaluationDecision(ACTION_NONE, 'autoexec_missing', self.last_reason)

        # Guarda contra leitura parcial de JSON durante `writefile` do Lua
        if self.telemetry_missing_since_mono is None:
            self.telemetry_missing_since_mono = now
        missing_elapsed = now - self.telemetry_missing_since_mono
        missing_grace = min(45.0, self.cfg.heartbeat_stale_seconds)

        is_heavy_sea = log.active_place_id in ('79091703265657', '100117331123089')
        post_hop_age = max(0.0, now - self.last_join_transition_mono)
        post_hop_grace = min(self.cfg.boot_grace_seconds, 270.0 if is_heavy_sea else 210.0)
        prefix_grace = min(self.cfg.boot_grace_seconds, 210.0 if is_heavy_sea else 150.0)
        prefix_elapsed = (now - self.server_prefix_since_mono) if self.server_prefix_since_mono is not None else None
        prefix_ok = prefix_elapsed is None or prefix_elapsed >= prefix_grace
        prefix_stall_limit = min(self.cfg.boot_grace_seconds, 270.0 if is_heavy_sea else 190.0)
        prefix_stalled = (
            prefix_elapsed is not None
            and prefix_elapsed >= max(prefix_grace, prefix_stall_limit)
            and post_hop_age >= max(post_hop_grace, prefix_stall_limit)
        )
        awaiting_post_hop = (
            self.hop_stale_job_id is not None
            or log.teleport_in_progress
            or (self.hops_since_progress > 0 and (post_hop_age < post_hop_grace or not prefix_ok))
        )

        if self.latest_snapshot is None or awaiting_post_hop:
            boot_expired = (
                not log.teleport_in_progress
                and missing_elapsed >= missing_grace
                and (
                    (session_age >= self.cfg.boot_grace_seconds and post_hop_age >= post_hop_grace and prefix_ok)
                    or prefix_stalled
                )
            )
            if boot_expired and restart_cooldown_ok:
                self.last_state = 'telemetry_missing'
                self.last_reason = f'sem_telemetria_{int(post_hop_age)}s'
                return EvaluationDecision(
                    ACTION_RESTART_ANDROID,
                    'telemetry_missing',
                    f'Em jogo mas sem telemetria há {int(post_hop_age)}s após entrar no Sea',
                )
            self.last_state = 'booting'
            label = 'pos_hop' if self.latest_snapshot is not None else 'carregando'
            self.last_reason = (
                f'{label} ({int(session_age)}s/{int(self.cfg.boot_grace_seconds)}s'
                f' | sea={int(post_hop_age)}s/{int(post_hop_grace)}s)'
            )
            return EvaluationDecision(ACTION_NONE, 'booting', self.last_reason)

        if session_age >= self.cfg.boot_grace_seconds and missing_elapsed >= missing_grace and restart_cooldown_ok:
            self.last_state = 'telemetry_missing'
            self.last_reason = f'sem_telemetria_{int(missing_elapsed)}s'
            return EvaluationDecision(
                ACTION_RESTART_ANDROID,
                'telemetry_missing',
                f'Telemetria ausente há {int(missing_elapsed)}s',
            )

        self.last_state = 'booting'
        self.last_reason = f'aguardando_telemetria ({int(missing_elapsed)}s/{int(missing_grace)}s)'
        return EvaluationDecision(ACTION_NONE, 'booting', self.last_reason)


def load_config(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f'Arquivo de configuração não encontrado: {path}')
    raw = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(raw, dict) or not isinstance(raw.get('accounts'), dict) or not raw['accounts']:
        raise ValueError('monitor_termux.json precisa conter um objeto "accounts" não vazio')
    return raw


def select_accounts(raw_cfg: Dict[str, Any], accounts_filter: Optional[Sequence[str]]) -> List[Tuple[str, Dict[str, Any]]]:
    accounts = raw_cfg['accounts']
    if not accounts_filter:
        return list(accounts.items())
    selected: List[Tuple[str, Dict[str, Any]]] = []
    for alias in accounts_filter:
        if alias not in accounts:
            raise ValueError(f'Conta desconhecida: {alias}')
        selected.append((alias, accounts[alias]))
    return selected


class TermuxWatchdogRunner:
    def __init__(
        self,
        config_path: Path,
        *,
        accounts_filter: Optional[Sequence[str]] = None,
        dry_run: bool = False,
        verbose: bool = False,
        root: Path = ROOT,
        mac_solve_fn: Optional[Any] = None,
        cookie_verify_fn: Optional[Callable[[Optional[str]], Tuple[str, str]]] = None,
        rotate_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        pull_cookie_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        mark_invalid_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        inject_cookie_fn: Optional[Callable[..., Dict[str, str]]] = None,
        relaunch_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        stop_pkg_fn: Optional[Callable[..., None]] = None,
    ):
        self.config_path = config_path
        self.raw_cfg = load_config(config_path)
        self.wcfg = WatchdogConfig.from_config(self.raw_cfg)
        self.ccfg = ChallengeConfig.from_config(self.raw_cfg)
        self.arcfg = AutoRotateConfig.from_config(self.raw_cfg)
        self.accounts = dict(select_accounts(self.raw_cfg, accounts_filter))
        self.dry_run = dry_run
        self.verbose = verbose
        self.root = root
        self._mac_solve_fn = mac_solve_fn
        self._cookie_verify_fn = cookie_verify_fn or _verify_local_cookie_status
        self._rotate_fn = rotate_fn or panel_sync.rotate_finished_on_panel
        self._pull_cookie_fn = pull_cookie_fn or panel_sync.pull_cookie_from_panel
        self._mark_invalid_fn = mark_invalid_fn or panel_sync.mark_pulled_invalid_on_panel
        self._inject_cookie_fn = inject_cookie_fn or login_cookie.inject_cookie_into_package
        self._relaunch_fn = relaunch_fn or android_local.relaunch_blox_fruits
        self._stop_pkg_fn = stop_pkg_fn or android_local.stop_package
        self.log_path = root / 'data/watchdog_termux.log'
        self.status_path = root / 'data/watchdog_status.json'
        self.seen_state_path = root / 'data/webhook_seen_state.json'
        self.lock_path = root / 'data/.watchdog_termux.lock'
        self.pid_path = root / 'data/watchdog_termux.pid'
        now = time.monotonic()
        self.watchers: Dict[str, AccountWatcher] = {
            alias: AccountWatcher(
                alias,
                self.wcfg,
                challenge_enabled=self.ccfg.enabled,
                account_cfg=acfg,
                now=now,
            )
            for alias, acfg in self.accounts.items()
        }
        self._last_trim_mono: Dict[str, float] = {}
        self._last_auth_recheck_mono: Dict[str, float] = {}
        self._last_visual_error_scan_mono: Dict[str, float] = {}
        self._last_logged_state: Dict[str, str] = {}
        self._last_heartbeat_log_mono: float = -1e9
        self._stop_requested = False

        self.whcfg = discord_webhook.WebhookConfig.from_config(self.raw_cfg, root=self.root)
        if self.dry_run:
            self.whcfg = discord_webhook.WebhookConfig(enabled=False)
        self.notifier = discord_webhook.DiscordNotifier(
            self.whcfg,
            log_fn=lambda m: self._say('webhook', m),
        )
        self.pscfg = panel_sync.PanelSyncConfig.from_config(self.raw_cfg, root=self.root)
        if self.dry_run:
            self.pscfg = panel_sync.PanelSyncConfig(enabled=False)
        self.panel_sync = panel_sync.PanelSyncClient(
            self.pscfg,
            log_fn=lambda m: self._say('painel', m),
        )
        self._wh_prev_snap: Dict[str, ProgressSnapshot] = {}
        self._wh_seen_notifs: Dict[str, set] = {}
        self._wh_seen_inv_max: Dict[str, Dict[Tuple[str, str], float]] = {}
        self._wh_seen_tools: Dict[str, set] = {}
        self._wh_dedup_mono: Dict[Tuple[str, str, str], float] = {}
        self._wh_summary_baseline: Dict[str, ProgressSnapshot] = {}
        self._last_summary_mono: float = now
        self._load_webhook_seen_state()

    def _account_state_key(self, alias: str, username: Optional[str] = None) -> str:
        u = (username or self.accounts.get(alias, {}).get('username') or alias).strip().lower()
        return u or alias

    def _load_webhook_seen_state(self) -> None:
        if not self.seen_state_path.is_file():
            return
        try:
            raw = json.loads(self.seen_state_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for alias in self.accounts:
            ukey = self._account_state_key(alias)
            entry = raw.get(ukey)
            if not isinstance(entry, dict):
                continue
            inv_map: Dict[Tuple[str, str], float] = {}
            raw_inv = entry.get('inventory_max')
            if isinstance(raw_inv, dict):
                for composite, cnt in raw_inv.items():
                    if '::' in composite:
                        bucket, iname = composite.split('::', 1)
                        num = _finite_number(cnt)
                        if num is not None and num > 0:
                            inv_map[(bucket, iname)] = num
            if inv_map:
                self._wh_seen_inv_max[alias] = inv_map
            raw_tools = entry.get('tools')
            if isinstance(raw_tools, list):
                self._wh_seen_tools[alias] = {str(t) for t in raw_tools if isinstance(t, str) and t}

    def _save_webhook_seen_state(self) -> None:
        if self.dry_run:
            return
        existing: Dict[str, Any] = {}
        if self.seen_state_path.is_file():
            try:
                loaded = json.loads(self.seen_state_path.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    existing = loaded
            except (OSError, ValueError):
                existing = {}
        for alias in self.accounts:
            ukey = self._account_state_key(alias)
            inv_map = self._wh_seen_inv_max.get(alias) or {}
            tools_set = self._wh_seen_tools.get(alias) or set()
            existing[ukey] = {
                'inventory_max': {f'{b}::{n}': c for (b, n), c in sorted(inv_map.items())},
                'tools': sorted(tools_set),
            }
        try:
            _write_json_atomic(self.seen_state_path, existing)
        except OSError:
            pass

    def _emit_loot_dedup(
        self,
        *,
        alias: str,
        username: str,
        tier: str,
        item_name: str,
        category: str,
        source: str,
        detail: str,
        snap: ProgressSnapshot,
        now: float,
    ) -> bool:
        key = (alias, tier, item_name.strip().lower())
        last_sent = self._wh_dedup_mono.get(key, -1e9)
        if (now - last_sent) < 180.0:
            return False
        self._wh_dedup_mono[key] = now
        log_event(
            self.log_path,
            'loot_detected',
            alias=alias,
            tier=tier,
            item=item_name,
            category=category,
            source=source,
            detail=detail,
        )
        return self.notifier.notify_loot(
            alias=alias,
            username=username,
            tier=tier,
            item_name=item_name,
            category=category,
            source=source,
            detail=detail,
            level=snap.level,
            place_id=snap.place_id,
        )

    def _process_webhook_telemetry(
        self,
        alias: str,
        acfg: Dict[str, Any],
        snap: ProgressSnapshot,
        now: float,
    ) -> None:
        username = snap.username or str(acfg.get('username') or alias)
        prev = self._wh_prev_snap.get(alias)
        seen_notifs = self._wh_seen_notifs.setdefault(alias, set())
        seen_inv = self._wh_seen_inv_max.setdefault(alias, {})
        seen_tools = self._wh_seen_tools.setdefault(alias, set())

        if prev is None:
            self._wh_prev_snap[alias] = snap
            self._wh_summary_baseline[alias] = snap
            for pair in snap.recent_notifications:
                seen_notifs.add(pair)
            changed_seen = False
            for tname in snap.tools.keys():
                if tname not in seen_tools:
                    seen_tools.add(tname)
                    changed_seen = True
            if snap.inventory_ok:
                for bucket in _INV_BUCKETS:
                    for iname, cmetrics in snap.inventory.get(bucket, {}).items():
                        k = (bucket, iname)
                        new_c = cmetrics.get('count', 1.0)
                        if new_c > seen_inv.get(k, 0.0):
                            seen_inv[k] = new_c
                            changed_seen = True
            if changed_seen:
                self._save_webhook_seen_state()
            return

        changed_seen = False
        # 1. Inventário (Storage): só alerta se superar o máximo já visto (imune a oscilação do gc_cache)
        if snap.inventory_ok:
            if not prev.inventory_ok and not seen_inv:
                # Primeira leitura de inventário válida após baseline sem inventário: popula sem disparar falsos alertas
                for bucket in _INV_BUCKETS:
                    for iname, cmetrics in snap.inventory.get(bucket, {}).items():
                        seen_inv[(bucket, iname)] = max(seen_inv.get((bucket, iname), 0.0), cmetrics.get('count', 1.0))
                changed_seen = True
            else:
                candidates: List[Tuple[str, str, str, int, float]] = []
                for bucket in _INV_BUCKETS:
                    label = _INV_LABELS[bucket]
                    curr_items = snap.inventory.get(bucket, {})
                    for iname, cmetrics in curr_items.items():
                        k = (bucket, iname)
                        max_seen = seen_inv.get(k, 0.0)
                        new_cnt = cmetrics.get('count', 1.0)
                        if new_cnt > max_seen:
                            seen_inv[k] = new_cnt
                            changed_seen = True
                            tier = discord_webhook.classify_item_tier(
                                iname,
                                bucket=bucket,
                                rarity_num=cmetrics.get('rarity'),
                            )
                            if tier:
                                gain = int(max(1, round(new_cnt - max_seen)))
                                candidates.append((tier, iname, label, gain, new_cnt))
                # Trava anti-burst para gc_cache: >=4 itens raros na mesma leitura indica sync parcial tardio, não drop real
                is_gc_burst = snap.inventory_source == 'gc_cache' and len(candidates) >= 4
                if not is_gc_burst:
                    for tier, iname, label, gain, new_cnt in candidates:
                        self._emit_loot_dedup(
                            alias=alias,
                            username=username,
                            tier=tier,
                            item_name=iname,
                            category=label,
                            source=f'Inventário ({snap.inventory_source or "storage"})',
                            detail=f'+{gain} no inventário (total: {int(round(new_cnt))})',
                            snap=snap,
                            now=now,
                        )
                else:
                    log_event(
                        self.log_path,
                        'gc_cache_sync_absorbed',
                        alias=alias,
                        count=len(candidates),
                        items=[c[1] for c in candidates[:10]],
                    )

        # 2. Backpack / Character Tools (cumulativo contra respawn/flicker)
        if snap.tools:
            for tname, tvals in snap.tools.items():
                if tname not in seen_tools:
                    seen_tools.add(tname)
                    changed_seen = True
                    if prev.tools:
                        tier = discord_webhook.classify_item_tier(
                            tname,
                            rarity_num=tvals.get('Rarity'),
                        )
                        if tier:
                            self._emit_loot_dedup(
                                alias=alias,
                                username=username,
                                tier=tier,
                                item_name=tname,
                                category='Tool / Backpack',
                                source='Backpack',
                                detail='Novo item detectado na mochila',
                                snap=snap,
                                now=now,
                            )

        if changed_seen:
            self._save_webhook_seen_state()

        # 3. Troca de DevilFruit equipada
        if snap.devil_fruit and snap.devil_fruit != prev.devil_fruit:
            tier = discord_webhook.classify_item_tier(snap.devil_fruit, bucket='fruits')
            if tier:
                self._emit_loot_dedup(
                    alias=alias,
                    username=username,
                    tier=tier,
                    item_name=snap.devil_fruit,
                    category='Devil Fruit',
                    source='Data.DevilFruit',
                    detail=f'Fruta alterada: `{prev.devil_fruit or "nenhuma"}` -> `{snap.devil_fruit}`',
                    snap=snap,
                    now=now,
                )

        # 4. Notificações em tempo real (PlayerGui.Notifications)
        for pair in snap.recent_notifications:
            if pair in seen_notifs:
                continue
            seen_notifs.add(pair)
            _nts, ntext = pair
            hit = discord_webhook.detect_loot_in_notification(ntext)
            if hit:
                tier, item_name = hit
                self._emit_loot_dedup(
                    alias=alias,
                    username=username,
                    tier=tier,
                    item_name=item_name,
                    category='Drop / Notificação',
                    source='PlayerGui.Notifications',
                    detail=f'Mensagem do jogo: `{ntext}`',
                    snap=snap,
                    now=now,
                )
        if len(seen_notifs) > 200:
            seen_notifs.clear()
            for pair in snap.recent_notifications:
                seen_notifs.add(pair)

        # 5. Marcos de Level (cada 100 levels) ou troca de Sea
        if prev.level is not None and snap.level is not None and snap.level > prev.level:
            if int(snap.level) // 100 > int(prev.level) // 100:
                milestone_lvl = (int(snap.level) // 100) * 100
                self.notifier.notify_milestone(
                    alias=alias,
                    username=username,
                    title=f'Marco de Level {milestone_lvl}+',
                    detail=f'Subiu para o Level **{int(snap.level)}**!',
                    level=snap.level,
                    beli=snap.beli,
                    fragments=snap.fragments,
                    place_id=snap.place_id,
                )
        if prev.place_id and snap.place_id and prev.place_id != snap.place_id:
            old_sea = discord_webhook._sea_label(prev.place_id)
            new_sea = discord_webhook._sea_label(snap.place_id)
            if old_sea != new_sea:
                self.notifier.notify_milestone(
                    alias=alias,
                    username=username,
                    title=f'Troca de Sea ({old_sea} -> {new_sea})',
                    detail=f'Entrou no **{new_sea}**.',
                    level=snap.level,
                    beli=snap.beli,
                    fragments=snap.fragments,
                    place_id=snap.place_id,
                )

        self._wh_prev_snap[alias] = _advance_snapshot(prev, snap)

    def _say(self, alias: str, msg: str) -> None:
        print(f'[{_now_iso()}] [{alias}] {msg}', flush=True)

    def _shift_sibling_timers(self, active_alias: str, delta: float) -> None:
        if delta <= 0.0:
            return
        for other_alias, other_watcher in self.watchers.items():
            if other_alias != active_alias:
                other_watcher.shift_timers(delta)

    def deploy_assets_once(self) -> None:
        lua_dir = self.root / 'lua'
        if not lua_dir.is_dir():
            lua_dir = self.root.parent / 'lua'
        if not lua_dir.is_dir():
            return
        for alias, acfg in self.accounts.items():
            pkg = acfg.get('roblox_package')
            try:
                deployed = android_local.deploy_lua_assets(
                    lua_dir,
                    autoexec_dir=self.wcfg.autoexec_dir,
                    roblox_package=pkg,
                )
                if self.verbose and deployed:
                    self._say(alias, f'Assets Lua sincronizados: {", ".join(deployed)}')
            except (RuntimeError, OSError) as err:
                self._say(alias, f'Aviso ao sincronizar Lua: {err}')

    PROC_RSS_MODERATE_MB = 2300.0
    PROC_RSS_CRITICAL_MB = 2700.0

    def _maybe_trim_memory(
        self,
        alias: str,
        acfg: Dict[str, Any],
        probe: android_local.AndroidProbeResult,
        now: float,
    ) -> None:
        if self.dry_run or probe.pid is None or self.wcfg.trim_interval_seconds <= 0:
            return
        if (now - self._last_trim_mono.get(alias, -1e9)) < self.wcfg.trim_interval_seconds:
            return
        ratio: Optional[float] = None
        if probe.memcg_rss_bytes and probe.memcg_ram_limit_bytes and probe.memcg_ram_limit_bytes > 0:
            ratio = probe.memcg_rss_bytes / probe.memcg_ram_limit_bytes
        proc_mb: Optional[float] = (probe.rss_kb / 1024.0) if probe.rss_kb is not None else None

        level: Optional[str] = None
        if (ratio is not None and ratio >= 0.85) or (proc_mb is not None and proc_mb >= self.PROC_RSS_CRITICAL_MB):
            level = 'RUNNING_CRITICAL'
        elif (ratio is not None and ratio >= 0.72) or (proc_mb is not None and proc_mb >= self.PROC_RSS_MODERATE_MB):
            level = 'MODERATE'

        if level is None:
            return
        pkg = acfg.get('roblox_package', android_local.DEFAULT_ROBLOX_PACKAGE)
        if android_local.trim_package_memory(pkg, level=level):
            self._last_trim_mono[alias] = now
            if self.verbose:
                details = []
                if ratio is not None:
                    details.append(f'RAM {ratio * 100:.0f}%')
                if proc_mb is not None:
                    details.append(f'RSS {proc_mb:.0f}MB')
                suffix = f', {", ".join(details)}' if details else ''
                self._say(alias, f'Trim de memória enviado ({level}{suffix})')

    def _effective_auto_rotate_config(self) -> AutoRotateConfig:
        base = self.arcfg
        if base.explicit_local_override and not base.enabled:
            return base
        srv = getattr(self.panel_sync, 'last_server_auto_rotate', None)
        if isinstance(srv, dict):
            raw_lvl = _finite_number(srv.get('target_level'))
            target_level = max(1, min(10000, int(round(raw_lvl)))) if raw_lvl is not None else base.target_level
            return AutoRotateConfig(
                enabled=bool(srv.get('enabled', base.enabled)),
                target_level=target_level,
                require_godhuman=bool(srv.get('require_godhuman', base.require_godhuman)),
                auto_pull_next=bool(srv.get('auto_pull_next', base.auto_pull_next)),
                stock_poll_interval_seconds=base.stock_poll_interval_seconds,
                explicit_local_override=base.explicit_local_override,
            )
        return base

    def _resolve_panel_target(self) -> Tuple[str, str]:
        base_url = panel_sync.derive_mac_base_url(self.pscfg.url)
        token = (self.pscfg.token or '').strip()
        if not token:
            raw_ps = self.raw_cfg.get('panel_sync') or {}
            token_file = str(raw_ps.get('token_file') or '').strip()
            if token_file:
                tpath = Path(token_file)
                if not tpath.is_absolute():
                    tpath = self.root / tpath
                if tpath.is_file():
                    token = tpath.read_text(encoding='utf-8', errors='replace').strip()
        return base_url, token

    def _persist_vm_label_if_assigned(self, assigned_vm: str) -> None:
        clean_vm = (assigned_vm or '').strip()
        if not clean_vm:
            return
        ps_raw = self.raw_cfg.setdefault('panel_sync', {})
        cur_vm = str(ps_raw.get('vm_label') or '').strip()
        if cur_vm == clean_vm and self.pscfg.vm_label == clean_vm:
            return
        ps_raw['vm_label'] = clean_vm
        self.pscfg = panel_sync.PanelSyncConfig.from_config(self.raw_cfg, root=self.root)
        self.panel_sync.cfg = self.pscfg
        if not self.dry_run:
            try:
                _write_json_atomic(self.config_path, self.raw_cfg)
            except OSError:
                pass

    def _switch_to_pulled_account(
        self,
        alias: str,
        acfg: Dict[str, Any],
        watcher: AccountWatcher,
        pulled: Dict[str, Any],
    ) -> Tuple[str, Dict[str, Any]]:
        pkg = str(acfg.get('roblox_package') or android_local.DEFAULT_ROBLOX_PACKAGE)
        cookie = str(pulled.get('cookies') or '').strip()
        if not cookie:
            raise ValueError('Conta puxada do painel veio sem cookie .ROBLOSECURITY.')

        assigned_vm = str(pulled.get('vm_label') or '').strip()
        if assigned_vm:
            self._persist_vm_label_if_assigned(assigned_vm)

        user_info = self._inject_cookie_fn(
            pkg,
            cookie,
            cfg_path=self.config_path,
            alias=alias,
        )
        new_user = str((user_info or {}).get('name') or pulled.get('username') or '').strip()
        if not new_user:
            raise ValueError('Não foi possível resolver o username da conta puxada.')

        acfg['username'] = new_user
        raw_accounts = self.raw_cfg.get('accounts')
        if isinstance(raw_accounts, dict) and isinstance(raw_accounts.get(alias), dict):
            raw_accounts[alias]['username'] = new_user
            if not self.dry_run:
                try:
                    _write_json_atomic(self.config_path, self.raw_cfg)
                except OSError:
                    pass

        now_mono = time.monotonic()
        watcher.clear_auth_invalid(now_mono)
        watcher.waiting_for_stock = False
        watcher.completed_username = None
        watcher.stock_empty_notified = False
        watcher.seen_godhuman_user = ''
        self._wh_prev_snap.pop(alias, None)
        self._wh_seen_notifs.pop(alias, None)
        self._wh_seen_inv_max.pop(alias, None)
        self._wh_seen_tools.pop(alias, None)
        self._wh_summary_baseline.pop(alias, None)
        self._load_webhook_seen_state()

        rep = self._relaunch_fn(acfg, workspace_dir=self.wcfg.workspace_dir)
        watcher.record_restart(
            time.monotonic(),
            device_epoch=rep.get('launch_epoch'),
            launch_ts=rep.get('launch_ts'),
        )
        self._restore_sibling_freeform_windows(alias)
        return new_user, rep

    def _enter_waiting_stock(
        self,
        alias: str,
        acfg: Dict[str, Any],
        watcher: AccountWatcher,
        *,
        old_user: str,
        lvl: Optional[int],
        reason_detail: str,
    ) -> Dict[str, Any]:
        pkg = str(acfg.get('roblox_package') or android_local.DEFAULT_ROBLOX_PACKAGE)
        try:
            self._stop_pkg_fn(pkg)
        except Exception as err:
            self._say(alias, f'Aviso ao parar {pkg} aguardando estoque: {err}')
        watcher.waiting_for_stock = True
        watcher.completed_username = old_user
        watcher.last_stock_poll_mono = time.monotonic()
        if not watcher.stock_empty_notified:
            watcher.stock_empty_notified = True
            self._say(
                alias,
                f'Conta {old_user} finalizada (Lv {lvl or 2800} + Godhuman -> Pronta)! '
                f'{reason_detail} VM pausada aguardando nova conta no estoque.',
            )
            log_event(
                self.log_path,
                'auto_rotate_waiting_stock',
                alias=alias,
                username=old_user,
                level=lvl,
                detail=reason_detail,
            )
            self.notifier.notify_watchdog_event(
                alias=alias,
                username=old_user,
                event_title='🏁 Conta Pronta — Aguardando Estoque',
                reason=f'Conta {old_user} bateu Lv {lvl or 2800} + Godhuman e foi movida para Pronta. {reason_detail}',
                severity='success',
            )
        return {
            'state': 'waiting_stock',
            'action': ACTION_AUTO_ROTATE,
            'mode': 'waiting_stock',
            'completed_username': old_user,
        }

    def _handle_auto_rotate_finished(
        self,
        alias: str,
        acfg: Dict[str, Any],
        watcher: AccountWatcher,
        snap: ProgressSnapshot,
        ar_cfg: AutoRotateConfig,
        now: float,
    ) -> Optional[Dict[str, Any]]:
        if (now - watcher.last_rotate_attempt_mono) < 20.0:
            return None
        base_url, token = self._resolve_panel_target()
        if not base_url or not token:
            return None
        watcher.last_rotate_attempt_mono = now
        t0 = time.monotonic()

        old_user = (snap.username or str(acfg.get('username') or '')).strip()
        if not old_user:
            return None
        lvl = int(round(snap.level)) if snap.level is not None else None
        vm_label = str(self.pscfg.vm_label or '').strip()
        if vm_label.upper() == 'AUTO':
            vm_label = ''

        fstyle, fmast, fstyles = panel_sync.extract_fighting_style(snap.tools, snap.tool_tooltips)
        if not fstyle and snapshot_has_godhuman(snap):
            fstyle = 'Godhuman'

        # Garante que os últimos dados (level 2800, GHM, frutas/itens) cheguem ao painel antes de promover
        if not getattr(self.panel_sync, '_custom_sender', True):
            try:
                final_payload = panel_sync.extract_account_telemetry(
                    snap,
                    alias=alias,
                    acfg=acfg,
                    vm_label=vm_label,
                    watchdog_state='completed',
                )
                panel_sync._post_sync_payload_json(self.pscfg.url, token, final_payload, timeout=self.pscfg.timeout_seconds)
            except Exception:
                pass

        try:
            rot_res = self._rotate_fn(
                base_url,
                token,
                username=old_user,
                vm_label=vm_label,
                level=lvl,
                fighting_style=fstyle,
                fighting_style_mastery=fmast,
                fighting_styles=fstyles,
                pull_next=ar_cfg.auto_pull_next,
            )
        except Exception as err:
            self._say(alias, f'Aviso ao finalizar/rotacionar {old_user} no painel: {err}')
            log_event(self.log_path, 'auto_rotate_panel_error', alias=alias, username=old_user, error=str(err))
            return None

        if not ar_cfg.auto_pull_next:
            res = self._enter_waiting_stock(
                alias,
                acfg,
                watcher,
                old_user=old_user,
                lvl=lvl,
                reason_detail='Auto-puxar nova conta está desativado.',
            )
            self._shift_sibling_timers(alias, time.monotonic() - t0)
            return res

        candidate = rot_res.get('next_account')
        if not isinstance(candidate, dict) or not candidate.get('cookies'):
            res = self._enter_waiting_stock(
                alias,
                acfg,
                watcher,
                old_user=old_user,
                lvl=lvl,
                reason_detail='Nenhuma conta livre no estoque.',
            )
            self._shift_sibling_timers(alias, time.monotonic() - t0)
            return res

        for attempt in range(3):
            cand_user = str(candidate.get('username') or '').strip()
            try:
                new_user, rep = self._switch_to_pulled_account(alias, acfg, watcher, candidate)
                self._shift_sibling_timers(alias, time.monotonic() - t0)
                self._say(
                    alias,
                    f'AUTO-TROCA CONCLUÍDA: {old_user} (Lv {lvl} + Godhuman) -> Pronta | '
                    f'Nova conta iniciada do estoque: {new_user} (VM={self.pscfg.vm_label or vm_label})',
                )
                log_event(
                    self.log_path,
                    'auto_rotate_completed',
                    alias=alias,
                    old_username=old_user,
                    new_username=new_user,
                    level=lvl,
                    relaunch=rep,
                )
                self.notifier.notify_watchdog_event(
                    alias=alias,
                    username=old_user,
                    event_title='🏁 Meta atingida — Conta Pronta & Nova Conta Iniciada',
                    reason=f'{old_user} bateu Lv {lvl} + Godhuman -> Pronta. VM puxou {new_user} do estoque para upar do zero.',
                    severity='success',
                )
                return {
                    'state': 'rotated',
                    'action': ACTION_AUTO_ROTATE,
                    'mode': 'rotated',
                    'old_username': old_user,
                    'new_username': new_user,
                    'relaunch': rep,
                }
            except login_cookie.CookieRejectedError as rerr:
                self._say(alias, f'Cookie rejeitado para clone do estoque "{cand_user}": {rerr}')
                log_event(
                    self.log_path,
                    'auto_rotate_pulled_cookie_invalid',
                    alias=alias,
                    username=cand_user,
                    error=str(rerr),
                )
                if cand_user:
                    try:
                        hs = 'moderada' if rerr.http_status == 403 else 'cookie_invalido'
                        self._mark_invalid_fn(base_url, token, username=cand_user, health_status=hs, detail=str(rerr))
                    except Exception:
                        pass
                if attempt < 2:
                    try:
                        candidate = self._pull_cookie_fn(base_url, token, vm_label=vm_label)
                        continue
                    except Exception:
                        candidate = None
                        break
            except Exception as err:
                self._say(alias, f'Erro transitório ao iniciar {cand_user or "nova conta"}: {err}')
                log_event(self.log_path, 'auto_rotate_switch_error', alias=alias, username=cand_user, error=str(err))
                break

        res = self._enter_waiting_stock(
            alias,
            acfg,
            watcher,
            old_user=old_user,
            lvl=lvl,
            reason_detail='Sem clone válido disponível no momento; tentando novamente.',
        )
        self._shift_sibling_timers(alias, time.monotonic() - t0)
        return res

    def _try_pull_and_start_from_stock(
        self,
        alias: str,
        acfg: Dict[str, Any],
        watcher: AccountWatcher,
        ar_cfg: AutoRotateConfig,
        now: float,
    ) -> Optional[Dict[str, Any]]:
        if not ar_cfg.auto_pull_next:
            return None
        if (now - watcher.last_stock_poll_mono) < ar_cfg.stock_poll_interval_seconds:
            return None
        base_url, token = self._resolve_panel_target()
        if not base_url or not token:
            return None
        watcher.last_stock_poll_mono = now
        vm_label = str(self.pscfg.vm_label or '').strip()
        if vm_label.upper() == 'AUTO':
            vm_label = ''
        t0 = time.monotonic()

        for attempt in range(3):
            try:
                candidate = self._pull_cookie_fn(base_url, token, vm_label=vm_label)
            except Exception:
                return None
            cand_user = str(candidate.get('username') or '').strip()
            try:
                old_user = watcher.completed_username or str(acfg.get('username') or '')
                new_user, rep = self._switch_to_pulled_account(alias, acfg, watcher, candidate)
                self._shift_sibling_timers(alias, time.monotonic() - t0)
                self._say(alias, f'Nova conta encontrada no estoque: {new_user} — iniciando farm do zero!')
                log_event(
                    self.log_path,
                    'auto_rotate_resumed_from_stock',
                    alias=alias,
                    old_username=old_user,
                    new_username=new_user,
                    relaunch=rep,
                )
                self.notifier.notify_watchdog_event(
                    alias=alias,
                    username=new_user,
                    event_title='🚀 Nova conta puxada do estoque',
                    reason=f'Estoque reabastecido: VM iniciou {new_user} (anterior: {old_user}).',
                    severity='success',
                )
                return {
                    'state': 'rotated',
                    'action': ACTION_AUTO_ROTATE,
                    'mode': 'resumed_from_stock',
                    'old_username': old_user,
                    'new_username': new_user,
                    'relaunch': rep,
                }
            except login_cookie.CookieRejectedError as rerr:
                if cand_user:
                    try:
                        hs = 'moderada' if rerr.http_status == 403 else 'cookie_invalido'
                        self._mark_invalid_fn(base_url, token, username=cand_user, health_status=hs, detail=str(rerr))
                    except Exception:
                        pass
                if attempt >= 2:
                    return None
            except Exception as err:
                self._say(alias, f'Erro ao ativar nova conta do estoque ({cand_user}): {err}')
                return None
        return None

    def _resolve_mac_challenge_target(self) -> Tuple[str, str]:
        if not self.ccfg.use_mac:
            return '', ''
        base_url = panel_sync.derive_mac_base_url(
            self.pscfg.url,
            explicit_base_url=self.ccfg.mac_url,
        )
        token = (self.pscfg.token or '').strip()
        if not token:
            raw_ps = self.raw_cfg.get('panel_sync') or {}
            token_file = str(raw_ps.get('token_file') or '').strip()
            if token_file:
                tpath = Path(token_file)
                if not tpath.is_absolute():
                    tpath = self.root / tpath
                if tpath.is_file():
                    token = tpath.read_text(encoding='utf-8', errors='replace').strip()
        if not base_url or not token:
            return '', ''
        return base_url, token

    def _handle_mac_challenge(
        self,
        alias: str,
        acfg: Dict[str, Any],
        watcher: AccountWatcher,
        probe: android_local.AndroidProbeResult,
        reason: str,
        base_url: str,
        token: str,
        t0: float,
    ) -> Optional[Dict[str, Any]]:
        username = str(acfg.get('username') or '').strip()
        vm_label = str(self.pscfg.vm_label or 'VSPHONE').strip()
        blox_url = str(acfg.get('blox_fruits_url') or 'https://www.roblox.com/games/start?placeId=2753915549')
        self._say(alias, f'AÇÃO: {reason} — solicitando Press and Hold automático no Roblox do Mac ({username})...')
        log_event(
            self.log_path,
            'mac_challenge_requested',
            alias=alias,
            username=username,
            vm_label=vm_label,
            reason=reason,
        )

        extracted_cookie = ''
        try:
            extracted_cookie = android_local.extract_roblox_cookie(acfg) or ''
        except Exception:
            extracted_cookie = ''

        solve_fn = self._mac_solve_fn or panel_sync.request_mac_handoff
        mac_res = solve_fn(
            base_url,
            token,
            username=username,
            alias=alias,
            vm_label=vm_label,
            blox_fruits_url=blox_url,
            reason=reason,
            cookie=extracted_cookie,
            timeout_seconds=self.ccfg.mac_timeout_seconds,
            poll_interval_seconds=self.ccfg.mac_poll_interval_seconds,
            notify_fn=lambda msg: self._say(alias, f'[Mac] {msg}'),
        )
        status = str(mac_res.get('status') or '')
        if status == 'completed':
            rep = android_local.relaunch_blox_fruits(acfg, workspace_dir=self.wcfg.workspace_dir)
            fresh_challenge_epoch = max(
                float(probe.log_state.challenge_last_epoch or 0.0),
                float(probe.device_epoch),
                float(int(time.time())),
            )
            now_mono = time.monotonic()
            watcher.record_challenge_attempt(
                now_mono,
                solved=True,
                challenge_epoch=fresh_challenge_epoch,
            )
            watcher.record_restart(now_mono, device_epoch=rep.get('launch_epoch'))
            watcher.post_challenge_pending = True
            watcher.post_challenge_since_mono = now_mono
            self._restore_sibling_freeform_windows(alias)
            self._shift_sibling_timers(alias, time.monotonic() - t0)
            log_event(
                self.log_path,
                'mac_challenge_finished',
                alias=alias,
                username=username,
                job_id=mac_res.get('job_id'),
                relaunch=rep,
            )
            self._say(alias, f'Entrada concluída no Mac ({username}). {acfg["roblox_package"]} reiniciado no VSPhone.')
            self.notifier.notify_watchdog_event(
                alias=alias,
                username=username or alias,
                event_title='✅ Verificação concluída no Mac',
                reason=f'Conta autenticada no Mac ({mac_res.get("job_id")}) e reiniciada no VSPhone',
                severity='success',
            )
            return {'action': ACTION_LOCAL_CHALLENGE, 'mode': 'mac', 'result': mac_res, 'relaunch': rep}

        if status == 'unavailable':
            log_event(
                self.log_path,
                'mac_challenge_unavailable',
                alias=alias,
                username=username,
                error_code=mac_res.get('error_code'),
                error=mac_res.get('error'),
            )
            self._say(
                alias,
                f'Mac indisponível para handoff ({mac_res.get("error_code")}: {mac_res.get("error")}). '
                f'Conclua a verificação manualmente ou verifique o servidor na porta 8787.',
            )
            watcher.record_challenge_attempt(time.monotonic(), solved=False)
            self.notifier.notify_watchdog_event(
                alias=alias,
                username=username or alias,
                event_title='⚠️ Desafio detectado — Mac indisponível',
                reason=f'{mac_res.get("error_code")}: {mac_res.get("error")}',
                severity='warn',
            )
            return {'action': ACTION_LOCAL_CHALLENGE, 'mode': 'manual_required', 'result': mac_res}

        error_code = str(mac_res.get('error_code') or 'mac_handoff_failed')
        error_msg = str(mac_res.get('error') or 'Falha no handoff do Mac')
        auth_fail = _classify_mac_auth_failure(error_code, error_msg)

        if auth_fail in ('cookie_invalid_or_expired', 'account_moderated_or_locked'):
            watcher.record_challenge_attempt(time.monotonic(), solved=False)
            self._pause_for_invalid_auth(
                alias,
                acfg,
                watcher,
                probe,
                error_code=auth_fail,
                reason=error_msg,
                cookie_fp=_cookie_fingerprint(extracted_cookie),
            )
            self._shift_sibling_timers(alias, time.monotonic() - t0)
            return {
                'action': ACTION_NONE,
                'mode': 'auth_expired',
                'error_code': auth_fail,
                'error': error_msg,
                'challenge': mac_res,
            }

        if auth_fail == 'cookie_username_mismatch':
            actual_user = _extract_mismatch_actual_username(error_msg)
            if not actual_user:
                try:
                    actual_user = android_local.detect_logged_in_username(acfg)
                except Exception:
                    actual_user = None
            if actual_user:
                self._apply_username_change(alias, acfg, watcher, actual_user)
            watcher.last_challenge_mono = -1e9
            watcher.challenge_detected_mono = None
            log_event(
                self.log_path,
                'mac_challenge_username_synced',
                alias=alias,
                previous_username=username,
                username=actual_user or username,
                error=error_msg,
            )
            self._say(
                alias,
                f'Divergência de conta no handoff ({error_msg}); username sincronizado para '
                f'{actual_user or username} — nova tentativa no próximo ciclo sem force-stop.',
            )
            self._shift_sibling_timers(alias, time.monotonic() - t0)
            return {'action': ACTION_NONE, 'mode': 'username_synced', 'challenge': mac_res}

        watcher.record_challenge_attempt(time.monotonic(), solved=False)
        log_event(
            self.log_path,
            'mac_challenge_failed',
            alias=alias,
            username=username,
            job_id=mac_res.get('job_id'),
            error_code=error_code,
            error=error_msg,
        )
        self.notifier.notify_watchdog_event(
            alias=alias,
            username=username or alias,
            event_title='⚠️ Handoff no Mac falhou — reiniciando VM',
            reason=f'{error_code}: {error_msg}',
            severity='warn',
        )
        rep = android_local.relaunch_blox_fruits(acfg, workspace_dir=self.wcfg.workspace_dir)
        watcher.record_restart(time.monotonic(), device_epoch=rep.get('launch_epoch'))
        watcher.last_challenge_mono = -1e9
        self._restore_sibling_freeform_windows(alias)
        self._shift_sibling_timers(alias, time.monotonic() - t0)
        return {'action': ACTION_RESTART_ANDROID, 'mode': 'mac_failed', 'challenge': mac_res, 'relaunch': rep}

    def _handle_local_challenge(
        self,
        alias: str,
        acfg: Dict[str, Any],
        watcher: AccountWatcher,
        probe: android_local.AndroidProbeResult,
        reason: str,
    ) -> Dict[str, Any]:
        if self.dry_run:
            self._say(alias, f'AÇÃO: {reason} — dry-run de handoff para o Mac.')
            log_event(self.log_path, 'local_challenge_started', alias=alias, reason=reason, dry_run=self.dry_run)
            return {'action': 'dry_run_local_challenge'}

        t0 = time.monotonic()
        mac_base, mac_token = self._resolve_mac_challenge_target()
        if mac_base and mac_token:
            mac_outcome = self._handle_mac_challenge(
                alias, acfg, watcher, probe, reason, mac_base, mac_token, t0
            )
            if mac_outcome is not None:
                return mac_outcome

        username = str(acfg.get('username') or alias)
        self._say(
            alias,
            f'ATENÇÃO: desafio de verificação detectado ({reason}) e servidor do Mac não configurado/indisponível. '
            f'Conclua manualmente na tela da VM ou configure panel_sync/token para abrir no Mac.',
        )
        log_event(self.log_path, 'challenge_manual_required', alias=alias, username=username, reason=reason)
        watcher.record_challenge_attempt(time.monotonic(), solved=False)
        self.notifier.notify_watchdog_event(
            alias=alias,
            username=username,
            event_title='⚠️ Verificação humana detectada — ação manual',
            reason=f'{reason} (configure panel_sync + token para acionar abertura no Mac)',
            severity='warn',
        )
        return {'action': ACTION_LOCAL_CHALLENGE, 'mode': 'manual_required', 'reason': reason}

    def _restore_sibling_freeform_windows(self, restarted_alias: str) -> None:
        """Traz de volta janelas irmãs freeform que possam ter ficado ocultas após o relaunch."""
        for other_alias, other_cfg in self.accounts.items():
            if other_alias == restarted_alias:
                continue
            try:
                android_local.bring_freeform_to_front(other_cfg)
            except (RuntimeError, ValueError, OSError):
                pass

    def _needs_freeform_restore(self, acfg: Dict[str, Any], probe: android_local.AndroidProbeResult) -> bool:
        if acfg.get('window_mode') != 'freeform' or probe.pid is None:
            return False
        if not probe.in_foreground or probe.window_mode_actual != 'freeform':
            return True
        target = android_local.normalize_window_bounds(acfg.get('window_bounds'))
        if target and not android_local._bounds_close_enough(probe.window_bounds_actual, target):
            return True
        return False

    BOOTING_SIBLING_BLOCK_SECONDS = 35.0

    @classmethod
    def _is_account_entering(
        cls,
        watcher: AccountWatcher,
        decision: EvaluationDecision,
        *,
        now: Optional[float] = None,
    ) -> bool:
        # Se a conta já acumulou falhas consecutivas de desafio (>=2) ou restarts (>=3),
        # não bloqueia a irmã saudável de abrir (evita starvation da metade da VM).
        if watcher.consecutive_challenge_failures >= 2 or watcher.consecutive_restarts >= 3:
            return False
        if decision.action in (ACTION_RESTART_ANDROID, ACTION_LOCAL_CHALLENGE):
            return True
        if decision.state in (
            'joining',
            'not_in_game',
            'challenge_pending',
            'challenge_detected',
            'disconnect_grace',
            'disconnected',
        ):
            return True
        if decision.state == 'booting' and watcher.latest_snapshot is None:
            # Bloqueia a irmã apenas durante o pico inicial de entrada/carregamento 3D (~35s).
            # Depois disso a instância já passou do splash/join/desafio e está só aguardando o Lua/Kaitun,
            # liberando a irmã morta em vez de deixá-la 100-150s parada em `waiting_sibling`.
            if now is not None:
                boot_elapsed = max(0.0, now - watcher.last_join_transition_mono)
                if boot_elapsed >= cls.BOOTING_SIBLING_BLOCK_SECONDS:
                    return False
            return True
        if decision.state == 'cooldown' and watcher.consecutive_restarts < 3:
            return True
        return False

    AUTH_RECHECK_INTERVAL_SECONDS = 15.0

    def _pause_for_invalid_auth(
        self,
        alias: str,
        acfg: Dict[str, Any],
        watcher: AccountWatcher,
        probe: android_local.AndroidProbeResult,
        *,
        error_code: str,
        reason: str,
        cookie_fp: Optional[str] = None,
    ) -> None:
        now = time.monotonic()
        already_same = watcher.auth_invalid and watcher.auth_invalid_code == error_code
        watcher.mark_auth_invalid(
            now,
            error_code=error_code,
            reason=reason,
            device_epoch=probe.device_epoch,
            cookie_fp=cookie_fp,
        )
        self._last_auth_recheck_mono[alias] = now
        username = str(acfg.get('username') or alias)
        log_event(
            self.log_path,
            'auth_cookie_invalid',
            alias=alias,
            username=username,
            error_code=error_code,
            reason=reason,
        )
        self._say(
            alias,
            f'ATENÇÃO: sessão Roblox inválida para {username} ({error_code}: {reason}). '
            f'Restarts automáticos pausados para evitar loop de erro 524; faça novo login na VM ou rode `vsphone login`.',
        )
        if not already_same:
            title = (
                '🔒 Conta moderada/bloqueada — restarts pausados'
                if error_code == 'account_moderated_or_locked'
                else '🔑 Cookie expirado/inválido — restarts pausados'
            )
            self.notifier.notify_watchdog_event(
                alias=alias,
                username=username,
                event_title=title,
                reason=f'{reason} | Faça login novamente na VM ou atualize o cookie no painel.',
                severity='warn',
            )

    def _maybe_recover_auth_from_cookie(
        self,
        alias: str,
        acfg: Dict[str, Any],
        watcher: AccountWatcher,
        now: float,
    ) -> None:
        if not watcher.auth_invalid or self.dry_run:
            return
        if (now - self._last_auth_recheck_mono.get(alias, -1e9)) < self.AUTH_RECHECK_INTERVAL_SECONDS:
            return
        self._last_auth_recheck_mono[alias] = now
        try:
            cookie = android_local.extract_roblox_cookie(acfg)
        except Exception:
            return
        fp = _cookie_fingerprint(cookie)
        if not fp or fp == (watcher.auth_invalid_cookie_fp or ''):
            return
        c_status, c_detail = self._cookie_verify_fn(cookie)
        if c_status == 'valid':
            watcher.clear_auth_invalid(now)
            if c_detail:
                self._apply_username_change(alias, acfg, watcher, c_detail)
            log_event(
                self.log_path,
                'auth_cookie_recovered',
                alias=alias,
                username=acfg.get('username') or c_detail,
            )
            self._say(
                alias,
                f'Novo cookie válido detectado ({acfg.get("username") or c_detail}); retomando monitoramento automático.',
            )
        elif c_status in ('invalid', 'moderated'):
            watcher.auth_invalid_cookie_fp = fp

    def _apply_username_change(
        self,
        alias: str,
        acfg: Dict[str, Any],
        watcher: AccountWatcher,
        detected: str,
    ) -> None:
        clean = (detected or '').strip()
        if not clean:
            return
        current = str(acfg.get('username') or '').strip()
        if clean.lower() == current.lower():
            return
        acfg['username'] = clean
        raw_accounts = self.raw_cfg.get('accounts')
        if isinstance(raw_accounts, dict) and isinstance(raw_accounts.get(alias), dict):
            raw_accounts[alias]['username'] = clean
            if not self.dry_run:
                try:
                    _write_json_atomic(self.config_path, self.raw_cfg)
                except OSError:
                    pass
        watcher.clear_auth_invalid(time.monotonic())
        watcher.latest_snapshot = None
        watcher.last_progress_mono = time.monotonic()
        self._wh_prev_snap.pop(alias, None)
        self._wh_summary_baseline.pop(alias, None)
        self._say(
            alias,
            f'Conta atualizada automaticamente em {acfg.get("roblox_package")}: '
            f'{current or "(vazio)"} -> {clean} (monitor_termux.json sincronizado)',
        )
        log_event(
            self.log_path,
            'account_username_synced',
            alias=alias,
            package=acfg.get('roblox_package'),
            previous_username=current,
            username=clean,
        )

    def _sync_detected_username(
        self,
        alias: str,
        acfg: Dict[str, Any],
        watcher: AccountWatcher,
        probe: android_local.AndroidProbeResult,
    ) -> None:
        detected = (getattr(probe, 'logged_in_username', None) or '').strip()
        if not detected and isinstance(probe.telemetry, dict):
            t_user = str(probe.telemetry.get('username') or '').strip()
            if t_user and t_user.lower() != 'unknown':
                detected = t_user
        if not detected:
            return
        self._apply_username_change(alias, acfg, watcher, detected)

    def run_once(self) -> Dict[str, Any]:
        summary: Dict[str, Any] = {}
        status_accounts: Dict[str, Any] = {}
        mem_summary: Dict[str, Any] = {}
        evaluated: List[Tuple[str, Dict[str, Any], AccountWatcher, android_local.AndroidProbeResult, EvaluationDecision, float]] = []

        for alias, acfg in self.accounts.items():
            watcher = self.watchers[alias]
            try:
                probe = android_local.probe_local_instance(
                    acfg,
                    autoexec_dir=self.wcfg.autoexec_dir,
                    workspace_dir=self.wcfg.workspace_dir,
                    min_log_epoch=watcher.last_action_log_cutoff or watcher.last_action_device_epoch,
                )
            except Exception as err:
                self._say(alias, f'Erro no probe local: {err}')
                log_event(self.log_path, 'probe_error', alias=alias, error=str(err))
                summary[alias] = {'state': 'probe_error', 'error': str(err)}
                status_accounts[alias] = {'state': 'probe_error', 'error': str(err)}
                continue

            self._sync_detected_username(alias, acfg, watcher, probe)

            if not mem_summary and probe.memcg_ram_limit_bytes:
                mem_summary = {
                    'rss_mb': round((probe.memcg_rss_bytes or 0) / (1024 * 1024), 1),
                    'swap_mb': round((probe.memcg_swap_bytes or 0) / (1024 * 1024), 1),
                    'ram_limit_mb': round(probe.memcg_ram_limit_bytes / (1024 * 1024), 1),
                }

            now = time.monotonic()
            self._maybe_recover_auth_from_cookie(alias, acfg, watcher, now)
            decision = watcher.evaluate(probe, now)
            self._maybe_trim_memory(alias, acfg, probe, now)

            snap = decision.snapshot or watcher.latest_snapshot
            if snap is not None and decision.snapshot is not None:
                if snapshot_has_godhuman(decision.snapshot):
                    watcher.seen_godhuman_user = decision.snapshot.username.strip().lower()
                self._process_webhook_telemetry(alias, acfg, snap, now)
                self.panel_sync.sync_snapshot(
                    snap,
                    alias=alias,
                    acfg=acfg,
                    watchdog_state=decision.state,
                    now_mono=now,
                )
            lvl = int(snap.level) if (snap and snap.level is not None) else None
            beli = int(snap.beli) if (snap and snap.beli is not None) else None
            exp = int(snap.exp) if (snap and snap.exp is not None) else None
            frags = int(snap.fragments) if (snap and snap.fragments is not None) else None
            hb_age = (
                max(0, probe.device_epoch - probe.telemetry_mtime)
                if probe.telemetry_mtime is not None
                else None
            )

            if self.verbose or decision.action != ACTION_NONE or decision.progress_delta:
                self._say(
                    alias,
                    f'estado={decision.state} pid={probe.pid} lvl={lvl} '
                    f'idle={int(decision.idle_seconds)}s hb={hb_age}s '
                    f'desafio={probe.log_state.challenge_active} motivo={decision.reason}',
                )

            prev_state = self._last_logged_state.get(alias)
            if prev_state != decision.state:
                self._last_logged_state[alias] = decision.state
                log_event(
                    self.log_path,
                    'state_changed',
                    alias=alias,
                    from_state=prev_state,
                    to_state=decision.state,
                    pid=probe.pid,
                    level=lvl,
                    reason=decision.reason,
                )

            status_accounts[alias] = {
                'username': acfg.get('username'),
                'package': acfg.get('roblox_package'),
                'pid': probe.pid,
                'rss_mb': round(probe.rss_kb / 1024.0, 1) if probe.rss_kb is not None else None,
                'state': decision.state,
                'action': decision.action,
                'reason': decision.reason,
                'idle_seconds': round(decision.idle_seconds, 1),
                'hb_age_seconds': hb_age,
                'level': lvl,
                'exp': exp,
                'beli': beli,
                'fragments': frags,
                'place_id': snap.place_id if snap else probe.log_state.active_place_id,
                'job_id': snap.job_id if snap else probe.log_state.active_job_id,
                'kaitun_engine': snap.kaitun_engine if snap else '',
                'kaitun_mission': snap.kaitun_mission if snap else '',
                'window_mode': probe.window_mode_actual,
                'window_bounds': probe.window_bounds_actual,
                'challenge_active': probe.log_state.challenge_active,
                'disconnected_log': probe.log_state.disconnected,
                'restarts_total': watcher.total_restarts,
                'challenges_total': watcher.total_challenges,
                'inventory_ok': snap.inventory_ok if snap else False,
                'inventory_count': snap.inventory_count if snap else 0,
                'inventory_source': snap.inventory_source if snap else '',
                'last_deltas': watcher.last_progress_deltas[:6],
            }
            evaluated.append((alias, acfg, watcher, probe, decision, now))

        # Se alguma janela freeform escapou para fullscreen, redimensiona imediatamente in-place
        # antes de executar ações na tela (evita que uma janela fullscreen cubra a irmã).
        if not self.dry_run:
            for alias, acfg, _watcher, probe, _decision, _eval_now in evaluated:
                if (
                    acfg.get('window_mode') == 'freeform'
                    and probe.pid is not None
                    and probe.window_mode_actual == 'fullscreen'
                ):
                    try:
                        android_local.resize_freeform_task(acfg, task_id=probe.task_id)
                    except (RuntimeError, ValueError, OSError) as err:
                        self._say(alias, f'Aviso ao corrigir janela fullscreen: {err}')

        sequential = self.wcfg.sequential_launch and len(self.accounts) > 1
        entering_aliases = [
            a
            for a, _acfg, w, _p, d, eval_now in evaluated
            if self._is_account_entering(w, d, now=eval_now) and d.action != ACTION_RESTART_ANDROID
        ]
        launched_in_cycle: Optional[str] = None

        for alias, acfg, watcher, probe, decision, now in evaluated:
            blocking_sibling: Optional[str] = None
            if sequential:
                other_entering = [a for a in entering_aliases if a != alias]
                if other_entering:
                    blocking_sibling = other_entering[0]
                elif launched_in_cycle is not None and launched_in_cycle != alias:
                    blocking_sibling = launched_in_cycle

            snap = decision.snapshot or watcher.latest_snapshot
            lvl = int(snap.level) if (snap and snap.level is not None) else None
            ar_cfg = self._effective_auto_rotate_config()

            if watcher.waiting_for_stock:
                if not self.dry_run and blocking_sibling is None:
                    resumed = self._try_pull_and_start_from_stock(alias, acfg, watcher, ar_cfg, now)
                    if resumed is not None:
                        launched_in_cycle = alias
                        status_accounts[alias]['state'] = resumed['state']
                        status_accounts[alias]['action'] = resumed['action']
                        status_accounts[alias]['username'] = acfg.get('username')
                        summary[alias] = resumed
                        continue
                summary[alias] = {'state': 'waiting_stock', 'action': ACTION_NONE}
                continue

            if (
                not self.dry_run
                and ar_cfg.enabled
                and self.panel_sync.enabled
                and decision.snapshot is not None
                and is_snapshot_farm_complete(
                    decision.snapshot,
                    target_level=ar_cfg.target_level,
                    require_godhuman=ar_cfg.require_godhuman,
                    seen_godhuman_same_user=(
                        bool(watcher.seen_godhuman_user)
                        and watcher.seen_godhuman_user == decision.snapshot.username.strip().lower()
                    ),
                )
            ):
                if blocking_sibling is not None:
                    wait_msg = f'Meta atingida (Lv {lvl} + Godhuman); aguardando {blocking_sibling} entrar antes de trocar conta'
                    if self.verbose:
                        self._say(alias, wait_msg)
                    status_accounts[alias]['action'] = 'waiting_sibling'
                    status_accounts[alias]['reason'] = wait_msg
                    summary[alias] = {
                        'state': decision.state,
                        'action': 'waiting_sibling',
                        'waiting_for': blocking_sibling,
                    }
                    continue
                rot_outcome = self._handle_auto_rotate_finished(
                    alias, acfg, watcher, decision.snapshot, ar_cfg, now
                )
                if rot_outcome is not None:
                    if rot_outcome.get('mode') == 'rotated':
                        launched_in_cycle = alias
                    status_accounts[alias]['state'] = rot_outcome['state']
                    status_accounts[alias]['action'] = rot_outcome['action']
                    status_accounts[alias]['username'] = acfg.get('username')
                    summary[alias] = rot_outcome
                    continue

            if decision.action == ACTION_LOCAL_CHALLENGE:
                act = self._handle_local_challenge(alias, acfg, watcher, probe, decision.reason)
                summary[alias] = {'state': decision.state, **act}
            elif decision.action == ACTION_RESTART_ANDROID:
                if blocking_sibling is not None:
                    if (
                        not self.dry_run
                        and probe.pid is not None
                        and watcher.post_challenge_pending
                        and watcher.consecutive_rejoins < 2
                        and decision.state == 'not_in_game'
                        and not probe.log_state.in_game
                        and probe.log_state.disconnect_reason != 'chuoi_hub_script_updated'
                    ):
                        t0 = time.monotonic()
                        try:
                            self._say(
                                alias,
                                f'Reenvio rápido pós-desafio na Home no mesmo PID (irmã {blocking_sibling} carregando).',
                            )
                            rep = android_local.rejoin_blox_fruits(
                                acfg,
                                workspace_dir=self.wcfg.workspace_dir,
                                wait_for_home=False,
                            )
                            watcher.record_rejoin(
                                time.monotonic(),
                                device_epoch=rep.get('launch_epoch'),
                                launch_ts=rep.get('launch_ts'),
                            )
                            self._restore_sibling_freeform_windows(alias)
                            summary[alias] = {'state': decision.state, 'action': ACTION_RESTART_ANDROID, 'relaunch': rep}
                            continue
                        except Exception as err:
                            self._say(alias, f'Aviso no rejoin rápido pós-desafio: {err}')
                        finally:
                            self._shift_sibling_timers(alias, time.monotonic() - t0)
                    wait_msg = f'Aguardando {blocking_sibling} entrar completamente ({decision.reason})'
                    if self.verbose:
                        self._say(alias, wait_msg)
                    status_accounts[alias]['action'] = 'waiting_sibling'
                    status_accounts[alias]['reason'] = wait_msg
                    summary[alias] = {
                        'state': decision.state,
                        'action': 'waiting_sibling',
                        'waiting_for': blocking_sibling,
                    }
                    continue

                if not self.dry_run and (
                    probe.log_state.disconnect_reason == 'join_error_524'
                    or 'join_error_524' in (decision.reason or '')
                ):
                    try:
                        local_cookie = android_local.extract_roblox_cookie(acfg)
                    except Exception:
                        local_cookie = None
                    c_status, c_detail = self._cookie_verify_fn(local_cookie)
                    if c_status in ('missing', 'invalid', 'moderated'):
                        auth_code = (
                            'account_moderated_or_locked'
                            if c_status == 'moderated'
                            else ('cookie_missing' if c_status == 'missing' else 'cookie_invalid_or_expired')
                        )
                        self._pause_for_invalid_auth(
                            alias,
                            acfg,
                            watcher,
                            probe,
                            error_code=auth_code,
                            reason=f'Erro 524 com sessão inválida: {c_detail}',
                            cookie_fp=_cookie_fingerprint(local_cookie),
                        )
                        status_accounts[alias]['state'] = 'auth_expired'
                        status_accounts[alias]['action'] = ACTION_NONE
                        status_accounts[alias]['reason'] = watcher.last_reason
                        summary[alias] = {
                            'state': 'auth_expired',
                            'action': ACTION_NONE,
                            'error_code': auth_code,
                            'reason': watcher.last_reason,
                        }
                        continue

                launched_in_cycle = alias
                self._say(alias, f'AÇÃO: reiniciando {acfg.get("roblox_package")} ({decision.reason})')
                log_event(self.log_path, 'restart_android', alias=alias, reason=decision.reason, dry_run=self.dry_run)
                if not self.dry_run:
                    self.notifier.notify_watchdog_event(
                        alias=alias,
                        username=str(acfg.get('username') or alias),
                        event_title=f'🔄 Restart automático ({acfg.get("roblox_package")})',
                        reason=decision.reason,
                        severity='warn',
                        extra_fields=[
                            {'name': 'Estado', 'value': decision.state, 'inline': True},
                            {'name': 'Level', 'value': str(lvl) if lvl is not None else '-', 'inline': True},
                        ],
                    )
                    t0 = time.monotonic()
                    was_post_challenge = watcher.post_challenge_pending
                    try:
                        script_engine_frozen = (
                            probe.log_state.disconnect_reason == 'chuoi_hub_script_updated'
                            or decision.state == 'telemetry_frozen'
                        )
                        can_warm_home_rejoin = (
                            probe.pid is not None
                            and not script_engine_frozen
                            and was_post_challenge
                            and decision.state == 'not_in_game'
                            and not probe.log_state.in_game
                            and not probe.log_state.error_prompt_seen
                            and watcher.consecutive_rejoins < 2
                        )
                        if can_warm_home_rejoin:
                            rep = android_local.rejoin_blox_fruits(
                                acfg,
                                workspace_dir=self.wcfg.workspace_dir,
                                wait_for_home=False,
                            )
                            watcher.record_rejoin(
                                time.monotonic(),
                                device_epoch=rep.get('launch_epoch'),
                                launch_ts=rep.get('launch_ts'),
                            )
                            self._say(
                                alias,
                                'Pós-desafio na tela inicial do Roblox — Blox Fruits reenviado no mesmo PID sem force-stop.',
                            )
                        else:
                            # Cold restart (am force-stop): NUNCA herda post_challenge_pending (25s),
                            # pois um boot frio precisa do join_grace_seconds completo (120s).
                            rep = android_local.relaunch_blox_fruits(acfg, workspace_dir=self.wcfg.workspace_dir)
                            watcher.record_restart(time.monotonic(), device_epoch=rep.get('launch_epoch'))
                        self._restore_sibling_freeform_windows(alias)
                        summary[alias] = {'state': decision.state, 'action': ACTION_RESTART_ANDROID, 'relaunch': rep}
                    except Exception as err:
                        self._say(alias, f'Erro ao reiniciar {alias}: {err}')
                        log_event(self.log_path, 'restart_error', alias=alias, error=str(err))
                        summary[alias] = {'state': decision.state, 'action': 'restart_error', 'error': str(err)}
                    finally:
                        self._shift_sibling_timers(alias, time.monotonic() - t0)
                else:
                    summary[alias] = {'state': decision.state, 'action': 'dry_run_restart'}
            else:
                if not self.dry_run and blocking_sibling is None and self._needs_freeform_restore(acfg, probe):
                    try:
                        android_local.bring_freeform_to_front(acfg)
                    except (RuntimeError, ValueError, OSError) as err:
                        self._say(alias, f'Aviso ao ajustar janela freeform: {err}')
                summary[alias] = {'state': decision.state, 'action': ACTION_NONE}

        try:
            _write_json_atomic(
                self.status_path,
                {
                    'updated_at': _now_iso(),
                    'watchdog_pid': os.getpid(),
                    'memory': mem_summary,
                    'accounts': status_accounts,
                },
            )
        except OSError:
            pass

        now_mono = time.monotonic()
        if (
            self.notifier.enabled
            and self.whcfg.summary_interval_seconds > 0
            and (now_mono - self._last_summary_mono) >= self.whcfg.summary_interval_seconds
        ):
            self._last_summary_mono = now_mono
            period_deltas: Dict[str, str] = {}
            for a, info in status_accounts.items():
                base = self._wh_summary_baseline.get(a)
                cur = self._wh_prev_snap.get(a)
                parts: List[str] = []
                if base and cur:
                    if base.level is not None and cur.level is not None and cur.level > base.level:
                        parts.append(f'Lv +{int(round(cur.level - base.level))}')
                    if base.beli is not None and cur.beli is not None and cur.beli != base.beli:
                        d_b = int(round(cur.beli - base.beli))
                        parts.append(f'Beli {"+" if d_b > 0 else ""}{d_b:,}'.replace(',', '.'))
                    if base.fragments is not None and cur.fragments is not None and cur.fragments > base.fragments:
                        parts.append(f'Frags +{int(round(cur.fragments - base.fragments))}')
                    self._wh_summary_baseline[a] = cur
                period_deltas[a] = ', '.join(parts) if parts else 'sem variação registrada'
            self.notifier.notify_periodic_summary(
                accounts_status=status_accounts,
                period_deltas=period_deltas,
                memory=mem_summary,
            )

        if (now_mono - self._last_heartbeat_log_mono) >= 300.0:
            self._last_heartbeat_log_mono = now_mono
            compact = {
                a: {
                    'state': info.get('state'),
                    'pid': info.get('pid'),
                    'lvl': info.get('level'),
                    'beli': info.get('beli'),
                    'idle_s': info.get('idle_seconds'),
                    'hb_s': info.get('hb_age_seconds'),
                    'restarts': info.get('restarts_total'),
                }
                for a, info in status_accounts.items()
            }
            log_event(self.log_path, 'heartbeat_summary', memory=mem_summary, accounts=compact)

        return summary

    def _acquire_singleton_lock(self) -> Any:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, 'a+', encoding='utf-8')
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise RuntimeError(f'Outra instância do watchdog já está ativa (lock: {self.lock_path})')
        fh.seek(0)
        fh.truncate()
        fh.write(f'{os.getpid()}\n')
        fh.flush()
        try:
            self.pid_path.write_text(f'{os.getpid()}\n', encoding='utf-8')
        except OSError:
            pass
        return fh

    def run_forever(self) -> int:
        lock_fh = None
        if not self.dry_run:
            lock_fh = self._acquire_singleton_lock()

        def _sig_handler(_signum: int, _frame: Any) -> None:
            self._stop_requested = True

        signal.signal(signal.SIGINT, _sig_handler)
        signal.signal(signal.SIGTERM, _sig_handler)

        try:
            self.deploy_assets_once()
            self._say('watchdog', f'Iniciado no Termux (PID {os.getpid()}) para contas: {", ".join(self.accounts)}')
            log_event(self.log_path, 'watchdog_started', pid=os.getpid(), accounts=list(self.accounts))
            self.notifier.notify_startup(self.accounts, watchdog_pid=os.getpid())
            while not self._stop_requested:
                fast_poll = False
                urgent_poll = False
                try:
                    cycle_summary = self.run_once()
                    fast_poll = any(
                        isinstance(info, dict)
                        and (
                            info.get('state') in (
                                'joining',
                                'not_in_game',
                                'disconnect_grace',
                                'challenge_pending',
                                'challenge_detected',
                            )
                            or info.get('action') in (ACTION_RESTART_ANDROID, ACTION_LOCAL_CHALLENGE)
                        )
                        for info in cycle_summary.values()
                    ) or any(w.post_challenge_pending for w in self.watchers.values())
                    urgent_poll = any(
                        isinstance(info, dict) and info.get('state') == 'disconnect_grace'
                        for info in cycle_summary.values()
                    ) or any(w.post_challenge_pending for w in self.watchers.values())
                except Exception as err:
                    self._say('watchdog', f'Erro inesperado no ciclo: {err}')
                    log_event(
                        self.log_path,
                        'cycle_exception',
                        error=str(err),
                        traceback=traceback.format_exc()[-1500:],
                    )
                if urgent_poll:
                    sleep_seconds = min(self.wcfg.poll_interval_seconds, 1.0)
                elif fast_poll:
                    sleep_seconds = min(self.wcfg.poll_interval_seconds, 2.0)
                else:
                    sleep_seconds = self.wcfg.poll_interval_seconds
                for _ in range(int(max(1.0, sleep_seconds) * 2)):
                    if self._stop_requested:
                        break
                    time.sleep(0.5)
            self._say('watchdog', 'Encerrado pelo sinal de parada.')
            log_event(self.log_path, 'watchdog_stopped', pid=os.getpid())
            return 0
        finally:
            self.notifier.stop()
            self.panel_sync.stop()
            if lock_fh is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                lock_fh.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog='watchdog_termux.py',
        description='Watchdog local para VSPhone no Termux (1 conta por VM + sync painel Mac/Discord).',
    )
    p.add_argument('--config', default=str(ROOT / 'monitor_termux.json'), help='Caminho para monitor_termux.json')
    p.add_argument('--accounts', nargs='*', help='Aliases específicos para monitorar (ex: main)')
    p.add_argument('--once', action='store_true', help='Executa apenas um ciclo de verificação e sai')
    p.add_argument('--status', action='store_true', help='Mostra estado atual da instância e sai')
    p.add_argument('--dry-run', action='store_true', help='Não executa restarts nem solicita handoff')
    p.add_argument('--verbose', '-v', action='store_true', help='Log detalhado de cada ciclo')
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    cfg_path = Path(args.config)

    if not android_local.check_root_access() and not args.dry_run:
        print('ERRO: root (su ou /system/bin/vu) indisponível neste shell do Termux. Conceda root e tente novamente.', file=sys.stderr)
        return 1

    try:
        runner = TermuxWatchdogRunner(
            cfg_path,
            accounts_filter=args.accounts,
            dry_run=args.dry_run,
            verbose=args.verbose or args.status or args.once,
        )
        if args.status or args.once:
            res = runner.run_once()
            runner.panel_sync.flush(timeout=4.0)
            runner.panel_sync.stop()
            if args.status:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        return runner.run_forever()
    except (FileNotFoundError, ValueError, RuntimeError) as err:
        print(f'ERRO: {err}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

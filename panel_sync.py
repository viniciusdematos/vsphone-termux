"""Cliente assíncrono de sincronização de telemetria do Watchdog CloudBlue para o Painel de Contas.

Usa apenas a biblioteca padrão (urllib.request + queue + threading) para manter
consumo de RAM mínimo no Termux e nunca bloquear o loop principal do watchdog.
Envia apenas dados de gameplay (level, raça, estilo de luta, frutas/itens míticos,
beli, fragmentos, sea) para o servidor local do Mac via Tailscale autenticado por token.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import queue
import re
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

import discord_webhook

# Estilos de luta oficiais do Blox Fruits (complementa `tooltip == "Melee"` das tools)
FIGHTING_STYLES: Dict[str, str] = {
    'combat': 'Combat',
    'black leg': 'Black Leg',
    'dark step': 'Dark Step',
    'electro': 'Electro',
    'electric': 'Electric',
    'fishman karate': 'Fishman Karate',
    'water kung fu': 'Water Kung Fu',
    'dragon claw': 'Dragon Claw',
    'dragon breath': 'Dragon Breath',
    'superhuman': 'Superhuman',
    'death step': 'Death Step',
    'sharkman karate': 'Sharkman Karate',
    'electric claw': 'Electric Claw',
    'dragon talon': 'Dragon Talon',
    'godhuman': 'Godhuman',
    'sanguine art': 'Sanguine Art',
}

# Skills ativas de Raça V3 no Blox Fruits
V3_SKILL_NAMES = frozenset({
    'last resort',        # Human V3
    'agility',            # Mink / Rabbit V3
    'water body',         # Fishman / Shark V3
    'heavenly blood',     # Skypiea / Angel V3
    'energy core',        # Cyborg V3
    'heightened senses',  # Ghoul V3
    'primordial reign',   # Draco V3
})

_RACE_STAGE_RANK: Dict[str, int] = {'V1': 1, 'V2': 2, 'V3': 3, 'V4': 4}
_REAL_GEAR_BUCKETS = frozenset({'swords', 'guns', 'wear'})
_REAL_GEAR_TOOLTIPS = frozenset({'sword', 'gun', 'wear', 'accessory'})


def _safe_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float('inf'), float('-inf')):
        return None
    return int(round(num))


def _norm_fruit_display(name: str) -> str:
    raw = (name or '').strip()
    if not raw:
        return ''
    if '-' in raw:
        mid = len(raw) // 2
        if len(raw) % 2 == 1 and raw[mid] == '-' and raw[:mid].strip().lower() == raw[mid + 1:].strip().lower():
            raw = raw[:mid].strip()
        else:
            left, right = raw.split('-', 1)
            if left.strip().lower() == right.strip().lower():
                raw = left.strip()
    if raw.lower().endswith(' fruit'):
        raw = raw[:-6].strip()
    return raw


def _is_polluted_gc_fruits(inv_source: str, bucket: str, bucket_items: Dict[str, Any]) -> bool:
    """Rejeita dumps de catálogo estático do Blox Fruits capturados por gc_cache."""
    if inv_source != 'gc_cache' or bucket != 'fruits':
        return False
    low_keys = {str(k).strip().lower() for k in bucket_items}
    if low_keys & {'meme-meme', 'meme fruit'}:
        return True
    if len(bucket_items) >= 90:
        return True
    unique_fruits = {_norm_fruit_display(str(k)).lower() for k in bucket_items if _norm_fruit_display(str(k))}
    return len(unique_fruits) >= 45


def _merge_entry(
    target: Dict[str, Dict[str, Any]],
    name: str,
    *,
    count: int = 1,
    mastery: Optional[int] = None,
    rarity: Optional[int] = None,
    category: str = '',
    source: str = '',
) -> None:
    clean = (name or '').strip()
    if not clean:
        return
    low = clean.lower()
    existing_key = next((k for k in target if k.lower() == low), None)
    key = existing_key or clean
    cur = target.get(key)
    if cur is None:
        entry: Dict[str, Any] = {'count': max(1, count)}
        if mastery is not None and mastery >= 0:
            entry['mastery'] = mastery
        if rarity is not None and rarity >= 0:
            entry['rarity'] = rarity
        if category:
            entry['category'] = category
        if source:
            entry['sources'] = [source]
        target[key] = entry
        return
    cur['count'] = max(int(cur.get('count', 1)), max(1, count))
    if mastery is not None and mastery >= 0:
        cur['mastery'] = max(int(cur.get('mastery', 0)), mastery)
    if rarity is not None and rarity >= 0:
        cur['rarity'] = max(int(cur.get('rarity', 0)), rarity)
    if category and not cur.get('category'):
        cur['category'] = category
    if source:
        srcs = set(cur.get('sources') or [])
        srcs.add(source)
        cur['sources'] = sorted(srcs)


def extract_fighting_style(
    tools: Dict[str, Dict[str, float]],
    tool_tooltips: Optional[Dict[str, str]] = None,
) -> Tuple[str, Optional[int], Dict[str, int]]:
    """Identifica o estilo de luta equipado/presente na mochila e sua maestria."""
    tooltips = tool_tooltips or {}
    found: Dict[str, int] = {}
    chosen_name = ''
    chosen_mastery: Optional[int] = None

    for tname, tvals in (tools or {}).items():
        low = tname.strip().lower()
        tip = str(tooltips.get(tname) or '').strip().lower()
        if tip == 'melee' or low in FIGHTING_STYLES:
            display = FIGHTING_STYLES.get(low, tname.strip())
            mast = _safe_int((tvals or {}).get('Level'))
            found[display] = max(found.get(display, 0), mast if mast is not None and mast >= 0 else 0)
            if not chosen_name or (mast or 0) > (chosen_mastery or -1):
                chosen_name = display
                chosen_mastery = mast

    return chosen_name, chosen_mastery, found


def normalize_race_and_stage(
    race_raw: Any,
    stage_raw: Any = '',
    *,
    tools: Optional[Dict[str, Any]] = None,
    race_evolved: Optional[bool] = None,
) -> Tuple[str, str]:
    """Separa nome base da raça e estágio normalizado (V1, V2, V3, V4 ou '')."""
    race_text = str(race_raw or '').strip()
    embedded_stage = ''
    if race_text:
        m = re.search(r'(?:\s*\(\s*|\s+)(v[1-4])\)?$', race_text, flags=re.IGNORECASE)
        if m:
            embedded_stage = m.group(1).upper()
            race_text = race_text[:m.start()].strip()

    explicit_stage = ''
    if isinstance(stage_raw, (int, float)) and not isinstance(stage_raw, bool):
        n = int(round(float(stage_raw)))
        if 1 <= n <= 4:
            explicit_stage = f'V{n}'
    elif isinstance(stage_raw, str) and stage_raw.strip():
        m2 = re.search(r'v([1-4])', stage_raw.strip(), flags=re.IGNORECASE)
        if m2:
            explicit_stage = f'V{m2.group(1)}'
        elif stage_raw.strip() in ('1', '2', '3', '4'):
            explicit_stage = f'V{stage_raw.strip()}'

    tool_stage = ''
    for tname in (tools or {}).keys():
        low = str(tname).strip().lower()
        if low == 'awakening':
            tool_stage = 'V4'
            break
        if low in V3_SKILL_NAMES:
            tool_stage = 'V3'

    evolved_stage = 'V2' if race_evolved is True else ''

    candidates = [s for s in (embedded_stage, explicit_stage, tool_stage, evolved_stage) if s in _RACE_STAGE_RANK]
    best_stage = max(candidates, key=lambda s: _RACE_STAGE_RANK[s]) if candidates else ''
    return race_text, best_stage


def extract_account_telemetry(
    snap: Any,
    *,
    alias: str = '',
    acfg: Optional[Dict[str, Any]] = None,
    vm_label: str = '',
    watchdog_state: str = '',
) -> Dict[str, Any]:
    """Constrói payload estruturado para o endpoint `/api/telemetry/sync` a partir de ProgressSnapshot."""
    cfg = acfg or {}
    username = (getattr(snap, 'username', '') or str(cfg.get('username') or '')).strip()
    tools = getattr(snap, 'tools', None) or {}
    tool_tooltips = getattr(snap, 'tool_tooltips', None) or {}
    inventory = getattr(snap, 'inventory', None) or {}
    inv_source = str(getattr(snap, 'inventory_source', '') or '').strip()
    recent_notifs = getattr(snap, 'recent_notifications', None) or ()

    fighting_style, fighting_mastery, fighting_styles = extract_fighting_style(tools, tool_tooltips)

    race, race_stage = normalize_race_and_stage(
        getattr(snap, 'race', ''),
        getattr(snap, 'race_stage', ''),
        tools=tools,
        race_evolved=getattr(snap, 'race_evolved', None),
    )

    devil_fruit_raw = str(getattr(snap, 'devil_fruit', '') or '').strip()
    devil_fruit = _norm_fruit_display(devil_fruit_raw)

    mythical_fruits: Dict[str, Dict[str, Any]] = {}
    mythical_items: Dict[str, Dict[str, Any]] = {}
    legendary_items: Dict[str, Dict[str, Any]] = {}

    # 1. Inventário (storage / gc_cache): apenas frutas físicas e equipamentos reais (espadas, armas, acessórios)
    if getattr(snap, 'inventory_ok', False):
        for bucket, bucket_items in inventory.items():
            if not isinstance(bucket_items, dict):
                continue
            if bucket not in ('fruits', 'swords', 'guns', 'wear'):
                continue
            if _is_polluted_gc_fruits(inv_source, bucket, bucket_items):
                continue
            for iname, metrics in bucket_items.items():
                if not isinstance(metrics, dict):
                    continue
                if discord_webhook.is_wardrobe_or_cosmetic(iname, bucket=bucket):
                    continue
                rarity = metrics.get('rarity')
                tier = discord_webhook.classify_item_tier(iname, bucket=bucket, rarity_num=rarity)
                if not tier:
                    continue
                cnt = _safe_int(metrics.get('count')) or 1
                mast = _safe_int(metrics.get('mastery'))
                rar_i = _safe_int(rarity)
                src = f'inventory:{inv_source}' if inv_source else 'inventory'
                if tier == 'mythical':
                    if bucket == 'fruits':
                        _merge_entry(
                            mythical_fruits,
                            _norm_fruit_display(iname),
                            count=cnt,
                            rarity=rar_i,
                            category='fruit',
                            source=src,
                        )
                    elif bucket in _REAL_GEAR_BUCKETS:
                        _merge_entry(
                            mythical_items,
                            iname,
                            count=cnt,
                            mastery=mast,
                            rarity=rar_i,
                            category=bucket,
                            source=src,
                        )
                elif tier == 'legendary':
                    disp = _norm_fruit_display(iname) if bucket == 'fruits' else iname
                    _merge_entry(
                        legendary_items,
                        disp,
                        count=cnt,
                        mastery=mast,
                        rarity=rar_i,
                        category=bucket,
                        source=src,
                    )

    # 2. Tools equipadas / Backpack (espadas, armas, acessórios e frutas físicas soltas; ignora fruta comida/equipada e cosméticos)
    for tname, tvals in tools.items():
        if not isinstance(tvals, dict):
            continue
        tip = str(tool_tooltips.get(tname) or '').strip()
        tip_low = tip.lower()
        if discord_webhook.is_wardrobe_or_cosmetic(tname, category=tip_low):
            continue

        tname_low = tname.strip().lower()
        mast = _safe_int(tvals.get('Level'))
        rarity = tvals.get('Rarity')
        rar_i = _safe_int(rarity)

        # Fruta física na mochila tem sufixo " Fruit" e não possui maestria (Level);
        # ferramenta de fruta comida/equipada ("Dough-Dough" com Level/Tooltip "Blox Fruit") não entra em frutas físicas.
        is_physical_fruit_tool = tname_low.endswith(' fruit') and mast is None
        is_equipped_fruit_tool = (
            'fruit' in tip_low
            and not is_physical_fruit_tool
        ) or (
            devil_fruit
            and _norm_fruit_display(tname).lower() == devil_fruit.lower()
            and not is_physical_fruit_tool
        )
        if is_equipped_fruit_tool:
            continue

        if is_physical_fruit_tool:
            tier = discord_webhook.classify_item_tier(tname, bucket='fruits', rarity_num=rarity)
            if tier == 'mythical':
                _merge_entry(
                    mythical_fruits,
                    _norm_fruit_display(tname),
                    count=1,
                    rarity=rar_i,
                    category='fruit',
                    source='tools',
                )
            elif tier == 'legendary':
                _merge_entry(
                    legendary_items,
                    _norm_fruit_display(tname),
                    count=1,
                    rarity=rar_i,
                    category='fruit',
                    source='tools',
                )
            continue

        # Apenas equipamentos reais (espada, arma, acessório)
        is_real_gear = (
            tip_low in _REAL_GEAR_TOOLTIPS
            or tname_low in discord_webhook.MYTHICAL_EQUIPMENT
            or tname_low in discord_webhook.LEGENDARY_ITEMS
        )
        if not is_real_gear or tname_low in discord_webhook.MYTHICAL_MATERIALS:
            continue

        gear_bucket = 'swords' if tip_low == 'sword' else ('guns' if tip_low == 'gun' else ('wear' if tip_low in ('wear', 'accessory') else ''))
        tier = discord_webhook.classify_item_tier(tname, bucket=gear_bucket, rarity_num=rarity)
        if tier == 'mythical':
            _merge_entry(
                mythical_items,
                tname,
                count=1,
                mastery=mast,
                rarity=rar_i,
                category=tip_low or gear_bucket or 'sword',
                source='tools',
            )
        elif tier == 'legendary':
            _merge_entry(
                legendary_items,
                tname,
                count=1,
                mastery=mast,
                rarity=rar_i,
                category=tip_low or gear_bucket or 'tool',
                source='tools',
            )

    # 3. Notificações recentes de loot no jogo (frutas físicas armazenadas e equipamentos míticos reais)
    for pair in recent_notifs:
        ntext = pair[1] if isinstance(pair, (tuple, list)) and len(pair) >= 2 else str(pair)
        hit = discord_webhook.detect_loot_in_notification(ntext)
        if not hit:
            continue
        tier, item_name = hit
        if discord_webhook.is_wardrobe_or_cosmetic(item_name):
            continue
        is_fruit = item_name.lower().endswith(' fruit')
        disp = _norm_fruit_display(item_name) if is_fruit else item_name
        if tier == 'mythical':
            if is_fruit:
                _merge_entry(mythical_fruits, disp, count=1, category='fruit', source='notification')
            elif disp.lower() in discord_webhook.MYTHICAL_EQUIPMENT:
                cat = (
                    'swords' if disp.lower() in discord_webhook.MYTHICAL_SWORDS
                    else ('guns' if disp.lower() in discord_webhook.MYTHICAL_GUNS else 'wear')
                )
                _merge_entry(mythical_items, disp, count=1, category=cat, source='notification')
        elif tier == 'legendary':
            _merge_entry(legendary_items, disp, count=1, category='fruit' if is_fruit else 'item', source='notification')

    leaderstats = getattr(snap, 'leaderstats_numeric', None) or {}
    bounty = _safe_int(leaderstats.get('Bounty/Honor'))
    place_id = str(getattr(snap, 'place_id', '') or '')
    sea = discord_webhook._sea_label(place_id) if place_id else ''

    return {
        'username': username,
        'user_id': _safe_int(getattr(snap, 'user_id', None)),
        'vm_label': vm_label or str(cfg.get('pad_code') or ''),
        'watchdog_alias': alias,
        'watchdog_state': watchdog_state,
        'level': _safe_int(getattr(snap, 'level', None)),
        'race': race,
        'race_stage': race_stage,
        'fighting_style': fighting_style,
        'fighting_style_mastery': fighting_mastery,
        'fighting_styles': fighting_styles,
        'devil_fruit': devil_fruit,
        'sea': sea,
        'beli': _safe_int(getattr(snap, 'beli', None)),
        'fragments': _safe_int(getattr(snap, 'fragments', None)),
        'bounty': bounty,
        'mythical_fruits': mythical_fruits,
        'mythical_items': mythical_items,
        'legendary_items': legendary_items,
        'inventory_source': inv_source,
    }


@dataclass(frozen=True)
class PanelSyncConfig:
    enabled: bool = False
    url: str = ''
    token: str = ''
    token_file: str = 'data/sync_token.txt'
    vm_label: str = ''
    interval_seconds: float = 30.0
    timeout_seconds: float = 8.0

    @classmethod
    def from_config(cls, raw: Dict[str, Any], *, root: Path) -> 'PanelSyncConfig':
        value = raw.get('panel_sync', {})
        if not isinstance(value, dict):
            return cls(enabled=False)
        fields = set(cls.__dataclass_fields__)
        filtered = {k: v for k, v in value.items() if k in fields}
        cfg = cls(**filtered)
        url = (cfg.url or '').strip()
        token = (cfg.token or '').strip()
        if not token and cfg.token_file:
            p = Path(cfg.token_file)
            if not p.is_absolute():
                p = root / p
            if p.is_file():
                try:
                    lines = p.read_text(encoding='utf-8').strip().splitlines()
                    if lines:
                        token = lines[0].strip()
                except OSError:
                    token = ''
        if not cfg.enabled or not (url.startswith('http://') or url.startswith('https://')) or not token:
            return cls(**{**filtered, 'enabled': False, 'url': url, 'token': ''})
        return cls(**{**filtered, 'url': url, 'token': token})


def _post_sync_payload(url: str, token: str, payload: Dict[str, Any], timeout: float = 8.0) -> int:
    code, _body = _post_sync_payload_json(url, token, payload, timeout=timeout)
    return code


def _post_sync_payload_json(url: str, token: str, payload: Dict[str, Any], timeout: float = 8.0) -> Tuple[int, Dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        url,
        data=body,
        method='POST',
        headers={
            'Content-Type': 'application/json',
            'X-Sync-Token': token,
            'User-Agent': 'CloudBlueWatchdogPanelSync/1.0',
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode('utf-8', errors='replace')
        parsed = {}
        if raw.strip():
            try:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    parsed = loaded
            except ValueError:
                parsed = {}
        return int(resp.status), parsed


class PanelSyncClient:
    """Enfileira e envia atualizações de telemetria para o Painel de Contas sem bloquear o watchdog."""

    def __init__(
        self,
        cfg: PanelSyncConfig,
        *,
        sender_fn: Optional[Callable[[str, str, Dict[str, Any]], int]] = None,
        log_fn: Optional[Callable[[str], None]] = None,
        sync_mode: bool = False,
    ):
        self.cfg = cfg
        self._custom_sender = sender_fn is not None
        self._sender = sender_fn or (lambda u, t, p: _post_sync_payload_json(u, t, p, timeout=cfg.timeout_seconds))
        self._log = log_fn or (lambda _m: None)
        self._sync_mode = sync_mode
        self._q: 'queue.Queue[Optional[Dict[str, Any]]]' = queue.Queue(maxsize=32)
        self._last_sent_mono: Dict[str, float] = {}
        self._last_fp: Dict[str, Tuple[Any, ...]] = {}
        self._consecutive_errors = 0
        self._next_retry_mono = 0.0
        self.last_server_auto_rotate: Optional[Dict[str, Any]] = None
        self._worker: Optional[threading.Thread] = None
        if self.enabled and not sync_mode:
            self._worker = threading.Thread(target=self._run, name='panel-sync', daemon=True)
            self._worker.start()

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.enabled and self.cfg.url and self.cfg.token)

    def _run(self) -> None:
        while True:
            payload = self._q.get()
            try:
                if payload is None:
                    return
                now = time.monotonic()
                if now < self._next_retry_mono:
                    continue
                res = self._sender(self.cfg.url, self.cfg.token, payload)
                if isinstance(res, tuple) and len(res) >= 2 and isinstance(res[1], dict):
                    ar = res[1].get('auto_rotate')
                    if isinstance(ar, dict):
                        self.last_server_auto_rotate = dict(ar)
                elif isinstance(res, dict):
                    ar = res.get('auto_rotate')
                    if isinstance(ar, dict):
                        self.last_server_auto_rotate = dict(ar)
                if self._consecutive_errors > 0:
                    self._log('Sincronização com o Painel de Contas restabelecida.')
                self._consecutive_errors = 0
                self._next_retry_mono = 0.0
            except Exception as err:
                self._consecutive_errors += 1
                backoff = min(60.0, 5.0 * (2 ** min(self._consecutive_errors - 1, 4)))
                self._next_retry_mono = time.monotonic() + backoff
                if self._consecutive_errors in (1, 3, 10) or (self._consecutive_errors % 20 == 0):
                    self._log(f'Painel offline/erro no sync ({err}); tentando novamente em {int(backoff)}s')
            finally:
                self._q.task_done()

    @staticmethod
    def _fingerprint(payload: Dict[str, Any]) -> Tuple[Any, ...]:
        return (
            payload.get('level'),
            payload.get('race'),
            payload.get('race_stage'),
            payload.get('fighting_style'),
            payload.get('fighting_style_mastery'),
            payload.get('devil_fruit'),
            payload.get('sea'),
            payload.get('watchdog_state'),
            tuple(sorted((payload.get('mythical_fruits') or {}).keys())),
            tuple(sorted((payload.get('mythical_items') or {}).keys())),
        )

    def enqueue_payload(self, payload: Dict[str, Any], *, now_mono: Optional[float] = None, force: bool = False) -> bool:
        if not self.enabled:
            return False
        uname = str(payload.get('username') or '').strip().lower()
        if not uname:
            return False
        now = time.monotonic() if now_mono is None else now_mono
        fp = self._fingerprint(payload)
        prev_fp = self._last_fp.get(uname)
        last_at = self._last_sent_mono.get(uname, -1e9)
        interval = max(5.0, float(self.cfg.interval_seconds))
        changed = fp != prev_fp

        if not force:
            if changed:
                if (now - last_at) < 3.0 and prev_fp is not None:
                    return False
            elif (now - last_at) < interval:
                return False

        self._last_fp[uname] = fp
        self._last_sent_mono[uname] = now

        if self._sync_mode:
            try:
                res = self._sender(self.cfg.url, self.cfg.token, payload)
                if isinstance(res, tuple) and len(res) >= 2 and isinstance(res[1], dict):
                    ar = res[1].get('auto_rotate')
                    if isinstance(ar, dict):
                        self.last_server_auto_rotate = dict(ar)
                return True
            except Exception as err:
                self._log(f'Erro ao sincronizar com o painel: {err}')
                return False

        try:
            self._q.put_nowait(payload)
            return True
        except queue.Full:
            # Descarta o item mais antigo para priorizar o snapshot mais recente
            try:
                self._q.get_nowait()
                self._q.task_done()
            except queue.Empty:
                pass
            try:
                self._q.put_nowait(payload)
                return True
            except queue.Full:
                return False

    def sync_snapshot(
        self,
        snap: Any,
        *,
        alias: str = '',
        acfg: Optional[Dict[str, Any]] = None,
        watchdog_state: str = '',
        now_mono: Optional[float] = None,
        force: bool = False,
    ) -> bool:
        if not self.enabled or snap is None:
            return False
        payload = extract_account_telemetry(
            snap,
            alias=alias,
            acfg=acfg,
            vm_label=self.cfg.vm_label,
            watchdog_state=watchdog_state,
        )
        return self.enqueue_payload(payload, now_mono=now_mono, force=force)

    def flush(self, timeout: float = 4.0) -> None:
        if not self.enabled or self._sync_mode:
            return
        deadline = time.monotonic() + timeout
        while (not self._q.empty() or self._q.unfinished_tasks > 0) and time.monotonic() < deadline:
            time.sleep(0.1)

    def stop(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            try:
                self._q.put_nowait(None)
            except queue.Full:
                pass
            self._worker.join(timeout=2.0)


def derive_mac_base_url(panel_sync_url: str, *, explicit_base_url: str = '') -> str:
    """Extrai `scheme://host:port` da URL de sync do painel (ou usa override explícito)."""
    raw = (explicit_base_url or '').strip()
    if raw:
        return raw.rstrip('/')
    sync_raw = (panel_sync_url or '').strip()
    if not sync_raw:
        return ''
    parsed = urllib.parse.urlparse(sync_raw)
    if not parsed.scheme or not parsed.netloc:
        return ''
    return f'{parsed.scheme}://{parsed.netloc}'


def _http_json(
    url: str,
    *,
    token: str,
    method: str = 'GET',
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8') if payload is not None else None
    headers: Dict[str, str] = {
        'X-Sync-Token': token,
        'Accept': 'application/json',
    }
    if data is not None:
        headers['Content-Type'] = 'application/json; charset=utf-8'
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
            return int(resp.status), (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as err:
        raw = err.read().decode('utf-8', errors='replace')
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            parsed = {'ok': False, 'error': raw or str(err)}
        return int(err.code), parsed


def request_mac_handoff(
    base_url: str,
    token: str,
    *,
    username: str,
    alias: str,
    vm_label: str,
    blox_fruits_url: str,
    reason: str = '',
    cookie: str = '',
    timeout_seconds: float = 360.0,
    poll_interval_seconds: float = 2.0,
    notify_fn: Optional[Callable[[str], None]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Solicita ao servidor do Mac a abertura do Roblox com Press and Hold automático e aguarda conclusão."""
    clean_base = (base_url or '').strip().rstrip('/')
    if not clean_base or not token:
        return {'status': 'unavailable', 'error_code': 'not_configured', 'error': 'URL ou token do Mac ausente'}

    req_url = f'{clean_base}/api/mac_challenge/request'
    req_payload: Dict[str, Any] = {
        'username': username,
        'alias': alias,
        'vm_label': vm_label,
        'blox_fruits_url': blox_fruits_url,
        'reason': reason,
        'manual_challenge': False,
    }
    if cookie:
        req_payload['cookie'] = cookie
    try:
        code, body = _http_json(
            req_url,
            token=token,
            method='POST',
            payload=req_payload,
            timeout=15.0,
        )
    except Exception as err:
        return {'status': 'unavailable', 'error_code': 'network_error', 'error': str(err)}

    if code >= 400 or not body.get('ok'):
        error_code = str(body.get('error_code') or f'http_{code}')
        status = 'unavailable' if error_code in ('missing_cookie', 'invalid_username', 'not_configured') else 'failed'
        return {
            'status': status,
            'error_code': error_code,
            'error': str(body.get('error') or f'HTTP {code}'),
        }

    job = body.get('job') or {}
    job_id = str(job.get('job_id') or '').strip()
    if not job_id:
        return {'status': 'failed', 'error_code': 'missing_job_id', 'error': 'Servidor não retornou job_id'}

    if notify_fn is not None:
        notify_fn(f'Job {job_id} enviado para o Roblox do Mac ({username}); aguardando conclusão...')

    status_url = f'{clean_base}/api/mac_challenge/status?job_id={urllib.parse.quote(job_id)}'
    deadline = time.monotonic() + max(30.0, float(timeout_seconds))
    last_state = str(job.get('status') or 'queued')
    consecutive_net_errors = 0

    while time.monotonic() < deadline:
        sleep_fn(max(0.5, float(poll_interval_seconds)))
        try:
            scode, sbody = _http_json(status_url, token=token, method='GET', timeout=15.0)
            consecutive_net_errors = 0
        except Exception as err:
            consecutive_net_errors += 1
            if consecutive_net_errors >= 5:
                return {
                    'status': 'unavailable',
                    'job_id': job_id,
                    'error_code': 'poll_network_error',
                    'error': str(err),
                }
            continue

        if scode >= 400 or not sbody.get('ok'):
            return {
                'status': 'failed',
                'job_id': job_id,
                'error_code': f'status_http_{scode}',
                'error': str(sbody.get('error') or f'HTTP {scode}'),
            }

        cur_job = sbody.get('job') or {}
        cur_state = str(cur_job.get('status') or '')
        if cur_state != last_state and notify_fn is not None:
            notify_fn(f'Job {job_id} no Mac: {cur_state}')
            last_state = cur_state

        if cur_state == 'completed':
            return {
                'status': 'completed',
                'job_id': job_id,
                'job': cur_job,
            }
        if cur_state == 'failed':
            return {
                'status': 'failed',
                'job_id': job_id,
                'error_code': str(cur_job.get('error_code') or 'mac_failed'),
                'error': str(cur_job.get('error') or 'Falha no Roblox do Mac'),
                'job': cur_job,
            }

    return {
        'status': 'failed',
        'job_id': job_id,
        'error_code': 'mac_poll_timeout',
        'error': f'Timeout aguardando Roblox do Mac ({timeout_seconds:.0f}s)',
    }


def pull_cookie_from_panel(
    base_url: str,
    token: str,
    *,
    vm_label: str = '',
    username: str = '',
    timeout_seconds: float = 15.0,
) -> Dict[str, Any]:
    """Solicita ao Painel VSPhone uma conta livre do estoque (ou username específico) com cookie."""
    clean_base = (base_url or '').strip().rstrip('/')
    if not clean_base or not token:
        raise ValueError('URL ou token do painel ausente (configure em monitor_termux.json / data/sync_token.txt).')
    url = f'{clean_base}/api/accounts/pull-cookie'
    payload: Dict[str, Any] = {'vm_label': (vm_label or '').strip()}
    if username and username.strip():
        payload['username'] = username.strip()
    code, body = _http_json(url, token=token, method='POST', payload=payload, timeout=timeout_seconds)
    if code >= 400 or not body.get('ok'):
        raise RuntimeError(str(body.get('error') or f'Erro HTTP {code} ao puxar conta do painel'))
    acc = body.get('account') or {}
    if not acc.get('cookies'):
        raise RuntimeError('Painel retornou conta sem cookie .ROBLOSECURITY.')
    return acc


def rotate_finished_on_panel(
    base_url: str,
    token: str,
    *,
    username: str,
    vm_label: str = '',
    level: Optional[int] = None,
    fighting_style: str = '',
    fighting_style_mastery: Optional[int] = None,
    fighting_styles: Optional[Dict[str, Any]] = None,
    pull_next: bool = True,
    timeout_seconds: float = 15.0,
) -> Dict[str, Any]:
    """Marca conta finalizada como `pronta` no painel e puxa atomicamente o próximo clone livre do estoque."""
    clean_base = (base_url or '').strip().rstrip('/')
    if not clean_base or not token:
        raise ValueError('URL ou token do painel ausente.')
    url = f'{clean_base}/api/accounts/rotate-finished'
    payload: Dict[str, Any] = {
        'username': (username or '').strip(),
        'vm_label': (vm_label or '').strip(),
        'pull_next': bool(pull_next),
    }
    if level is not None:
        payload['level'] = int(level)
    if fighting_style:
        payload['fighting_style'] = fighting_style
    if fighting_style_mastery is not None:
        payload['fighting_style_mastery'] = int(fighting_style_mastery)
    if isinstance(fighting_styles, dict) and fighting_styles:
        payload['fighting_styles'] = fighting_styles
    code, body = _http_json(url, token=token, method='POST', payload=payload, timeout=timeout_seconds)
    if code >= 400 or not body.get('ok'):
        raise RuntimeError(str(body.get('error') or f'Erro HTTP {code} ao finalizar/rotacionar conta no painel'))
    return body


def mark_pulled_invalid_on_panel(
    base_url: str,
    token: str,
    *,
    username: str,
    health_status: str = 'cookie_invalido',
    detail: str = '',
    timeout_seconds: float = 10.0,
) -> Dict[str, Any]:
    """Notifica o painel que um clone recém-puxado tem cookie inválido/moderado para liberar a fila."""
    clean_base = (base_url or '').strip().rstrip('/')
    if not clean_base or not token:
        raise ValueError('URL ou token do painel ausente.')
    url = f'{clean_base}/api/accounts/mark-pull-invalid'
    payload = {
        'username': (username or '').strip(),
        'health_status': (health_status or 'cookie_invalido').strip(),
        'detail': (detail or '').strip(),
    }
    code, body = _http_json(url, token=token, method='POST', payload=payload, timeout=timeout_seconds)
    if code >= 400 or not body.get('ok'):
        raise RuntimeError(str(body.get('error') or f'Erro HTTP {code} ao marcar cookie inválido'))
    return body


def fetch_auto_rotate_config(
    base_url: str,
    token: str,
    *,
    timeout_seconds: float = 8.0,
) -> Optional[Dict[str, Any]]:
    clean_base = (base_url or '').strip().rstrip('/')
    if not clean_base or not token:
        return None
    url = f'{clean_base}/api/auto-rotate/config'
    code, body = _http_json(url, token=token, method='GET', timeout=timeout_seconds)
    if code >= 400 or not body.get('ok'):
        return None
    cfg = body.get('config')
    return dict(cfg) if isinstance(cfg, dict) else None

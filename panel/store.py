"""Armazenamento SQLite independente para o Painel VSPhone (credenciais + telemetria automática).

Pure Python 3.9+ stdlib (sqlite3 + json + threading).
- Credenciais (password, email, email_password, cookies) só são alteradas via CRUD local ou inbox .txt.
- Sync do watchdog atualiza apenas atributos de gameplay (level, raça, estilo de luta,
  frutas/itens míticos, beli, fragmentos, etc.) com merge cumulativo anti-flicker.
- Suporta status `estoque` para clones recém-importados e alocação atômica para VMs (`pull_account_for_vm`).
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

TZ = ZoneInfo('America/Sao_Paulo')

VALID_STATUSES = ('estoque', 'upando', 'pronta', 'anunciada', 'vendida')
VALID_RACE_STAGES = ('V1', 'V2', 'V3', 'V4')
_RACE_STAGE_RANK: Dict[str, int] = {'V1': 1, 'V2': 2, 'V3': 3, 'V4': 4}

_WARDROBE_CATEGORY_TOKENS = (
    'wardrobe', 'skin', 'cosmetic', 'chromatic', 'aura', 'haki',
    'emote', 'title', 'boat', 'outfit', 'vanity', 'clothing',
    'avatar', 'decal', 'banner', 'trail', 'effect', 'scroll',
    'enchant', 'recipe', 'potion', 'consumable', 'gamepass',
    'bundle', 'crate', 'box', 'color', 'colour',
)

_WARDROBE_EXACT_NAMES = frozenset({
    'pure red', 'snow white', 'winter sky', 'rainbow savior',
    'summer sky', 'orange soda', 'yellow sunshine', 'green lizard',
    'blue jeans', 'plump purple', 'hot pink', 'fiery rose',
    'absolute zero', 'heat wave', 'slimy green', 'bright yellow',
    'pink pig', 'red head', 'light pink', 'pure gold',
    'crimson kitsune', 'galaxy empyrean kitsune', 'galaxy empyrean',
    'ember dragon', 'eclipse', 'parrot eagle',
    'arcsteel magnet', 'runic fiend',
})

_WARDROBE_NAME_PATTERNS = (
    ' skin', 'skin ', 'wardrobe', 'chromatic', 'aura color',
    'haki color', 'boat skin', 'cosmetic',
)

_NON_GEAR_CATEGORIES = frozenset({
    'material', 'materials', 'other', 'fruit', 'fruits',
    'wardrobe', 'skin', 'skins', 'cosmetic', 'cosmetics',
    'chromatic', 'aura', 'haki', 'boat', 'emote', 'title',
    'outfit', 'vanity', 'clothing', 'avatar',
})

_KNOWN_MATERIAL_NAMES = frozenset({
    'nightmare catcher', 'mirror fractal', 'leviathan heart', 'dragon egg',
    'dark fragment', 'volt capsule', 'bones', 'ectoplasm', 'alucard fragment',
    'demonic wisp', 'conjured cocoa', 'dragon scale', 'mini tusk', 'mystic droplet',
    'radioactive material', 'vampire fang', 'meteorite', 'magma ore', 'scrap metal',
    'leather', 'angel wings', 'fish tail', 'gunpowder', "fool's gold", 'shark tooth',
    'terror eyes', 'mutant tooth', 'electric wings', 'leviathan scale', 'blazing ember',
    'dinosaur bones', 'heart of leviathan',
})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
    password TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    email_password TEXT NOT NULL DEFAULT '',
    cookies TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'upando',
    vm_label TEXT NOT NULL DEFAULT '',
    watchdog_alias TEXT NOT NULL DEFAULT '',
    roblox_user_id INTEGER,
    notes TEXT NOT NULL DEFAULT '',

    level INTEGER,
    race TEXT NOT NULL DEFAULT '',
    race_stage TEXT NOT NULL DEFAULT '',
    fighting_style TEXT NOT NULL DEFAULT '',
    fighting_style_mastery INTEGER,
    fighting_styles_json TEXT NOT NULL DEFAULT '{}',
    devil_fruit TEXT NOT NULL DEFAULT '',
    sea TEXT NOT NULL DEFAULT '',
    beli INTEGER,
    fragments INTEGER,
    bounty INTEGER,

    mythical_fruits_json TEXT NOT NULL DEFAULT '{}',
    mythical_items_json TEXT NOT NULL DEFAULT '{}',
    legendary_items_json TEXT NOT NULL DEFAULT '{}',

    watchdog_state TEXT NOT NULL DEFAULT '',
    inventory_source TEXT NOT NULL DEFAULT '',
    last_sync_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status);
CREATE INDEX IF NOT EXISTS idx_accounts_level ON accounts(level);
CREATE INDEX IF NOT EXISTS idx_accounts_last_sync ON accounts(last_sync_at);
CREATE INDEX IF NOT EXISTS idx_accounts_vm_label ON accounts(vm_label);
"""


def _now_iso() -> str:
    return dt.datetime.now(TZ).isoformat(timespec='seconds')


def _safe_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float('inf'), float('-inf')):
        return None
    return int(round(num))


def _clean_str(value: Any, max_len: int = 256) -> str:
    if value is None:
        return ''
    return str(value).strip()[:max_len]


def _clean_secret(value: Any, max_len: int = 8192) -> str:
    if value is None:
        return ''
    return str(value).strip('\r\n')[:max_len]


def _parse_json_dict(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                return loaded
        except ValueError:
            pass
    return {}


def normalize_race_stage(raw_stage: Any) -> str:
    if raw_stage is None or isinstance(raw_stage, bool):
        return ''
    if isinstance(raw_stage, (int, float)):
        n = int(round(float(raw_stage)))
        return f'V{n}' if 1 <= n <= 4 else ''
    s = str(raw_stage).strip().upper()
    if s in _RACE_STAGE_RANK:
        return s
    m = re.search(r'V([1-4])', s)
    if m:
        return f'V{m.group(1)}'
    if s in ('1', '2', '3', '4'):
        return f'V{s}'
    return ''


def normalize_race_and_stage(race_raw: Any, stage_raw: Any = '') -> Tuple[str, str]:
    race_text = _clean_str(race_raw, 64)
    embedded_stage = ''
    if race_text:
        m = re.search(r'(?:\s*\(\s*|\s+)(v[1-4])\)?$', race_text, flags=re.IGNORECASE)
        if m:
            embedded_stage = m.group(1).upper()
            race_text = race_text[:m.start()].strip()
    explicit_stage = normalize_race_stage(stage_raw)
    return race_text, (explicit_stage or embedded_stage)


def is_wardrobe_or_cosmetic_item(name: str, category: str = '') -> bool:
    cat_low = (category or '').strip().lower()
    if cat_low and any(tok in cat_low for tok in _WARDROBE_CATEGORY_TOKENS):
        return True
    name_low = re.sub(r'\s+', ' ', (name or '').strip().lower())
    if not name_low:
        return True
    if name_low in _WARDROBE_EXACT_NAMES:
        return True
    if any(pat in name_low for pat in _WARDROBE_NAME_PATTERNS):
        return True
    return False


def _clean_item_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    cnt = _safe_int(entry.get('count'))
    res: Dict[str, Any] = {'count': max(1, cnt) if cnt is not None else 1}
    mastery = _safe_int(entry.get('mastery'))
    if mastery is not None and mastery >= 0:
        res['mastery'] = mastery
    rarity = _safe_int(entry.get('rarity'))
    if rarity is not None and rarity >= 0:
        res['rarity'] = rarity
    cat = _clean_str(entry.get('category'), 32)
    if cat:
        res['category'] = cat
    sources = entry.get('sources')
    if isinstance(sources, list):
        clean_src = sorted({_clean_str(s, 32) for s in sources if _clean_str(s, 32)})
        if clean_src:
            res['sources'] = clean_src
    elif isinstance(entry.get('source'), str) and entry['source'].strip():
        res['sources'] = [_clean_str(entry['source'], 32)]
    return res


def _normalize_item_map(raw: Any) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str) and entry.strip():
                out[entry.strip()[:96]] = {'count': 1}
            elif isinstance(entry, dict):
                name = _clean_str(entry.get('name'), 96)
                if name:
                    out[name] = _clean_item_entry(entry)
        return out
    if isinstance(raw, dict):
        for k, v in raw.items():
            name = _clean_str(k, 96)
            if not name:
                continue
            if isinstance(v, dict):
                out[name] = _clean_item_entry(v)
            else:
                cnt = _safe_int(v)
                out[name] = {'count': max(1, cnt) if cnt is not None else 1}
    return out


def filter_mythical_fruits(raw: Any) -> Dict[str, Dict[str, Any]]:
    normalized = _normalize_item_map(raw)
    out: Dict[str, Dict[str, Any]] = {}
    for name, info in normalized.items():
        cat = str(info.get('category') or '').strip().lower()
        if is_wardrobe_or_cosmetic_item(name, cat):
            continue
        sources = [str(s).strip().lower() for s in (info.get('sources') or []) if str(s).strip()]
        if sources and set(sources) == {'equipped'}:
            continue
        out[name] = info
    return out


def filter_mythical_items(raw: Any) -> Dict[str, Dict[str, Any]]:
    normalized = _normalize_item_map(raw)
    out: Dict[str, Dict[str, Any]] = {}
    for name, info in normalized.items():
        cat = str(info.get('category') or '').strip().lower()
        if is_wardrobe_or_cosmetic_item(name, cat):
            continue
        if cat in _NON_GEAR_CATEGORIES:
            continue
        name_low = re.sub(r'\s+', ' ', name.strip().lower())
        if name_low in _KNOWN_MATERIAL_NAMES:
            continue
        out[name] = info
    return out


def merge_item_maps(
    existing: Dict[str, Dict[str, Any]],
    incoming: Dict[str, Dict[str, Any]],
    *,
    replace_exact: bool = False,
) -> Dict[str, Dict[str, Any]]:
    if replace_exact:
        return _normalize_item_map(incoming)
    merged = _normalize_item_map(existing)
    inc = _normalize_item_map(incoming)
    lower_to_key = {k.lower(): k for k in merged}
    for name, info in inc.items():
        low = name.lower()
        target_key = lower_to_key.get(low, name)
        if target_key not in merged:
            merged[target_key] = dict(info)
            lower_to_key[low] = target_key
            continue
        cur = dict(merged[target_key])
        cur['count'] = max(int(cur.get('count', 1)), int(info.get('count', 1)))
        if 'mastery' in info:
            cur['mastery'] = max(int(cur.get('mastery', 0)), int(info['mastery']))
        if 'rarity' in info:
            cur['rarity'] = max(int(cur.get('rarity', 0)), int(info['rarity']))
        if info.get('category') and not cur.get('category'):
            cur['category'] = info['category']
        srcs = set(cur.get('sources') or []) | set(info.get('sources') or [])
        if srcs:
            cur['sources'] = sorted(srcs)
        merged[target_key] = cur
    return merged


def merge_fighting_styles(
    existing: Dict[str, Any],
    incoming: Dict[str, Any],
    *,
    current_style: str = '',
    current_mastery: Optional[int] = None,
) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for src in (existing, incoming):
        if not isinstance(src, dict):
            continue
        for k, v in src.items():
            name = _clean_str(k, 64)
            if not name:
                continue
            mast = _safe_int(v)
            val = max(0, mast) if mast is not None else 0
            out[name] = max(out.get(name, 0), val)
    if current_style:
        mast = max(0, current_mastery) if current_mastery is not None else 0
        out[current_style] = max(out.get(current_style, 0), mast)
    return out


class AccountStore:
    """Repositório SQLite thread-safe com permissões restritas (0600)."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.db_path.parent, 0o700)
        except OSError:
            pass
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('PRAGMA busy_timeout = 10000')
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA_SQL)
                cols = {r['name'] for r in conn.execute('PRAGMA table_info(accounts)').fetchall()}
                if 'race_stage' not in cols:
                    conn.execute("ALTER TABLE accounts ADD COLUMN race_stage TEXT NOT NULL DEFAULT ''")
                self._migrate_existing_rows(conn)
                conn.commit()
            finally:
                conn.close()
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass

    @staticmethod
    def _migrate_existing_rows(conn: sqlite3.Connection) -> None:
        """Normaliza `race`/`race_stage` legados e limpa itens cosméticos/materiais já gravados."""
        rows = conn.execute(
            'SELECT id, race, race_stage, mythical_fruits_json, mythical_items_json FROM accounts'
        ).fetchall()
        for r in rows:
            norm_race, norm_stage = normalize_race_and_stage(r['race'], r['race_stage'])
            raw_mf = _parse_json_dict(r['mythical_fruits_json'])
            raw_mi = _parse_json_dict(r['mythical_items_json'])
            clean_mf = filter_mythical_fruits(raw_mf)
            clean_mi = filter_mythical_items(raw_mi)
            clean_mf_json = json.dumps(clean_mf, ensure_ascii=False)
            clean_mi_json = json.dumps(clean_mi, ensure_ascii=False)
            if (
                norm_race != (r['race'] or '')
                or norm_stage != (r['race_stage'] or '')
                or clean_mf != _normalize_item_map(raw_mf)
                or clean_mi != _normalize_item_map(raw_mi)
            ):
                conn.execute(
                    """
                    UPDATE accounts
                    SET race = ?, race_stage = ?, mythical_fruits_json = ?, mythical_items_json = ?
                    WHERE id = ?
                    """,
                    (norm_race, norm_stage, clean_mf_json, clean_mi_json, int(r['id'])),
                )

    @staticmethod
    def _row_to_dict(row: sqlite3.Row, *, include_secrets: bool = True) -> Dict[str, Any]:
        myth_fruits = filter_mythical_fruits(_parse_json_dict(row['mythical_fruits_json']))
        myth_items = filter_mythical_items(_parse_json_dict(row['mythical_items_json']))
        leg_items = _normalize_item_map(_parse_json_dict(row['legendary_items_json']))
        styles_map = _parse_json_dict(row['fighting_styles_json'])
        race_name, race_stage = normalize_race_and_stage(row['race'], row['race_stage'])
        race_display = f'{race_name} {race_stage}'.strip() if race_name else ''

        data: Dict[str, Any] = {
            'id': row['id'],
            'username': row['username'],
            'status': row['status'],
            'vm_label': row['vm_label'],
            'watchdog_alias': row['watchdog_alias'],
            'roblox_user_id': row['roblox_user_id'],
            'notes': row['notes'],
            'level': row['level'],
            'race': race_name,
            'race_stage': race_stage,
            'race_display': race_display,
            'fighting_style': row['fighting_style'],
            'fighting_style_mastery': row['fighting_style_mastery'],
            'fighting_styles': styles_map,
            'devil_fruit': row['devil_fruit'],
            'sea': row['sea'],
            'beli': row['beli'],
            'fragments': row['fragments'],
            'bounty': row['bounty'],
            'mythical_fruits': myth_fruits,
            'mythical_items': myth_items,
            'legendary_items': leg_items,
            'mythical_count': len(myth_fruits) + len(myth_items),
            'watchdog_state': row['watchdog_state'],
            'inventory_source': row['inventory_source'],
            'last_sync_at': row['last_sync_at'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'has_password': bool(row['password']),
            'has_email': bool(row['email']),
            'has_email_password': bool(row['email_password']),
            'has_cookies': bool(row['cookies']),
        }
        if include_secrets:
            data['password'] = row['password']
            data['email'] = row['email']
            data['email_password'] = row['email_password']
            data['cookies'] = row['cookies']
        return data

    def list_accounts(
        self,
        *,
        status: Optional[str] = None,
        search: Optional[str] = None,
        only_mythical: bool = False,
        include_secrets: bool = True,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                clauses: List[str] = []
                params: List[Any] = []
                if status and status in VALID_STATUSES:
                    clauses.append('status = ?')
                    params.append(status)
                sql = 'SELECT * FROM accounts'
                if clauses:
                    sql += ' WHERE ' + ' AND '.join(clauses)
                sql += ' ORDER BY CASE WHEN last_sync_at != "" THEN 0 ELSE 1 END, last_sync_at DESC, COALESCE(level, -1) DESC, id DESC'
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()

        items = [self._row_to_dict(r, include_secrets=include_secrets) for r in rows]
        if only_mythical:
            items = [a for a in items if a['mythical_count'] > 0]
        if search:
            q = search.strip().lower()
            if q:
                filtered: List[Dict[str, Any]] = []
                for a in items:
                    haystack = ' '.join([
                        a['username'],
                        a.get('email', ''),
                        a.get('vm_label', ''),
                        a.get('watchdog_alias', ''),
                        a.get('race', ''),
                        a.get('race_stage', ''),
                        a.get('race_display', ''),
                        a.get('fighting_style', ''),
                        a.get('devil_fruit', ''),
                        a.get('notes', ''),
                        ' '.join(a.get('mythical_fruits', {}).keys()),
                        ' '.join(a.get('mythical_items', {}).keys()),
                        ' '.join(a.get('fighting_styles', {}).keys()),
                    ]).lower()
                    if q in haystack:
                        filtered.append(a)
                items = filtered
        return items

    def get_account(self, account_id: int, *, include_secrets: bool = True) -> Optional[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute('SELECT * FROM accounts WHERE id = ?', (int(account_id),)).fetchone()
            finally:
                conn.close()
        return self._row_to_dict(row, include_secrets=include_secrets) if row is not None else None

    def get_by_username(self, username: str, *, include_secrets: bool = True) -> Optional[Dict[str, Any]]:
        clean = _clean_str(username, 64)
        if not clean:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute('SELECT * FROM accounts WHERE username = ? COLLATE NOCASE', (clean,)).fetchone()
            finally:
                conn.close()
        return self._row_to_dict(row, include_secrets=include_secrets) if row is not None else None

    def create_account(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        username = _clean_str(payload.get('username'), 64)
        if not username:
            raise ValueError('Campo "username" é obrigatório')
        status = _clean_str(payload.get('status') or 'upando', 32).lower()
        if status not in VALID_STATUSES:
            raise ValueError(f'Status inválido: {status!r} (permitidos: {", ".join(VALID_STATUSES)})')

        now = _now_iso()
        race_name, race_stage = normalize_race_and_stage(payload.get('race'), payload.get('race_stage'))
        myth_fruits = filter_mythical_fruits(payload.get('mythical_fruits'))
        myth_items = filter_mythical_items(payload.get('mythical_items'))
        leg_items = _normalize_item_map(payload.get('legendary_items'))
        styles = merge_fighting_styles(
            {},
            payload.get('fighting_styles') or {},
            current_style=_clean_str(payload.get('fighting_style'), 64),
            current_mastery=_safe_int(payload.get('fighting_style_mastery')),
        )

        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO accounts (
                        username, password, email, email_password, cookies,
                        status, vm_label, watchdog_alias, roblox_user_id, notes,
                        level, race, race_stage, fighting_style, fighting_style_mastery, fighting_styles_json,
                        devil_fruit, sea, beli, fragments, bounty,
                        mythical_fruits_json, mythical_items_json, legendary_items_json,
                        watchdog_state, inventory_source, last_sync_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        username,
                        _clean_secret(payload.get('password'), 256),
                        _clean_str(payload.get('email'), 256),
                        _clean_secret(payload.get('email_password'), 256),
                        _clean_secret(payload.get('cookies'), 8192),
                        status,
                        _clean_str(payload.get('vm_label'), 64),
                        _clean_str(payload.get('watchdog_alias'), 64),
                        _safe_int(payload.get('roblox_user_id')),
                        _clean_str(payload.get('notes'), 2000),
                        _safe_int(payload.get('level')),
                        race_name,
                        race_stage,
                        _clean_str(payload.get('fighting_style'), 64),
                        _safe_int(payload.get('fighting_style_mastery')),
                        json.dumps(styles, ensure_ascii=False),
                        _clean_str(payload.get('devil_fruit'), 64),
                        _clean_str(payload.get('sea'), 32),
                        _safe_int(payload.get('beli')),
                        _safe_int(payload.get('fragments')),
                        _safe_int(payload.get('bounty')),
                        json.dumps(myth_fruits, ensure_ascii=False),
                        json.dumps(myth_items, ensure_ascii=False),
                        json.dumps(leg_items, ensure_ascii=False),
                        _clean_str(payload.get('watchdog_state'), 64),
                        _clean_str(payload.get('inventory_source'), 64),
                        _clean_str(payload.get('last_sync_at'), 64),
                        now,
                        now,
                    ),
                )
                conn.commit()
                new_id = int(cur.lastrowid)
                row = conn.execute('SELECT * FROM accounts WHERE id = ?', (new_id,)).fetchone()
            except sqlite3.IntegrityError as err:
                raise ValueError(f'Já existe uma conta cadastrada com username "{username}"') from err
            finally:
                conn.close()
        return self._row_to_dict(row)

    def update_account(self, account_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute('SELECT * FROM accounts WHERE id = ?', (int(account_id),)).fetchone()
                if existing is None:
                    raise KeyError(f'Conta id={account_id} não encontrada')

                updates: Dict[str, Any] = {'updated_at': _now_iso()}
                if 'username' in payload:
                    uname = _clean_str(payload['username'], 64)
                    if not uname:
                        raise ValueError('Campo "username" não pode ser vazio')
                    updates['username'] = uname
                if 'status' in payload:
                    st = _clean_str(payload['status'], 32).lower()
                    if st not in VALID_STATUSES:
                        raise ValueError(f'Status inválido: {st!r}')
                    updates['status'] = st
                for field, limit in (
                    ('email', 256),
                    ('vm_label', 64),
                    ('watchdog_alias', 64),
                    ('notes', 2000),
                    ('fighting_style', 64),
                    ('devil_fruit', 64),
                    ('sea', 32),
                ):
                    if field in payload:
                        updates[field] = _clean_str(payload[field], limit)
                if 'race' in payload or 'race_stage' in payload:
                    raw_race = payload['race'] if 'race' in payload else existing['race']
                    raw_stage = payload['race_stage'] if 'race_stage' in payload else existing['race_stage']
                    norm_race, norm_stage = normalize_race_and_stage(raw_race, raw_stage)
                    updates['race'] = norm_race
                    updates['race_stage'] = norm_stage
                for secret_field, limit in (('password', 256), ('email_password', 256), ('cookies', 8192)):
                    if secret_field in payload:
                        updates[secret_field] = _clean_secret(payload[secret_field], limit)
                for int_field in ('level', 'fighting_style_mastery', 'beli', 'fragments', 'bounty', 'roblox_user_id'):
                    if int_field in payload:
                        updates[int_field] = _safe_int(payload[int_field])
                if 'mythical_fruits' in payload:
                    updates['mythical_fruits_json'] = json.dumps(filter_mythical_fruits(payload['mythical_fruits']), ensure_ascii=False)
                if 'mythical_items' in payload:
                    updates['mythical_items_json'] = json.dumps(filter_mythical_items(payload['mythical_items']), ensure_ascii=False)
                if 'legendary_items' in payload:
                    updates['legendary_items_json'] = json.dumps(_normalize_item_map(payload['legendary_items']), ensure_ascii=False)
                if 'fighting_styles' in payload or 'fighting_style' in payload or 'fighting_style_mastery' in payload:
                    base_styles = _parse_json_dict(existing['fighting_styles_json'])
                    if 'fighting_styles' in payload and isinstance(payload.get('fighting_styles'), dict):
                        base_styles = {}
                        inc_styles = payload['fighting_styles']
                    else:
                        inc_styles = {}
                    fstyle = updates.get('fighting_style', existing['fighting_style'])
                    fmast = updates.get('fighting_style_mastery', existing['fighting_style_mastery'])
                    styles = merge_fighting_styles(
                        base_styles,
                        inc_styles,
                        current_style=fstyle,
                        current_mastery=fmast,
                    )
                    updates['fighting_styles_json'] = json.dumps(styles, ensure_ascii=False)

                cols = ', '.join(f'{k} = ?' for k in updates)
                vals = list(updates.values()) + [int(account_id)]
                try:
                    conn.execute(f'UPDATE accounts SET {cols} WHERE id = ?', vals)
                    conn.commit()
                except sqlite3.IntegrityError as err:
                    raise ValueError(f'Username já está em uso por outra conta') from err
                row = conn.execute('SELECT * FROM accounts WHERE id = ?', (int(account_id),)).fetchone()
            finally:
                conn.close()
        return self._row_to_dict(row)

    def delete_account(self, account_id: int) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute('DELETE FROM accounts WHERE id = ?', (int(account_id),))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def bulk_import(
        self,
        entries: List[Dict[str, Any]],
        *,
        default_status: str = 'estoque',
        preserve_existing_status: bool = True,
    ) -> Dict[str, Any]:
        """Importa/atualiza credenciais em lote (nunca apaga telemetria existente)."""
        created = 0
        updated = 0
        errors: List[str] = []
        clean_default = default_status if default_status in VALID_STATUSES else 'estoque'
        for idx, raw in enumerate(entries, start=1):
            if not isinstance(raw, dict):
                errors.append(f'Linha {idx}: formato inválido')
                continue
            uname = _clean_str(raw.get('username'), 64)
            if not uname:
                errors.append(f'Linha {idx}: username ausente')
                continue
            existing = self.get_by_username(uname, include_secrets=False)
            try:
                if existing is None:
                    entry = dict(raw)
                    if not _clean_str(entry.get('status'), 32):
                        entry['status'] = clean_default
                    self.create_account(entry)
                    created += 1
                else:
                    patch: Dict[str, Any] = {}
                    fields = ('password', 'email', 'email_password', 'cookies', 'vm_label', 'notes')
                    if not preserve_existing_status:
                        fields = fields + ('status',)
                    for field in fields:
                        val = raw.get(field)
                        if isinstance(val, str) and val.strip():
                            patch[field] = val
                    if patch:
                        self.update_account(existing['id'], patch)
                        updated += 1
            except ValueError as err:
                errors.append(f'Linha {idx} ({uname}): {err}')
        return {'created': created, 'updated': updated, 'errors': errors}

    def _next_auto_vm_label_locked(self, conn: sqlite3.Connection) -> str:
        """Gera o próximo rótulo sequencial VSPHONE_01, VSPHONE_02... sem colidir com VMs existentes."""
        rows = conn.execute("SELECT DISTINCT vm_label FROM accounts WHERE vm_label != ''").fetchall()
        max_num = 0
        for r in rows:
            m = re.match(r'^VSPHONE_(\d+)$', str(r['vm_label'] or '').strip(), re.IGNORECASE)
            if m:
                max_num = max(max_num, int(m.group(1)))
        return f'VSPHONE_{max_num + 1:02d}'

    def pull_account_for_vm(
        self,
        *,
        vm_label: str = '',
        username: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Seleciona atomicamente uma conta com cookie para uma VM VSPhone e marca como `upando`.

        - Se `username` for informado: busca essa conta específica (exige cookie salvo).
        - Se `username` for omitido: pega o próximo clone livre (`status='estoque'` e `vm_label=''` com cookie).
        - Se `vm_label` for vazio ou `AUTO`: gera automaticamente `VSPHONE_01`, `VSPHONE_02`, ...
        """
        raw_vm = _clean_str(vm_label, 64)
        clean_user = _clean_str(username, 64)
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                if clean_user:
                    row = conn.execute(
                        "SELECT * FROM accounts WHERE username = ? COLLATE NOCASE AND cookies != '' LIMIT 1",
                        (clean_user,),
                    ).fetchone()
                else:
                    row = conn.execute(
                        """
                        SELECT * FROM accounts
                        WHERE status = 'estoque' AND vm_label = '' AND cookies != ''
                        ORDER BY id ASC
                        LIMIT 1
                        """
                    ).fetchone()
                if row is None:
                    return None
                if not raw_vm or raw_vm.upper() == 'AUTO':
                    clean_vm = self._next_auto_vm_label_locked(conn)
                else:
                    clean_vm = raw_vm
                next_status = 'upando' if row['status'] == 'estoque' else row['status']
                conn.execute(
                    """
                    UPDATE accounts
                    SET vm_label = ?, status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (clean_vm, next_status, now, int(row['id'])),
                )
                conn.commit()
                updated_row = conn.execute('SELECT * FROM accounts WHERE id = ?', (int(row['id']),)).fetchone()
            finally:
                conn.close()
        return self._row_to_dict(updated_row, include_secrets=True)

    def upsert_telemetry(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Atualiza telemetria vinda do watchdog da VSPhone sem jamais tocar nas credenciais."""
        username = _clean_str(payload.get('username'), 64)
        if not username:
            raise ValueError('Telemetria sem "username" válido')

        now = _now_iso()
        vm_label = _clean_str(payload.get('vm_label'), 64)
        alias = _clean_str(payload.get('watchdog_alias') or payload.get('alias'), 64)
        roblox_uid = _safe_int(payload.get('user_id') or payload.get('roblox_user_id'))
        level = _safe_int(payload.get('level'))
        race, race_stage = normalize_race_and_stage(payload.get('race'), payload.get('race_stage'))
        fighting_style = _clean_str(payload.get('fighting_style'), 64)
        fighting_mastery = _safe_int(payload.get('fighting_style_mastery'))
        devil_fruit = _clean_str(payload.get('devil_fruit'), 64)
        sea = _clean_str(payload.get('sea'), 32)
        beli = _safe_int(payload.get('beli'))
        fragments = _safe_int(payload.get('fragments'))
        bounty = _safe_int(payload.get('bounty'))
        w_state = _clean_str(payload.get('watchdog_state') or payload.get('state'), 64)
        inv_source = _clean_str(payload.get('inventory_source'), 64)
        inc_styles = payload.get('fighting_styles') if isinstance(payload.get('fighting_styles'), dict) else {}
        inc_myth_fruits = filter_mythical_fruits(payload.get('mythical_fruits'))
        inc_myth_items = filter_mythical_items(payload.get('mythical_items'))
        inc_leg_items = _normalize_item_map(payload.get('legendary_items'))

        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute('SELECT * FROM accounts WHERE username = ? COLLATE NOCASE', (username,)).fetchone()
                if row is None:
                    merged_styles = merge_fighting_styles(
                        {}, inc_styles, current_style=fighting_style, current_mastery=fighting_mastery
                    )
                    cur = conn.execute(
                        """
                        INSERT INTO accounts (
                            username, status, vm_label, watchdog_alias, roblox_user_id,
                            level, race, race_stage, fighting_style, fighting_style_mastery, fighting_styles_json,
                            devil_fruit, sea, beli, fragments, bounty,
                            mythical_fruits_json, mythical_items_json, legendary_items_json,
                            watchdog_state, inventory_source, last_sync_at, created_at, updated_at
                        ) VALUES (?, 'upando', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            username,
                            vm_label,
                            alias,
                            roblox_uid,
                            level,
                            race,
                            race_stage,
                            fighting_style,
                            fighting_mastery,
                            json.dumps(merged_styles, ensure_ascii=False),
                            devil_fruit,
                            sea,
                            beli,
                            fragments,
                            bounty,
                            json.dumps(inc_myth_fruits, ensure_ascii=False),
                            json.dumps(inc_myth_items, ensure_ascii=False),
                            json.dumps(inc_leg_items, ensure_ascii=False),
                            w_state,
                            inv_source,
                            now,
                            now,
                            now,
                        ),
                    )
                    conn.commit()
                    acc_id = int(cur.lastrowid)
                    new_row = conn.execute('SELECT * FROM accounts WHERE id = ?', (acc_id,)).fetchone()
                    return {'ok': True, 'created': True, 'account': self._row_to_dict(new_row, include_secrets=False)}

                cur_level = row['level']
                new_level = max(cur_level, level) if (cur_level is not None and level is not None) else (level if level is not None else cur_level)
                cur_race, cur_race_stage = normalize_race_and_stage(row['race'], row['race_stage'])
                new_race = race or cur_race
                if race and cur_race and race.lower() != cur_race.lower():
                    new_race_stage = race_stage
                else:
                    if _RACE_STAGE_RANK.get(race_stage, 0) >= _RACE_STAGE_RANK.get(cur_race_stage, 0) and race_stage:
                        new_race_stage = race_stage
                    else:
                        new_race_stage = cur_race_stage

                new_style = fighting_style or row['fighting_style']
                new_mast = (
                    fighting_mastery
                    if fighting_style
                    else (fighting_mastery if fighting_mastery is not None else row['fighting_style_mastery'])
                )
                merged_styles = merge_fighting_styles(
                    _parse_json_dict(row['fighting_styles_json']),
                    inc_styles,
                    current_style=new_style,
                    current_mastery=new_mast,
                )
                authoritative_fruits = inv_source in ('commf_getInventory', 'commf_getInventoryFruits')
                authoritative_all = inv_source == 'commf_getInventory'
                merged_mf = filter_mythical_fruits(merge_item_maps(
                    filter_mythical_fruits(_parse_json_dict(row['mythical_fruits_json'])),
                    inc_myth_fruits,
                    replace_exact=authoritative_fruits,
                ))
                merged_mi = filter_mythical_items(merge_item_maps(
                    filter_mythical_items(_parse_json_dict(row['mythical_items_json'])),
                    inc_myth_items,
                    replace_exact=authoritative_all,
                ))
                merged_li = merge_item_maps(
                    _parse_json_dict(row['legendary_items_json']),
                    inc_leg_items,
                    replace_exact=authoritative_all,
                )
                # Se a conta estava em `estoque` e começou a enviar telemetria real, passa automaticamente para `upando`
                next_status = 'upando' if row['status'] == 'estoque' else row['status']

                conn.execute(
                    """
                    UPDATE accounts SET
                        status = ?,
                        vm_label = ?,
                        watchdog_alias = ?,
                        roblox_user_id = ?,
                        level = ?,
                        race = ?,
                        race_stage = ?,
                        fighting_style = ?,
                        fighting_style_mastery = ?,
                        fighting_styles_json = ?,
                        devil_fruit = ?,
                        sea = ?,
                        beli = ?,
                        fragments = ?,
                        bounty = ?,
                        mythical_fruits_json = ?,
                        mythical_items_json = ?,
                        legendary_items_json = ?,
                        watchdog_state = ?,
                        inventory_source = ?,
                        last_sync_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        next_status,
                        vm_label or row['vm_label'],
                        alias or row['watchdog_alias'],
                        roblox_uid if roblox_uid is not None else row['roblox_user_id'],
                        new_level,
                        new_race,
                        new_race_stage,
                        new_style,
                        new_mast,
                        json.dumps(merged_styles, ensure_ascii=False),
                        devil_fruit or row['devil_fruit'],
                        sea or row['sea'],
                        beli if beli is not None else row['beli'],
                        fragments if fragments is not None else row['fragments'],
                        bounty if bounty is not None else row['bounty'],
                        json.dumps(merged_mf, ensure_ascii=False),
                        json.dumps(merged_mi, ensure_ascii=False),
                        json.dumps(merged_li, ensure_ascii=False),
                        w_state or row['watchdog_state'],
                        inv_source or row['inventory_source'],
                        now,
                        now,
                        int(row['id']),
                    ),
                )
                conn.commit()
                upd_row = conn.execute('SELECT * FROM accounts WHERE id = ?', (int(row['id']),)).fetchone()
            finally:
                conn.close()
        return {'ok': True, 'created': False, 'account': self._row_to_dict(upd_row, include_secrets=False)}

    def stats(self) -> Dict[str, Any]:
        accounts = self.list_accounts(include_secrets=False)
        by_status = {st: 0 for st in VALID_STATUSES}
        with_mythical = 0
        total_mythical_fruits = 0
        total_mythical_items = 0
        max_level = 0
        last_sync = ''
        for a in accounts:
            st = a.get('status') or 'upando'
            by_status[st] = by_status.get(st, 0) + 1
            if a['mythical_count'] > 0:
                with_mythical += 1
            total_mythical_fruits += len(a['mythical_fruits'])
            total_mythical_items += len(a['mythical_items'])
            if isinstance(a.get('level'), int) and a['level'] > max_level:
                max_level = a['level']
            if a.get('last_sync_at') and a['last_sync_at'] > last_sync:
                last_sync = a['last_sync_at']
        return {
            'total': len(accounts),
            'total_accounts': len(accounts),
            'by_status': by_status,
            'with_mythical': with_mythical,
            'accounts_with_mythicals': with_mythical,
            'total_mythical_fruits': total_mythical_fruits,
            'total_mythical_items': total_mythical_items,
            'max_level': max_level,
            'last_sync_at': last_sync,
        }

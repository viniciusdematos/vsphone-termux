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
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

TZ = ZoneInfo('America/Sao_Paulo')

VALID_STATUSES = ('estoque', 'upando', 'pronta', 'anunciada', 'vendida', 'banida')
VALID_HEALTH_STATUSES = ('', 'ativa', 'banida', 'moderada', 'cookie_invalido', 'erro')
HEALTH_ALERT_STATUSES = frozenset({'banida', 'moderada', 'cookie_invalido', 'erro'})
VALID_RACE_STAGES = ('V1', 'V2', 'V3', 'V4')
_RACE_STAGE_RANK: Dict[str, int] = {'V1': 1, 'V2': 2, 'V3': 3, 'V4': 4}

DEFAULT_AUTO_ROTATE_CONFIG: Dict[str, Any] = {
    'enabled': True,
    'target_level': 2800,
    'require_godhuman': True,
    'auto_pull_next': True,
}


def normalize_auto_rotate_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    raw_lvl = _safe_int(src.get('target_level'))
    target_level = max(1, min(10000, raw_lvl)) if raw_lvl is not None else int(DEFAULT_AUTO_ROTATE_CONFIG['target_level'])
    return {
        'enabled': bool(src.get('enabled', DEFAULT_AUTO_ROTATE_CONFIG['enabled'])),
        'target_level': target_level,
        'require_godhuman': bool(src.get('require_godhuman', DEFAULT_AUTO_ROTATE_CONFIG['require_godhuman'])),
        'auto_pull_next': bool(src.get('auto_pull_next', DEFAULT_AUTO_ROTATE_CONFIG['auto_pull_next'])),
    }


def has_godhuman_style(
    fighting_style: str = '',
    fighting_styles: Optional[Dict[str, Any]] = None,
) -> bool:
    cur = str(fighting_style or '').strip().lower()
    if cur in ('godhuman', 'ghm'):
        return True
    if isinstance(fighting_styles, dict):
        for key in fighting_styles.keys():
            if str(key or '').strip().lower() in ('godhuman', 'ghm'):
                return True
    return False


def is_account_goal_met(
    level: Optional[int],
    fighting_style: str = '',
    fighting_styles: Optional[Dict[str, Any]] = None,
    *,
    target_level: int = 2800,
    require_godhuman: bool = True,
) -> bool:
    if level is None or int(level) < int(target_level):
        return False
    if require_godhuman and not has_godhuman_style(fighting_style, fighting_styles):
        return False
    return True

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
    webmail_link TEXT NOT NULL DEFAULT '',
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
    health_status TEXT NOT NULL DEFAULT '',
    health_detail TEXT NOT NULL DEFAULT '',
    health_checked_at TEXT NOT NULL DEFAULT '',
    health_meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS health_check_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger TEXT NOT NULL DEFAULT 'manual_all',
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    total_checked INTEGER NOT NULL DEFAULT 0,
    active_count INTEGER NOT NULL DEFAULT 0,
    banned_count INTEGER NOT NULL DEFAULT 0,
    moderated_count INTEGER NOT NULL DEFAULT 0,
    invalid_cookie_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    auto_moved_banned INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status);
CREATE INDEX IF NOT EXISTS idx_accounts_level ON accounts(level);
CREATE INDEX IF NOT EXISTS idx_accounts_last_sync ON accounts(last_sync_at);
CREATE INDEX IF NOT EXISTS idx_accounts_vm_label ON accounts(vm_label);
CREATE INDEX IF NOT EXISTS idx_health_runs_finished ON health_check_runs(finished_at);

CREATE TABLE IF NOT EXISTS new_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
    password TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    email_password TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'Sem Cookie',
    instance TEXT NOT NULL DEFAULT '',
    cookie TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_new_accounts_created_at ON new_accounts(created_at);
CREATE INDEX IF NOT EXISTS idx_new_accounts_email_id ON new_accounts(email_id);

CREATE TABLE IF NOT EXISTS email_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email_id TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL COLLATE NOCASE UNIQUE,
    password TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT 'smakmail',
    status TEXT NOT NULL DEFAULT 'available',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_email_queue_status ON email_queue(status);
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

    def __init__(self, db_path: Path, *, webmail_linker=None):
        # `webmail_linker` é um callback (email, email_password) -> link|None
        # usado para gerar o Link Mágico do webmail (panel/webmail_links.py).
        self._webmail_linker = webmail_linker
        self.db_path = Path(db_path)
        self.auto_rotate_config_path = self.db_path.parent / 'auto_rotate_config.json'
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
                if 'webmail_link' not in cols:
                    conn.execute("ALTER TABLE accounts ADD COLUMN webmail_link TEXT NOT NULL DEFAULT ''")
                if 'health_status' not in cols:
                    conn.execute("ALTER TABLE accounts ADD COLUMN health_status TEXT NOT NULL DEFAULT ''")
                if 'health_detail' not in cols:
                    conn.execute("ALTER TABLE accounts ADD COLUMN health_detail TEXT NOT NULL DEFAULT ''")
                if 'health_checked_at' not in cols:
                    conn.execute("ALTER TABLE accounts ADD COLUMN health_checked_at TEXT NOT NULL DEFAULT ''")
                if 'health_meta_json' not in cols:
                    conn.execute("ALTER TABLE accounts ADD COLUMN health_meta_json TEXT NOT NULL DEFAULT '{}'")
                conn.execute('CREATE INDEX IF NOT EXISTS idx_accounts_health_status ON accounts(health_status)')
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
            'health_status': row['health_status'] or '',
            'health_detail': row['health_detail'] or '',
            'health_checked_at': row['health_checked_at'] or '',
            'health_meta': _parse_json_dict(row['health_meta_json']),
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
            data['webmail_link'] = row['webmail_link']
        return data

    def _maybe_generate_webmail_link(self, acc: Dict[str, Any]) -> Dict[str, Any]:
        """Gera o Link Mágico do webmail para a conta (best-effort, nunca lança)."""
        linker = self._webmail_linker
        if linker is None:
            return acc
        email_addr = str(acc.get('email') or '').strip()
        email_password = str(acc.get('email_password') or '')
        if not email_addr or not email_password or str(acc.get('webmail_link') or '').strip():
            return acc
        try:
            link = linker(email_addr, email_password)
        except Exception:
            link = None
        if link:
            with self._lock:
                conn = self._connect()
                try:
                    conn.execute(
                        'UPDATE accounts SET webmail_link = ? WHERE id = ?',
                        (str(link), int(acc['id'])),
                    )
                    conn.commit()
                finally:
                    conn.close()
            acc['webmail_link'] = str(link)
        return acc

    def generate_webmail_link(self, account_id: int) -> Dict[str, Any]:
        """(Re)gera o Link Mágico do webmail de uma conta existente."""
        if self._webmail_linker is None:
            raise ValueError('Gerador de link do webmail não configurado neste servidor')
        acc = self.get_account(account_id)
        if acc is None:
            raise KeyError(f'Conta id={account_id} não encontrada')
        email_addr = str(acc.get('email') or '').strip()
        email_password = str(acc.get('email_password') or '')
        if not email_addr or not email_password:
            raise ValueError('Conta sem e-mail/senha de e-mail; impossível gerar o link')
        link = self._webmail_linker(email_addr, email_password)
        if not link:
            raise ValueError('API do webmail não devolveu link (verifique a senha de administrador)')
        with self._lock:
            conn = self._connect()
            try:
                conn.execute('UPDATE accounts SET webmail_link = ? WHERE id = ?', (str(link), int(account_id)))
                conn.commit()
            finally:
                conn.close()
        acc['webmail_link'] = str(link)
        return acc

    def list_accounts(
        self,
        *,
        status: Optional[str] = None,
        statuses: Optional[Iterable[str]] = None,
        health_filter: Optional[str] = None,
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
                elif statuses is not None:
                    clean_statuses = [s.strip().lower() for s in statuses if str(s).strip().lower() in VALID_STATUSES]
                    if not clean_statuses:
                        return []
                    placeholders = ', '.join('?' for _ in clean_statuses)
                    clauses.append(f'status IN ({placeholders})')
                    params.extend(clean_statuses)
                hf = (health_filter or '').strip().lower()
                if hf == 'alerts':
                    clauses.append("health_status IN ('banida', 'moderada', 'cookie_invalido', 'erro')")
                elif hf == 'unchecked':
                    clauses.append("health_status = ''")
                elif hf and hf in VALID_HEALTH_STATUSES:
                    clauses.append('health_status = ?')
                    params.append(hf)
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
        return self._maybe_generate_webmail_link(self._row_to_dict(row))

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
                if 'webmail_link' in payload:
                    updates['webmail_link'] = _clean_str(payload['webmail_link'], 512)
                # Se mudou e-mail ou senha do e-mail, o Link Mágico anterior fica obsoleto
                # (será regenerado no retorno, se houver linker configurado).
                if ('email' in payload or 'email_password' in payload) and 'webmail_link' not in payload:
                    updates['webmail_link'] = ''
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
        return self._maybe_generate_webmail_link(self._row_to_dict(row))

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
                        WHERE status = 'estoque'
                          AND vm_label = ''
                          AND cookies != ''
                          AND health_status NOT IN ('banida', 'moderada', 'cookie_invalido')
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
        auto_rotate = self.get_auto_rotate_config()

        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute('SELECT * FROM accounts WHERE username = ? COLLATE NOCASE', (username,)).fetchone()
                if row is None:
                    merged_styles = merge_fighting_styles(
                        {}, inc_styles, current_style=fighting_style, current_mastery=fighting_mastery
                    )
                    goal_met = is_account_goal_met(
                        level,
                        fighting_style,
                        merged_styles,
                        target_level=auto_rotate['target_level'],
                        require_godhuman=auto_rotate['require_godhuman'],
                    )
                    initial_status = 'pronta' if (auto_rotate['enabled'] and goal_met) else 'upando'
                    cur = conn.execute(
                        """
                        INSERT INTO accounts (
                            username, status, vm_label, watchdog_alias, roblox_user_id,
                            level, race, race_stage, fighting_style, fighting_style_mastery, fighting_styles_json,
                            devil_fruit, sea, beli, fragments, bounty,
                            mythical_fruits_json, mythical_items_json, legendary_items_json,
                            watchdog_state, inventory_source, last_sync_at, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            username,
                            initial_status,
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
                    return {
                        'ok': True,
                        'created': True,
                        'promoted_to_pronta': initial_status == 'pronta',
                        'goal_met': goal_met,
                        'auto_rotate': auto_rotate,
                        'account': self._row_to_dict(new_row, include_secrets=False),
                    }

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
                goal_met = is_account_goal_met(
                    new_level,
                    new_style,
                    merged_styles,
                    target_level=auto_rotate['target_level'],
                    require_godhuman=auto_rotate['require_godhuman'],
                )
                promoted_to_pronta = False
                if auto_rotate['enabled'] and goal_met and next_status in ('estoque', 'upando'):
                    next_status = 'pronta'
                    promoted_to_pronta = True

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
        return {
            'ok': True,
            'created': False,
            'promoted_to_pronta': promoted_to_pronta,
            'goal_met': goal_met,
            'auto_rotate': auto_rotate,
            'account': self._row_to_dict(upd_row, include_secrets=False),
        }

    # ==================== Meta Auto-Troca (Lv 2800 + Godhuman -> Pronta & Estoque) ====================

    def get_auto_rotate_config(self) -> Dict[str, Any]:
        with self._lock:
            if not self.auto_rotate_config_path.is_file():
                return dict(DEFAULT_AUTO_ROTATE_CONFIG)
            try:
                raw = json.loads(self.auto_rotate_config_path.read_text(encoding='utf-8'))
            except Exception:
                return dict(DEFAULT_AUTO_ROTATE_CONFIG)
            return normalize_auto_rotate_config(raw)

    def set_auto_rotate_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            current = self.get_auto_rotate_config()
            merged = {**current, **(payload if isinstance(payload, dict) else {})}
            cfg = normalize_auto_rotate_config(merged)
            self.auto_rotate_config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.auto_rotate_config_path.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(self.auto_rotate_config_path)
            return cfg

    def promote_ready_accounts(self) -> Dict[str, Any]:
        """Promove contas em `upando`/`estoque` que já bateram a meta para `pronta`."""
        cfg = self.get_auto_rotate_config()
        if not cfg['enabled']:
            return {'promoted': [], 'count': 0, 'config': cfg}
        now = _now_iso()
        promoted: List[str] = []
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM accounts WHERE status IN ('upando', 'estoque')"
                ).fetchall()
                for row in rows:
                    styles_map = _parse_json_dict(row['fighting_styles_json'])
                    if is_account_goal_met(
                        row['level'],
                        row['fighting_style'],
                        styles_map,
                        target_level=cfg['target_level'],
                        require_godhuman=cfg['require_godhuman'],
                    ):
                        conn.execute(
                            "UPDATE accounts SET status = 'pronta', updated_at = ? WHERE id = ?",
                            (now, int(row['id'])),
                        )
                        promoted.append(str(row['username']))
                if promoted:
                    conn.commit()
            finally:
                conn.close()
        return {'promoted': promoted, 'count': len(promoted), 'config': cfg}

    def rotate_finished_account(
        self,
        *,
        username: str,
        vm_label: str = '',
        level: Optional[int] = None,
        fighting_style: str = '',
        fighting_style_mastery: Optional[int] = None,
        fighting_styles: Optional[Dict[str, Any]] = None,
        pull_next: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Marca conta finalizada como `pronta` e puxa atomicamente a próxima livre do `estoque`."""
        clean_user = _clean_str(username, 64)
        if not clean_user:
            raise ValueError('Campo "username" é obrigatório para finalizar conta')
        raw_vm = _clean_str(vm_label, 64)
        inc_level = _safe_int(level)
        inc_style = _clean_str(fighting_style, 64)
        inc_mast = _safe_int(fighting_style_mastery)
        inc_styles = fighting_styles if isinstance(fighting_styles, dict) else {}
        cfg = self.get_auto_rotate_config()
        should_pull = cfg['auto_pull_next'] if pull_next is None else bool(pull_next)
        now = _now_iso()

        with self._lock:
            conn = self._connect()
            try:
                fin_row = conn.execute(
                    'SELECT * FROM accounts WHERE username = ? COLLATE NOCASE',
                    (clean_user,),
                ).fetchone()
                promoted_to_pronta = False
                finished_acc: Optional[Dict[str, Any]] = None

                if fin_row is not None:
                    cur_lvl = fin_row['level']
                    new_lvl = (
                        max(cur_lvl, inc_level)
                        if (cur_lvl is not None and inc_level is not None)
                        else (inc_level if inc_level is not None else cur_lvl)
                    )
                    new_style = inc_style or fin_row['fighting_style']
                    new_mast = (
                        inc_mast
                        if inc_style
                        else (inc_mast if inc_mast is not None else fin_row['fighting_style_mastery'])
                    )
                    merged_styles = merge_fighting_styles(
                        _parse_json_dict(fin_row['fighting_styles_json']),
                        inc_styles,
                        current_style=new_style,
                        current_mastery=new_mast,
                    )
                    prev_status = str(fin_row['status'] or '')
                    if prev_status in ('estoque', 'upando'):
                        next_status = 'pronta'
                        promoted_to_pronta = True
                    else:
                        next_status = prev_status
                    next_wstate = 'completed' if next_status == 'pronta' else fin_row['watchdog_state']
                    conn.execute(
                        """
                        UPDATE accounts
                        SET status = ?,
                            level = ?,
                            fighting_style = ?,
                            fighting_style_mastery = ?,
                            fighting_styles_json = ?,
                            watchdog_state = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            next_status,
                            new_lvl,
                            new_style,
                            new_mast,
                            json.dumps(merged_styles, ensure_ascii=False),
                            next_wstate,
                            now,
                            int(fin_row['id']),
                        ),
                    )
                    fin_upd = conn.execute('SELECT * FROM accounts WHERE id = ?', (int(fin_row['id']),)).fetchone()
                    finished_acc = self._row_to_dict(fin_upd, include_secrets=False)

                if raw_vm and raw_vm.upper() != 'AUTO':
                    clean_vm = raw_vm
                elif fin_row is not None and _clean_str(fin_row['vm_label'], 64) and str(fin_row['vm_label']).strip().upper() != 'AUTO':
                    clean_vm = _clean_str(fin_row['vm_label'], 64)
                else:
                    clean_vm = self._next_auto_vm_label_locked(conn)

                next_acc: Optional[Dict[str, Any]] = None
                if should_pull:
                    next_row = conn.execute(
                        """
                        SELECT * FROM accounts
                        WHERE status = 'estoque'
                          AND vm_label = ''
                          AND cookies != ''
                          AND health_status NOT IN ('banida', 'moderada', 'cookie_invalido')
                        ORDER BY id ASC
                        LIMIT 1
                        """
                    ).fetchone()
                    if next_row is not None:
                        conn.execute(
                            """
                            UPDATE accounts
                            SET vm_label = ?, status = 'upando', updated_at = ?
                            WHERE id = ?
                            """,
                            (clean_vm, now, int(next_row['id'])),
                        )
                        next_upd = conn.execute('SELECT * FROM accounts WHERE id = ?', (int(next_row['id']),)).fetchone()
                        next_acc = self._row_to_dict(next_upd, include_secrets=True)

                conn.commit()
            finally:
                conn.close()

        return {
            'ok': True,
            'finished_account': finished_acc,
            'promoted_to_pronta': promoted_to_pronta,
            'next_account': (
                {
                    'id': next_acc['id'],
                    'username': next_acc['username'],
                    'cookies': next_acc['cookies'],
                    'vm_label': next_acc['vm_label'],
                    'status': next_acc['status'],
                }
                if next_acc is not None
                else None
            ),
            'stock_empty': bool(should_pull and next_acc is None),
            'vm_label': clean_vm,
            'auto_rotate': cfg,
        }

    def mark_pulled_cookie_invalid(
        self,
        username: str,
        *,
        health_status: str = 'cookie_invalido',
        detail: str = '',
    ) -> Optional[Dict[str, Any]]:
        """Marca um clone recém-puxado cujo cookie foi rejeitado pela API do Roblox para não travar a fila."""
        clean_user = _clean_str(username, 64)
        if not clean_user:
            return None
        clean_health = _clean_str(health_status, 32).lower()
        if clean_health not in ('cookie_invalido', 'moderada', 'banida'):
            clean_health = 'cookie_invalido'
        now = _now_iso()
        clean_detail = _clean_str(detail, 1000) or 'Cookie rejeitado durante troca automática na VM'

        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    'SELECT * FROM accounts WHERE username = ? COLLATE NOCASE',
                    (clean_user,),
                ).fetchone()
                if row is None:
                    return None
                next_status = row['status']
                if clean_health == 'banida':
                    next_status = 'banida'
                elif row['status'] == 'upando' and row['level'] is None:
                    # Volta para estoque com alerta de saúde; `pull_account_for_vm` ignora este health_status.
                    next_status = 'estoque'
                conn.execute(
                    """
                    UPDATE accounts
                    SET status = ?,
                        vm_label = '',
                        health_status = ?,
                        health_detail = ?,
                        health_checked_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (next_status, clean_health, clean_detail, now, now, int(row['id'])),
                )
                conn.commit()
                upd = conn.execute('SELECT * FROM accounts WHERE id = ?', (int(row['id']),)).fetchone()
            finally:
                conn.close()
        return self._row_to_dict(upd, include_secrets=False)

    def record_health_result(
        self,
        account_id: int,
        *,
        health_status: str,
        health_detail: str = '',
        health_meta: Optional[Dict[str, Any]] = None,
        roblox_user_id: Optional[int] = None,
        auto_move_banned: bool = False,
        checked_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persiste resultado de healthcheck e, opcionalmente, move banimento permanente para `banida`."""
        clean_health = _clean_str(health_status, 32).lower()
        if clean_health not in VALID_HEALTH_STATUSES:
            raise ValueError(f'health_status inválido: {clean_health!r}')
        ts = _clean_str(checked_at, 64) or _now_iso()
        detail = _clean_str(health_detail, 1000)
        uid = _safe_int(roblox_user_id)
        meta_obj = dict(health_meta) if isinstance(health_meta, dict) else {}

        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute('SELECT * FROM accounts WHERE id = ?', (int(account_id),)).fetchone()
                if existing is None:
                    raise KeyError(f'Conta id={account_id} não encontrada')

                prev_status = str(existing['status'] or '')
                prev_health = str(existing['health_status'] or '')
                prev_meta = _parse_json_dict(existing['health_meta_json'])

                next_status = prev_status
                moved_to_banned = False
                if auto_move_banned and clean_health == 'banida' and prev_status != 'banida':
                    next_status = 'banida'
                    moved_to_banned = True
                    meta_obj.setdefault('previous_status', prev_status)
                elif prev_meta.get('previous_status') and 'previous_status' not in meta_obj:
                    meta_obj['previous_status'] = prev_meta['previous_status']

                next_uid = uid if uid is not None else existing['roblox_user_id']
                conn.execute(
                    """
                    UPDATE accounts
                    SET status = ?,
                        roblox_user_id = ?,
                        health_status = ?,
                        health_detail = ?,
                        health_checked_at = ?,
                        health_meta_json = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        next_status,
                        next_uid,
                        clean_health,
                        detail,
                        ts,
                        json.dumps(meta_obj, ensure_ascii=False),
                        ts,
                        int(account_id),
                    ),
                )
                conn.commit()
                upd_row = conn.execute('SELECT * FROM accounts WHERE id = ?', (int(account_id),)).fetchone()
            finally:
                conn.close()

        return {
            'account': self._row_to_dict(upd_row, include_secrets=False),
            'previous_status': prev_status,
            'previous_health_status': prev_health,
            'previous_health_meta': prev_meta,
            'moved_to_banned': moved_to_banned,
        }

    @staticmethod
    def _health_run_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'],
            'trigger': row['trigger'],
            'started_at': row['started_at'],
            'finished_at': row['finished_at'],
            'total_checked': row['total_checked'],
            'active_count': row['active_count'],
            'banned_count': row['banned_count'],
            'moderated_count': row['moderated_count'],
            'invalid_cookie_count': row['invalid_cookie_count'],
            'error_count': row['error_count'],
            'auto_moved_banned': row['auto_moved_banned'],
            'summary': _parse_json_dict(row['summary_json']),
        }

    def record_health_run(
        self,
        *,
        trigger: str,
        started_at: str,
        finished_at: str,
        total_checked: int,
        active_count: int,
        banned_count: int,
        moderated_count: int,
        invalid_cookie_count: int,
        error_count: int,
        auto_moved_banned: int,
        summary: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO health_check_runs (
                        trigger, started_at, finished_at, total_checked,
                        active_count, banned_count, moderated_count,
                        invalid_cookie_count, error_count, auto_moved_banned,
                        summary_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _clean_str(trigger, 32) or 'manual_all',
                        _clean_str(started_at, 64) or _now_iso(),
                        _clean_str(finished_at, 64) or _now_iso(),
                        int(total_checked),
                        int(active_count),
                        int(banned_count),
                        int(moderated_count),
                        int(invalid_cookie_count),
                        int(error_count),
                        int(auto_moved_banned),
                        json.dumps(summary or {}, ensure_ascii=False),
                    ),
                )
                conn.commit()
                row = conn.execute('SELECT * FROM health_check_runs WHERE id = ?', (int(cur.lastrowid),)).fetchone()
            finally:
                conn.close()
        return self._health_run_row_to_dict(row)

    def list_health_runs(
        self,
        *,
        limit: int = 20,
        triggers: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        lim = max(1, min(100, int(limit)))
        with self._lock:
            conn = self._connect()
            try:
                if triggers is not None:
                    trig_list = [str(t).strip() for t in triggers if str(t).strip()]
                    if not trig_list:
                        return []
                    placeholders = ', '.join('?' for _ in trig_list)
                    rows = conn.execute(
                        f'SELECT * FROM health_check_runs WHERE trigger IN ({placeholders}) ORDER BY id DESC LIMIT ?',
                        trig_list + [lim],
                    ).fetchall()
                else:
                    rows = conn.execute(
                        'SELECT * FROM health_check_runs ORDER BY id DESC LIMIT ?',
                        (lim,),
                    ).fetchall()
            finally:
                conn.close()
        return [self._health_run_row_to_dict(r) for r in rows]

    def get_last_health_run(self, *, triggers: Optional[Iterable[str]] = None) -> Optional[Dict[str, Any]]:
        runs = self.list_health_runs(limit=1, triggers=triggers)
        return runs[0] if runs else None

    def stats(self) -> Dict[str, Any]:
        accounts = self.list_accounts(include_secrets=False)
        by_status = {st: 0 for st in VALID_STATUSES}
        by_health = {hs: 0 for hs in VALID_HEALTH_STATUSES if hs}
        with_mythical = 0
        total_mythical_fruits = 0
        total_mythical_items = 0
        max_level = 0
        last_sync = ''
        last_health_check = ''
        health_alerts = 0
        monitored_alerts = 0
        for a in accounts:
            st = a.get('status') or 'upando'
            by_status[st] = by_status.get(st, 0) + 1
            hs = a.get('health_status') or ''
            if hs:
                by_health[hs] = by_health.get(hs, 0) + 1
            if hs in HEALTH_ALERT_STATUSES and st != 'vendida':
                health_alerts += 1
                if st in ('pronta', 'anunciada'):
                    monitored_alerts += 1
            if a['mythical_count'] > 0:
                with_mythical += 1
            total_mythical_fruits += len(a['mythical_fruits'])
            total_mythical_items += len(a['mythical_items'])
            if isinstance(a.get('level'), int) and a['level'] > max_level:
                max_level = a['level']
            if a.get('last_sync_at') and a['last_sync_at'] > last_sync:
                last_sync = a['last_sync_at']
            if a.get('health_checked_at') and a['health_checked_at'] > last_health_check:
                last_health_check = a['health_checked_at']
        return {
            'total': len(accounts),
            'total_accounts': len(accounts),
            'by_status': by_status,
            'by_health': by_health,
            'health_alerts': health_alerts,
            'monitored_alerts': monitored_alerts,
            'last_health_check_at': last_health_check,
            'with_mythical': with_mythical,
            'accounts_with_mythicals': with_mythical,
            'total_mythical_fruits': total_mythical_fruits,
            'total_mythical_items': total_mythical_items,
            'max_level': max_level,
            'last_sync_at': last_sync,
            'new_accounts_total': self.count_new_accounts(),
            'email_queue': self.count_queue_emails(),
        }

    # ==================== Contas Novas (criadas sem cookie, aguardando promoção) ====================

    @staticmethod
    def _new_account_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'],
            'email_id': row['email_id'],
            'created_at': row['created_at'],
            'username': row['username'],
            'password': row['password'],
            'email': row['email'],
            'email_password': row['email_password'],
            'status': row['status'],
            'instance': row['instance'],
            'cookie': row['cookie'],
            'notes': row['notes'],
            'updated_at': row['updated_at'],
            'has_cookie': bool(row['cookie']),
        }

    def count_new_accounts(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute('SELECT COUNT(*) AS cnt FROM new_accounts').fetchone()
                return int(row['cnt']) if row else 0
            finally:
                conn.close()

    def list_new_accounts(self, *, search: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute('SELECT * FROM new_accounts ORDER BY id DESC').fetchall()
            finally:
                conn.close()
        items = [self._new_account_row_to_dict(r) for r in rows]
        if search:
            q = search.strip().lower()
            if q:
                items = [
                    a for a in items
                    if q in ' '.join([
                        a['email_id'],
                        a['username'],
                        a['email'],
                        a['status'],
                        a['instance'],
                        a['notes'],
                        a['created_at'],
                    ]).lower()
                ]
        return items

    def get_new_account(self, new_account_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute('SELECT * FROM new_accounts WHERE id = ?', (int(new_account_id),)).fetchone()
            finally:
                conn.close()
        return self._new_account_row_to_dict(row) if row else None

    def create_new_account(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        username = _clean_str(payload.get('username') or payload.get('roblox_username'), 64)
        if not username:
            raise ValueError('Campo "username" (Usuario_Roblox) é obrigatório')

        now = _now_iso()
        created_at = _clean_str(payload.get('created_at'), 64) or dt.datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')
        email_id = _clean_str(payload.get('email_id'), 64)
        password = _clean_secret(payload.get('password') if 'password' in payload else payload.get('roblox_password'), 256)
        email = _clean_str(payload.get('email'), 256)
        email_password = _clean_secret(payload.get('email_password'), 256)
        cookie = _clean_secret(payload.get('cookie') if 'cookie' in payload else payload.get('cookies'), 8192)
        default_st = 'Pronta' if cookie else 'Sem Cookie'
        status = _clean_str(payload.get('status') or default_st, 32) or default_st
        instance = _clean_str(payload.get('instance'), 128)
        notes = _clean_secret(payload.get('notes'), 4096)

        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute(
                    'SELECT id FROM new_accounts WHERE username = ? COLLATE NOCASE',
                    (username,),
                ).fetchone()
                if existing is not None:
                    existing_id = int(existing['id'])
                    conn.execute(
                        """
                        UPDATE new_accounts
                        SET email_id = CASE WHEN ? != '' THEN ? ELSE email_id END,
                            password = CASE WHEN ? != '' THEN ? ELSE password END,
                            email = CASE WHEN ? != '' THEN ? ELSE email END,
                            email_password = CASE WHEN ? != '' THEN ? ELSE email_password END,
                            status = CASE WHEN ? != '' THEN ? ELSE status END,
                            instance = CASE WHEN ? != '' THEN ? ELSE instance END,
                            cookie = CASE WHEN ? != '' THEN ? ELSE cookie END,
                            notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            email_id, email_id,
                            password, password,
                            email, email,
                            email_password, email_password,
                            status, status,
                            instance, instance,
                            cookie, cookie,
                            notes, notes,
                            now,
                            existing_id,
                        ),
                    )
                    conn.commit()
                    row = conn.execute('SELECT * FROM new_accounts WHERE id = ?', (existing_id,)).fetchone()
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO new_accounts (
                            email_id, created_at, username, password, email,
                            email_password, status, instance, cookie, notes, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            email_id,
                            created_at,
                            username,
                            password,
                            email,
                            email_password,
                            status,
                            instance,
                            cookie,
                            notes,
                            now,
                        ),
                    )
                    conn.commit()
                    new_id = int(cur.lastrowid)
                    row = conn.execute('SELECT * FROM new_accounts WHERE id = ?', (new_id,)).fetchone()
            finally:
                conn.close()
        return self._new_account_row_to_dict(row)

    def update_new_account(self, new_account_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                cur_row = conn.execute('SELECT * FROM new_accounts WHERE id = ?', (int(new_account_id),)).fetchone()
                if not cur_row:
                    raise KeyError(f'Conta nova id={new_account_id} não encontrada')

                updates: Dict[str, Any] = {}
                if 'email_id' in payload:
                    updates['email_id'] = _clean_str(payload.get('email_id'), 64)
                if 'created_at' in payload:
                    updates['created_at'] = _clean_str(payload.get('created_at'), 64)
                if 'username' in payload:
                    u = _clean_str(payload.get('username'), 64)
                    if not u:
                        raise ValueError('Campo "username" não pode ser vazio')
                    updates['username'] = u
                if 'password' in payload:
                    updates['password'] = _clean_secret(payload.get('password'), 256)
                if 'email' in payload:
                    updates['email'] = _clean_str(payload.get('email'), 256)
                if 'email_password' in payload:
                    updates['email_password'] = _clean_secret(payload.get('email_password'), 256)
                if 'status' in payload:
                    updates['status'] = _clean_str(payload.get('status'), 32) or 'Sem Cookie'
                if 'instance' in payload:
                    updates['instance'] = _clean_str(payload.get('instance'), 128)
                if 'cookie' in payload or 'cookies' in payload:
                    raw_c = payload.get('cookie') if 'cookie' in payload else payload.get('cookies')
                    updates['cookie'] = _clean_secret(raw_c, 8192)
                    if 'status' not in payload and updates['cookie']:
                        updates['status'] = 'Pronta'
                if 'notes' in payload:
                    updates['notes'] = _clean_secret(payload.get('notes'), 4096)

                updates['updated_at'] = _now_iso()
                set_clause = ', '.join(f'{k} = ?' for k in updates)
                params = list(updates.values()) + [int(new_account_id)]
                try:
                    conn.execute(f'UPDATE new_accounts SET {set_clause} WHERE id = ?', params)
                    conn.commit()
                except sqlite3.IntegrityError as err:
                    raise ValueError('Username já está em uso em Contas Novas') from err
                row = conn.execute('SELECT * FROM new_accounts WHERE id = ?', (int(new_account_id),)).fetchone()
            finally:
                conn.close()
        return self._new_account_row_to_dict(row)

    def delete_new_account(self, new_account_id: int) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute('DELETE FROM new_accounts WHERE id = ?', (int(new_account_id),))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def upsert_created_account_to_stock(self, payload: Dict[str, Any], *, status: str = 'estoque') -> Dict[str, Any]:
        """Cria ou atualiza uma conta recém-criada direto na tabela principal (`accounts`, padrão `estoque`)."""
        username = _clean_str(payload.get('username') or payload.get('roblox_username'), 64)
        if not username:
            raise ValueError('Campo "username" (Usuario_Roblox) é obrigatório')
        target_status = (status or 'estoque').strip().lower()
        if target_status not in VALID_STATUSES:
            target_status = 'estoque'

        password = _clean_secret(payload.get('password') if 'password' in payload else payload.get('roblox_password'), 256)
        email = _clean_str(payload.get('email'), 256)
        email_password = _clean_secret(payload.get('email_password'), 256)
        cookies = _clean_secret(payload.get('cookies') if 'cookies' in payload else payload.get('cookie'), 8192)
        email_id = _clean_str(payload.get('email_id'), 64)
        notes = _clean_secret(payload.get('notes'), 4096) or (f'ID_Email #{email_id}' if email_id else '')

        existing = self.get_by_username(username, include_secrets=False)
        if existing is None:
            return self.create_account({
                'username': username,
                'password': password,
                'email': email,
                'email_password': email_password,
                'cookies': cookies,
                'status': target_status,
                'notes': notes,
            })

        patch: Dict[str, Any] = {}
        if password:
            patch['password'] = password
        if email:
            patch['email'] = email
        if email_password:
            patch['email_password'] = email_password
        if cookies:
            patch['cookies'] = cookies
        if notes:
            patch['notes'] = notes
        return self.update_account(existing['id'], patch) if patch else self.get_account(existing['id'], include_secrets=True)  # type: ignore[return-value]

    def promote_new_account_to_stock(
        self,
        new_account_id: int,
        *,
        status: str = 'estoque',
        remove_from_new: bool = True,
    ) -> Dict[str, Any]:
        """Move uma conta de `new_accounts` para `accounts` (padrão `estoque`, pronta para VMs)."""
        item = self.get_new_account(new_account_id)
        if item is None:
            raise KeyError(f'Conta nova id={new_account_id} não encontrada')
        target_status = (status or 'estoque').strip().lower()
        if target_status not in VALID_STATUSES:
            target_status = 'estoque'

        acc = self.upsert_created_account_to_stock(
            {
                'username': item['username'],
                'password': item['password'],
                'email': item['email'],
                'email_password': item['email_password'],
                'cookies': item['cookie'],
                'email_id': item['email_id'],
                'notes': item['notes'],
            },
            status=target_status,
        )
        if remove_from_new:
            self.delete_new_account(new_account_id)
        return acc

    # ==================== Fila de E-mails (Criador Integrado) ====================

    @staticmethod
    def _email_queue_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': int(row['id']),
            'email_id': row['email_id'],
            'email': row['email'],
            'password': row['password'],
            'provider': row['provider'],
            'status': row['status'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
        }

    def count_queue_emails(self) -> Dict[str, int]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute('SELECT status, COUNT(*) AS cnt FROM email_queue GROUP BY status').fetchall()
            finally:
                conn.close()
        counts = {'available': 0, 'used': 0, 'total': 0}
        for r in rows:
            st = str(r['status'] or '')
            cnt = int(r['cnt'])
            counts['total'] += cnt
            if st in counts:
                counts[st] = cnt
        return counts

    def list_queue_emails(self, *, status: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
        lim = max(1, min(1000, int(limit)))
        with self._lock:
            conn = self._connect()
            try:
                if status:
                    rows = conn.execute(
                        """
                        SELECT * FROM email_queue
                        WHERE status = ?
                        ORDER BY
                            CASE WHEN email_id GLOB '[0-9]*' THEN 0 ELSE 1 END,
                            CAST(email_id AS INTEGER) ASC,
                            id ASC
                        LIMIT ?
                        """,
                        (str(status).strip().lower(), lim),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM email_queue
                        ORDER BY
                            CASE WHEN status = 'available' THEN 0 ELSE 1 END,
                            CASE WHEN email_id GLOB '[0-9]*' THEN 0 ELSE 1 END,
                            CAST(email_id AS INTEGER) ASC,
                            id ASC
                        LIMIT ?
                        """,
                        (lim,),
                    ).fetchall()
            finally:
                conn.close()
        return [self._email_queue_row_to_dict(r) for r in rows]

    def import_email_queue(self, entries: List[Dict[str, Any]]) -> Dict[str, Any]:
        now = _now_iso()
        imported = 0
        skipped = 0
        with self._lock:
            conn = self._connect()
            try:
                for raw in entries:
                    if not isinstance(raw, dict):
                        skipped += 1
                        continue
                    email_addr = _clean_str(raw.get('email'), 256)
                    pwd = _clean_secret(raw.get('password'), 256)
                    if not email_addr or '@' not in email_addr or not pwd:
                        skipped += 1
                        continue
                    email_id = _clean_str(raw.get('email_id'), 64)
                    provider = _clean_str(raw.get('provider') or 'smakmail', 64) or 'smakmail'
                    try:
                        conn.execute(
                            """
                            INSERT INTO email_queue (email_id, email, password, provider, status, created_at, updated_at)
                            VALUES (?, ?, ?, ?, 'available', ?, ?)
                            """,
                            (email_id, email_addr, pwd, provider, now, now),
                        )
                        imported += 1
                    except sqlite3.IntegrityError:
                        skipped += 1
                conn.commit()
            finally:
                conn.close()
        counts = self.count_queue_emails()
        return {'imported': imported, 'skipped': skipped, 'available': counts['available'], 'total': counts['total']}

    def peek_next_queue_email(
        self,
        *,
        min_email_id: Optional[int] = None,
        skip_ids: Optional[Iterable[int]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], int]:
        skipped = {int(x) for x in (skip_ids or ())}
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM email_queue
                    WHERE status = 'available'
                    ORDER BY
                        CASE WHEN email_id GLOB '[0-9]*' THEN 0 ELSE 1 END,
                        CAST(email_id AS INTEGER) ASC,
                        id ASC
                    """
                ).fetchall()
            finally:
                conn.close()

        first_item: Optional[Dict[str, Any]] = None
        remaining = 0
        for row in rows:
            qid = int(row['id'])
            if qid in skipped:
                continue
            if min_email_id is not None:
                raw_eid = str(row['email_id'] or '').strip()
                try:
                    num_eid = int(raw_eid)
                except ValueError:
                    continue
                if num_eid < min_email_id:
                    continue
            remaining += 1
            if first_item is None:
                first_item = self._email_queue_row_to_dict(row)
        return first_item, remaining

    def mark_queue_email_used(self, queue_id: int) -> bool:
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE email_queue SET status = 'used', updated_at = ? WHERE id = ?",
                    (now, int(queue_id)),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

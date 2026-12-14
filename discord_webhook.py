"""Notificador Discord (Webhook) assíncrono para o CloudBlue Termux Watchdog.

Usa apenas a biblioteca padrão (urllib.request + queue + threading) para nunca
consumir RAM dentro do Roblox nem bloquear o loop de monitoramento do watchdog.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
from pathlib import Path
import queue
import re
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
import urllib.error
import urllib.request

# Cores Discord (int RGB)
COLOR_MYTHICAL = 0xE11D48   # vermelho/magenta vibrante (Mythical)
COLOR_LEGENDARY = 0xF59E0B  # dourado (Legendary / Rare loot)
COLOR_INFO = 0x3B82F6       # azul (resumo / startup)
COLOR_SUCCESS = 0x10B981    # verde (Press & Hold resolvido / marco)
COLOR_WARN = 0xF97316       # laranja (restart / alerta)
COLOR_ERROR = 0xDC2626      # vermelho (falha)

# Catálogo Blox Fruits (minúsculas, sem acentos) para complementar o campo numérico `Rarity`
# (no Blox Fruits: 0=Common, 1=Uncommon, 2=Rare, 3=Legendary, 4=Mythical).
MYTHICAL_FRUITS = frozenset({
    'kitsune', 'dragon', 'east dragon', 'west dragon', 'dragon (east)', 'dragon (west)',
    'leopard', 'tiger', 'yeti', 'gas', 'dough', 't-rex', 'trex', 'mammoth',
    'spirit', 'venom', 'shadow', 'control', 'gravity', 'magnet',
})

LEGENDARY_FRUITS = frozenset({
    'buddha', 'portal', 'rumble', 'lightning', 'blizzard', 'pain', 'phoenix',
    'sound', 'spider', 'love', 'quake', 'creation', 'barrier', 'eagle',
})

MYTHICAL_SWORDS = frozenset({
    'cursed dual katana', 'hallow scythe', 'true triple katana', 'dark blade',
    'triple dark blade', 'shark anchor', 'dragonheart',
})

MYTHICAL_GUNS = frozenset({
    'soul guitar', 'skull guitar', 'dragonstorm',
})

MYTHICAL_ACCESSORIES = frozenset({
    'dark coat', 'leviathan crown', 'leviathan shield', 'kitsune ribbon',
})

MYTHICAL_EQUIPMENT = MYTHICAL_SWORDS | MYTHICAL_GUNS | MYTHICAL_ACCESSORIES

MYTHICAL_MATERIALS = frozenset({
    'mirror fractal', 'leviathan heart', 'dragon egg', 'nightmare catcher',
})

MYTHICAL_ITEMS = MYTHICAL_EQUIPMENT | MYTHICAL_MATERIALS

WARDROBE_CATEGORY_TOKENS = (
    'wardrobe', 'skin', 'cosmetic', 'chromatic', 'aura', 'haki',
    'emote', 'title', 'boat', 'outfit', 'vanity', 'clothing',
    'avatar', 'decal', 'banner', 'trail', 'effect', 'scroll',
    'enchant', 'recipe', 'potion', 'consumable', 'gamepass',
    'bundle', 'crate', 'box', 'color', 'colour',
)

WARDROBE_EXACT_NAMES = frozenset({
    'pure red', 'snow white', 'winter sky', 'rainbow savior',
    'summer sky', 'orange soda', 'yellow sunshine', 'green lizard',
    'blue jeans', 'plump purple', 'hot pink', 'fiery rose',
    'absolute zero', 'heat wave', 'slimy green', 'bright yellow',
    'pink pig', 'red head', 'light pink', 'pure gold',
    'crimson kitsune', 'galaxy empyrean kitsune', 'galaxy empyrean',
    'ember dragon', 'eclipse', 'parrot eagle',
    'arcsteel magnet', 'runic fiend',
})

WARDROBE_NAME_PATTERNS = (
    ' skin', 'skin ', 'wardrobe', 'chromatic', 'aura color',
    'haki color', 'boat skin', 'cosmetic',
)

LEGENDARY_ITEMS = frozenset({
    'spikey trident', 'buddy sword', 'tushita', 'yama', 'rengoku', 'saber',
    'canvander', 'cavander', 'midnight blade', 'koko', 'pole (2nd form)',
    'pole v2', 'shisui', 'saddi', 'wando', 'bisento', 'gravity blade',
    'gravity cane', 'dragon trident', 'fox lamp', 'flail',
    'serpent bow', 'kabucha', 'acidum rifle', 'venom bow', 'bizarre revolver',
    'pale scarf', 'swan glasses', 'zebra cap', 'musketeer hat', 'ghoul mask',
    'pilot helmet', 'kitsune mask', 'terror jaw', 'dino hood', 't-rex skull',
    'valkyrie helm', 'holiday cloak',
})

_NOTIF_ACQUIRE_HINTS = (
    'stored', 'received', 'obtained', 'unlocked', 'earned', 'found',
    'picked up', 'dropped', 'reward', 'you got', 'guardou', 'recebeu', 'obteve',
)


def _norm(name: str) -> str:
    s = (name or '').strip().lower()
    s = re.sub(r'\s+', ' ', s)
    return s


def _strip_fruit_suffix(name: str) -> str:
    s = _norm(name)
    # Blox Fruits usa formatos como "Kitsune-Kitsune", "T-Rex-T-Rex", "Dough Fruit", "Dragon (West)-Dragon (West)"
    if '-' in s:
        mid = len(s) // 2
        if len(s) % 2 == 1 and s[mid] == '-' and s[:mid].strip() == s[mid + 1:].strip():
            s = s[:mid].strip()
        else:
            left, right = s.split('-', 1)
            if left.strip() == right.strip():
                s = left.strip()
    s = re.sub(r'\s+fruit$', '', s).strip()
    return s


def is_wardrobe_or_cosmetic(
    name: str,
    *,
    bucket: str = '',
    category: str = '',
) -> bool:
    """Identifica itens cosméticos/de visual do Wardrobe (skins, auras, chromatic, etc.)."""
    for meta in (bucket, category):
        low_meta = _norm(meta)
        if low_meta and any(tok in low_meta for tok in WARDROBE_CATEGORY_TOKENS):
            return True

    raw_n = _norm(name)
    if not raw_n:
        return False

    # Nunca bloqueia equipamentos/frutas oficiais quando bucket/category não é cosmético
    fruit_n = _strip_fruit_suffix(name)
    if raw_n in MYTHICAL_EQUIPMENT or raw_n in LEGENDARY_ITEMS:
        return False
    if fruit_n in MYTHICAL_FRUITS or fruit_n in LEGENDARY_FRUITS:
        if not any(pat in raw_n for pat in WARDROBE_NAME_PATTERNS):
            return False

    if raw_n in WARDROBE_EXACT_NAMES:
        return True
    if any(pat in raw_n for pat in WARDROBE_NAME_PATTERNS):
        return True
    return False


def classify_item_tier(
    name: str,
    *,
    bucket: str = '',
    rarity_num: Optional[float] = None,
) -> Optional[str]:
    """Classifica um item/fruta como 'mythical', 'legendary' ou None."""
    if is_wardrobe_or_cosmetic(name, bucket=bucket):
        return None

    if rarity_num is not None:
        if rarity_num >= 4:
            return 'mythical'
        if rarity_num >= 3:
            return 'legendary'

    raw_n = _norm(name)
    fruit_n = _strip_fruit_suffix(name)

    if fruit_n in MYTHICAL_FRUITS or raw_n in MYTHICAL_FRUITS:
        return 'mythical'
    if raw_n in MYTHICAL_ITEMS:
        return 'mythical'
    if any(m in raw_n for m in ('cursed dual katana', 'hallow scythe', 'true triple katana', 'shark anchor', 'skull guitar', 'soul guitar', 'dark coat', 'dragonheart', 'dragonstorm', 'mirror fractal', 'leviathan crown', 'leviathan shield', 'kitsune ribbon', 'leviathan heart')):
        return 'mythical'

    if fruit_n in LEGENDARY_FRUITS or raw_n in LEGENDARY_FRUITS:
        return 'legendary'
    if raw_n in LEGENDARY_ITEMS:
        return 'legendary'

    # Se é fruta física/armazenada desconhecida, sinaliza apenas se o nome bater nos catálogos acima
    if bucket == 'fruits':
        for mf in MYTHICAL_FRUITS:
            if re.search(r'\b' + re.escape(mf) + r'\b', fruit_n):
                return 'mythical'
        for lf in LEGENDARY_FRUITS:
            if re.search(r'\b' + re.escape(lf) + r'\b', fruit_n):
                return 'legendary'
    return None


def detect_loot_in_notification(text: str) -> Optional[Tuple[str, str]]:
    """Analisa uma notificação do PlayerGui.Notifications e retorna (tier, item_name) se relevante."""
    clean = re.sub(r'</?(?:font|b|i|u|s|stroke|uc|sc|br)\b[^>]*>', '', text or '', flags=re.I).strip()
    if not clean:
        return None
    low = _norm(clean)
    if not any(h in low for h in _NOTIF_ACQUIRE_HINTS):
        return None
    if any(tok in low for tok in ('wardrobe', 'skin', 'chromatic', 'aura color', 'haki color', 'cosmetic')):
        return None

    for item in MYTHICAL_ITEMS:
        if re.search(r'\b' + re.escape(item) + r'\b', low):
            return ('mythical', item.title())
    for fruit in MYTHICAL_FRUITS:
        if re.search(r'\b' + re.escape(fruit) + r'\b', low):
            return ('mythical', f'{fruit.title()} Fruit')
    for item in LEGENDARY_ITEMS:
        if re.search(r'\b' + re.escape(item) + r'\b', low):
            return ('legendary', item.title())
    for fruit in LEGENDARY_FRUITS:
        if re.search(r'\b' + re.escape(fruit) + r'\b', low):
            return ('legendary', f'{fruit.title()} Fruit')
    return None


@dataclass(frozen=True)
class WebhookConfig:
    enabled: bool = False
    url: str = ''
    url_file: str = 'data/webhook_url.txt'
    summary_interval_seconds: float = 1800.0
    notify_watchdog_events: bool = True
    notify_legendary: bool = True
    notify_level_milestones: bool = True
    mention_on_mythical: str = '@everyone'
    username: str = 'CloudBlue Watchdog'

    @classmethod
    def from_config(cls, raw: Dict[str, Any], *, root: Path) -> 'WebhookConfig':
        value = raw.get('webhook', {})
        if not isinstance(value, dict):
            return cls(enabled=False)
        fields = set(cls.__dataclass_fields__)
        filtered = {k: v for k, v in value.items() if k in fields}
        cfg = cls(**filtered)
        url = (cfg.url or '').strip()
        if not url and cfg.url_file:
            p = Path(cfg.url_file)
            if not p.is_absolute():
                p = root / p
            if p.is_file():
                try:
                    url = p.read_text(encoding='utf-8').strip().splitlines()[0].strip()
                except (OSError, IndexError):
                    url = ''
        if not url.startswith('https://discord.com/api/webhooks/') and not url.startswith('https://discordapp.com/api/webhooks/'):
            return cls(**{**filtered, 'enabled': False, 'url': ''})
        return cls(**{**filtered, 'url': url})


def _sea_label(place_id: Optional[str]) -> str:
    pid = str(place_id or '')
    if pid == '2753915549':
        return 'Sea 1'
    if pid in ('4442272183', '79091703265657'):
        return 'Sea 2'
    if pid in ('7449423635', '100117331123089'):
        return 'Sea 3'
    return f'Place {pid}' if pid else '?'


def _fmt_int(val: Optional[float]) -> str:
    if val is None:
        return '-'
    return f'{int(round(val)):,}'.replace(',', '.')


def _post_discord_payload(url: str, payload: Dict[str, Any], timeout: float = 10.0) -> int:
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        url,
        data=body,
        method='POST',
        headers={
            'Content-Type': 'application/json',
            'User-Agent': 'CloudBlueWatchdog/1.0',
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
            except (ValueError, TypeError):
                pass
            time.sleep(retry_after)
            with urllib.request.urlopen(req, timeout=timeout) as resp2:
                return int(resp2.status)
        raise


class DiscordNotifier:
    """Enfileira e envia embeds para o Discord em uma thread daemon sem travar o watchdog."""

    def __init__(
        self,
        cfg: WebhookConfig,
        *,
        sender_fn: Optional[Callable[[str, Dict[str, Any]], int]] = None,
        log_fn: Optional[Callable[[str], None]] = None,
        sync_mode: bool = False,
    ):
        self.cfg = cfg
        self._sender = sender_fn or (lambda u, p: _post_discord_payload(u, p, timeout=10.0))
        self._log = log_fn or (lambda _m: None)
        self._sync_mode = sync_mode
        self._q: 'queue.Queue[Optional[Dict[str, Any]]]' = queue.Queue(maxsize=64)
        self._worker: Optional[threading.Thread] = None
        if self.enabled and not sync_mode:
            self._worker = threading.Thread(target=self._run, name='discord-webhook', daemon=True)
            self._worker.start()

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.enabled and self.cfg.url)

    def _run(self) -> None:
        while True:
            payload = self._q.get()
            try:
                if payload is None:
                    return
                self._sender(self.cfg.url, payload)
                time.sleep(0.4)
            except Exception as err:
                self._log(f'Erro ao enviar webhook Discord: {err}')
            finally:
                self._q.task_done()

    def enqueue(self, payload: Dict[str, Any]) -> bool:
        if not self.enabled:
            return False
        full = dict(payload)
        full.setdefault('username', self.cfg.username)
        if self._sync_mode:
            try:
                self._sender(self.cfg.url, full)
                return True
            except Exception as err:
                self._log(f'Erro ao enviar webhook Discord: {err}')
                return False
        try:
            self._q.put_nowait(full)
            return True
        except queue.Full:
            self._log('Fila de webhook cheia; descartando evento antigo')
            return False

    def flush(self, timeout: float = 5.0) -> None:
        if not self.enabled or self._sync_mode:
            return
        deadline = time.monotonic() + timeout
        while not self._q.empty() and time.monotonic() < deadline:
            time.sleep(0.1)

    def stop(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            try:
                self._q.put_nowait(None)
            except queue.Full:
                pass
            self._worker.join(timeout=2.0)

    def _embed(self, title: str, description: str, color: int, fields: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        emb: Dict[str, Any] = {
            'title': title[:256],
            'description': description[:2000],
            'color': color,
            'timestamp': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
            'footer': {'text': 'CloudBlue Termux Watchdog'},
        }
        if fields:
            emb['fields'] = fields[:25]
        return emb

    def notify_startup(self, accounts: Dict[str, Dict[str, Any]], *, watchdog_pid: int) -> bool:
        lines = [f'• **{alias}** (`{cfg.get("username")}` / `{cfg.get("roblox_package")}`)' for alias, cfg in accounts.items()]
        emb = self._embed(
            '🟢 CloudBlue Watchdog iniciado',
            '\n'.join(lines),
            COLOR_INFO,
            fields=[
                {'name': 'PID Watchdog', 'value': str(watchdog_pid), 'inline': True},
                {'name': 'Resumo periódico', 'value': f'a cada {int(self.cfg.summary_interval_seconds // 60)} min', 'inline': True},
                {'name': 'Alertas ativos', 'value': 'Frutas/Itens Míticos & Lendários, Marcos, Restarts e Press & Hold', 'inline': False},
            ],
        )
        return self.enqueue({'embeds': [emb]})

    def notify_loot(
        self,
        *,
        alias: str,
        username: str,
        tier: str,
        item_name: str,
        category: str,
        source: str,
        detail: str = '',
        level: Optional[float] = None,
        place_id: Optional[str] = None,
    ) -> bool:
        is_myth = tier == 'mythical'
        if not is_myth and not self.cfg.notify_legendary:
            return False
        badge = '🔥 MÍTICO OBTIDO!' if is_myth else '⭐ Lendário / Item Obtido'
        color = COLOR_MYTHICAL if is_myth else COLOR_LEGENDARY
        desc = f'**{username}** (`{alias}`) conseguiu **{item_name}**!'
        if detail:
            desc += f'\n{detail}'
        fields = [
            {'name': 'Categoria', 'value': category, 'inline': True},
            {'name': 'Raridade', 'value': 'Mítico' if is_myth else 'Lendário', 'inline': True},
            {'name': 'Local', 'value': f'{_sea_label(place_id)} | Lv {_fmt_int(level)}', 'inline': True},
            {'name': 'Fonte', 'value': source, 'inline': True},
        ]
        payload: Dict[str, Any] = {'embeds': [self._embed(f'{badge} — {item_name}', desc, color, fields)]}
        if is_myth and self.cfg.mention_on_mythical:
            payload['content'] = self.cfg.mention_on_mythical
        return self.enqueue(payload)

    def notify_milestone(
        self,
        *,
        alias: str,
        username: str,
        title: str,
        detail: str,
        level: Optional[float] = None,
        beli: Optional[float] = None,
        fragments: Optional[float] = None,
        place_id: Optional[str] = None,
    ) -> bool:
        if not self.cfg.notify_level_milestones:
            return False
        emb = self._embed(
            f'🏆 {title}',
            f'**{username}** (`{alias}`): {detail}',
            COLOR_SUCCESS,
            fields=[
                {'name': 'Level', 'value': _fmt_int(level), 'inline': True},
                {'name': 'Beli', 'value': _fmt_int(beli), 'inline': True},
                {'name': 'Fragments', 'value': _fmt_int(fragments), 'inline': True},
                {'name': 'Sea', 'value': _sea_label(place_id), 'inline': True},
            ],
        )
        return self.enqueue({'embeds': [emb]})

    def notify_watchdog_event(
        self,
        *,
        alias: str,
        username: str,
        event_title: str,
        reason: str,
        severity: str = 'warn',
        extra_fields: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        if not self.cfg.notify_watchdog_events:
            return False
        color = {
            'success': COLOR_SUCCESS,
            'error': COLOR_ERROR,
            'info': COLOR_INFO,
        }.get(severity, COLOR_WARN)
        emb = self._embed(
            event_title,
            f'**{username}** (`{alias}`)\nMotivo: `{reason}`',
            color,
            fields=extra_fields,
        )
        return self.enqueue({'embeds': [emb]})

    def notify_periodic_summary(
        self,
        *,
        accounts_status: Dict[str, Dict[str, Any]],
        period_deltas: Dict[str, str],
        memory: Dict[str, Any],
    ) -> bool:
        fields: List[Dict[str, Any]] = []
        for alias, info in accounts_status.items():
            user = info.get('username') or alias
            state = info.get('state') or '?'
            lvl = _fmt_int(info.get('level'))
            beli = _fmt_int(info.get('beli'))
            frags = _fmt_int(info.get('fragments'))
            sea = _sea_label(info.get('place_id'))
            mission = info.get('kaitun_mission') or info.get('kaitun_engine') or '-'
            inv_ok = '✅' if info.get('inventory_ok') else '⚠️'
            delta_txt = period_deltas.get(alias) or 'sem variação'
            val = (
                f'Estado: `{state}` | {sea} | Inv: {inv_ok}\n'
                f'Lv **{lvl}** | Beli **{beli}** | Frags **{frags}**\n'
                f'Período: {delta_txt}\n'
                f'Missão: `{str(mission)[:80]}`\n'
                f'Restarts: `{info.get("restarts_total", 0)}` | Challenges: `{info.get("challenges_total", 0)}`'
            )
            fields.append({'name': f'{alias} — {user}', 'value': val[:1024], 'inline': False})

        mem_txt = (
            f'RAM CloudBlue: **{memory.get("rss_mb", "?")} / {memory.get("ram_limit_mb", "?")} MB**'
            if memory
            else 'RAM CloudBlue: indisponível'
        )
        emb = self._embed('📊 Resumo CloudBlue', mem_txt, COLOR_INFO, fields=fields)
        return self.enqueue({'embeds': [emb]})

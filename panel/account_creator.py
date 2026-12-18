"""Criador integrado de contas Roblox (100% Python 3.9+ stdlib, sem Playwright).

Gerencia:
- Geração de usuário, senha forte e data de nascimento adulta.
- Leitura IMAP SSL (smakmail / chetkomail / plovmail) para código de 6 dígitos ou link Roblox.
- Parser de fila de e-mails em texto, CSV/TSV, JSON e planilhas .xlsx (stdlib zipfile + XML).
- Roteamento automático ao concluir:
  - Com cookie .ROBLOSECURITY -> salva direto em `accounts` com status `estoque` (pronta pra VM puxar).
  - Sem cookie -> salva em `new_accounts` até receber cookie e ser promovida para `estoque`.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import datetime as dt
import email as stdlib_email
from email.header import decode_header
import imaplib
import io
import json
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import string
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple, Union
import unicodedata
from urllib.parse import quote, urlparse
import xml.etree.ElementTree as ET
import zipfile

from panel.chrome_bridge import ChromeBridgeManager, is_allowed_roblox_url
from panel.store import AccountStore, TZ

_PREFIXES = (
    'bruno', 'lucas', 'pedro', 'rafa', 'caio', 'enzo', 'kairo', 'thiago',
    'vini', 'davi', 'igor', 'luan', 'mateus', 'leo', 'theo', 'gael',
    'nando', 'andre', 'gustavo', 'murilo', 'erick', 'kaua', 'breno', 'henrique',
)
_SUFFIXES = (
    'vibe', 'craft', 'dash', 'play', 'zen', 'rush', 'pulse', 'core',
    'wave', 'star', 'blox', 'grid', 'nova', 'spark', 'sky', 'mint',
    'frost', 'bolt', 'zone', 'quest', 'peak', 'flow', 'byte', 'arc',
)

_MONTHS_PT = (
    'Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun',
    'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez',
)

_ROBLOX_USERNAME_RE = re.compile(r'^(?!_)(?!.*_$)[A-Za-z0-9]+(?:_[A-Za-z0-9]+)?$')
_TICKET_URL_RE = re.compile(r'https://www\.roblox\.com/account/settings/verify-email\?ticket=[^\s"\'<>)]+', re.IGNORECASE)
_ANY_ROBLOX_VERIFY_URL_RE = re.compile(
    r'https://(?:www\.)?roblox\.com/[^\s"\'<>)]*(?:verify|ticket|confirm)[^\s"\'<>)]*',
    re.IGNORECASE,
)
_CODE_CONTEXT_RE = re.compile(
    r'(?:code|codigo|c[oó]digo|otp|pin|verification|verificacao|verifica[cç][aã]o|enter)[^0-9]{0,40}\b(\d{6})\b',
    re.IGNORECASE,
)
_BARE_SIX_DIGITS_RE = re.compile(r'(?<!\d)(\d{6})(?!\d)')
_HTML_TAG_RE = re.compile(r'<[^>]+>')
_WARNING_COOKIE_RE = re.compile(r'(_\|WARNING:-DO-NOT-SHARE-THIS\.--[^\s;,"\']+)')
_ROBLOSECURITY_KV_RE = re.compile(r'\.ROBLOSECURITY\s*=\s*([^\s;,"\']+)', re.IGNORECASE)
_CELL_COL_RE = re.compile(r'^([A-Za-z]+)')

PROVIDER_IMAP_HOSTS: Dict[str, str] = {
    'smakmail': 'imap.smakmail.com',
    'chetkomail': 'imap.smakmail.com',
    'plovmail': 'imap.plovmail.com',
}

DEFAULT_ROBLOX_SIGNUP_URL = 'https://www.roblox.com/CreateAccount'
DEFAULT_ROBLOX_ACCOUNT_SETTINGS_URL = 'https://www.roblox.com/my/account#!/info'
MAX_AUTOPILOT_USERNAME_RETRIES = 6


def _now_iso() -> str:
    return dt.datetime.now(TZ).isoformat(timespec='seconds')


class ImapReadError(RuntimeError):
    pass


@dataclass(frozen=True)
class VerificationArtifact:
    code: Optional[str]
    verify_url: Optional[str]
    subject: str = ''
    sender: str = ''
    raw_uid: str = ''


def is_valid_roblox_username(username: str) -> bool:
    return 3 <= len(username) <= 20 and bool(_ROBLOX_USERNAME_RE.match(username))


def generate_roblox_username() -> str:
    prefix = secrets.choice(_PREFIXES)
    suffix = secrets.choice(_SUFFIXES)
    digits = f'{secrets.randbelow(9000) + 1000}'
    sep = '_' if secrets.randbelow(3) == 0 else ''
    if sep:
        candidate = f'{prefix.capitalize()}{sep}{suffix}{digits}'
    else:
        candidate = f'{prefix.capitalize()}{suffix.capitalize()}{digits}'
    if len(candidate) > 20:
        candidate = candidate[:20].rstrip('_')
    return candidate


def generate_roblox_password(length: int = 14, *, avoid_substring: str = '') -> str:
    target_len = max(12, length)
    upper = string.ascii_uppercase
    lower = string.ascii_lowercase
    digits = string.digits
    symbols = '!@#$%&*_-'
    pool = upper + lower + digits + symbols
    avoid_low = avoid_substring.strip().lower()

    for _ in range(25):
        chars = [
            secrets.choice(upper),
            secrets.choice(lower),
            secrets.choice(digits),
            secrets.choice(symbols),
        ] + [secrets.choice(pool) for _ in range(target_len - 4)]
        secrets.SystemRandom().shuffle(chars)
        pwd = ''.join(chars)
        if not avoid_low or len(avoid_low) < 3 or avoid_low not in pwd.lower():
            return pwd
    return ''.join(secrets.choice(pool) for _ in range(target_len))


def generate_birth_date_str() -> str:
    year = 1998 + secrets.randbelow(7)
    month = 1 + secrets.randbelow(12)
    day = 1 + secrets.randbelow(28)
    return f'{day:02d}/{month:02d}/{year}'


def format_birth_date_human(birth_str: str) -> str:
    m = re.match(r'^(\d{2})/(\d{2})/(\d{4})$', (birth_str or '').strip())
    if not m:
        return birth_str or ''
    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if 1 <= month <= 12:
        return f'{_MONTHS_PT[month - 1]} {day:02d}, {year}'
    return birth_str


def extract_roblosecurity_cookie(raw_value: str) -> str:
    """Extrai o valor `.ROBLOSECURITY` a partir de cookie cru, cabeçalho `Cookie:` ou combo `u:p:cookie`."""
    text = (raw_value or '').strip()
    if not text:
        return ''
    m = _WARNING_COOKIE_RE.search(text)
    if m:
        return m.group(1).strip()
    m_kv = _ROBLOSECURITY_KV_RE.search(text)
    if m_kv:
        return m_kv.group(1).strip()
    return text.strip('\r\n ')


def extract_roblox_verification(subject: str, body: str) -> Tuple[Optional[str], Optional[str]]:
    plain = _HTML_TAG_RE.sub(' ', body or '')
    combined = f'{subject or ""}\n{plain}'

    url_match = _TICKET_URL_RE.search(body or '') or _TICKET_URL_RE.search(combined)
    if not url_match:
        url_match = _ANY_ROBLOX_VERIFY_URL_RE.search(body or '')
    verify_url = url_match.group(0).rstrip('.,;"\'') if url_match else None

    code_match = _CODE_CONTEXT_RE.search(combined)
    code = code_match.group(1) if code_match else None
    if not code:
        for m in _BARE_SIX_DIGITS_RE.finditer(combined):
            candidate = m.group(1)
            if candidate not in {'000000', '111111', '123456'}:
                code = candidate
                break
    return code, verify_url


def copy_to_macos_clipboard(text: str) -> bool:
    if not text or sys.platform != 'darwin':
        return False
    try:
        proc = subprocess.run(
            ['/usr/bin/pbcopy'],
            input=text.encode('utf-8'),
            capture_output=True,
            timeout=3,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def open_url_in_default_browser(url: str) -> bool:
    clean = (url or '').strip()
    parsed = urlparse(clean)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return False
    if sys.platform != 'darwin':
        return False
    try:
        proc = subprocess.run(
            ['/usr/bin/open', clean],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _decode_mime_header(raw_val: Optional[str]) -> str:
    if not raw_val:
        return ''
    out: List[str] = []
    for chunk, charset in decode_header(raw_val):
        if isinstance(chunk, bytes):
            out.append(chunk.decode(charset or 'utf-8', errors='replace'))
        else:
            out.append(str(chunk))
    return ''.join(out)


def _extract_email_parts(raw_bytes: bytes) -> Tuple[str, str, str]:
    msg = stdlib_email.message_from_bytes(raw_bytes)
    parts = msg.walk() if msg.is_multipart() else [msg]
    text_chunks: List[str] = []
    html_chunks: List[str] = []
    for part in parts:
        ctype = (part.get_content_type() or '').lower()
        if ctype not in ('text/plain', 'text/html'):
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        decoded = payload.decode(part.get_content_charset() or 'utf-8', errors='replace')
        if ctype == 'text/plain':
            text_chunks.append(decoded)
        else:
            html_chunks.append(decoded)
    body = '\n'.join(text_chunks) if text_chunks else '\n'.join(html_chunks)
    return _decode_mime_header(msg.get('From')), _decode_mime_header(msg.get('Subject')), body


def _list_priority_folders(client: Any) -> List[str]:
    folders = ['INBOX']
    try:
        typ, data = client.list()
    except Exception:
        return folders
    if typ != 'OK' or not data:
        return folders
    discovered: List[str] = []
    for entry in data:
        line = entry.decode('utf-8', errors='replace') if isinstance(entry, bytes) else str(entry)
        m = re.search(r'\([^)]*\)\s+(?:"[^"]*"|NIL)\s+("?.*"?)$', line.strip())
        if m:
            name = m.group(1).strip().strip('"')
            if name and name not in discovered:
                discovered.append(name)
    for name in discovered:
        low = name.lower()
        if name != 'INBOX' and any(tag in low for tag in ('spam', 'junk', 'lixo', 'спам')):
            folders.append(name)
    return folders


def _search_roblox_uids(client: Any, *, max_uids: int = 12) -> List[bytes]:
    try:
        typ, data = client.uid('SEARCH', None, 'FROM "roblox"')
        if typ == 'OK' and data and data[0]:
            return data[0].split()[-max_uids:]
    except Exception:
        pass
    typ, data = client.uid('SEARCH', None, 'ALL')
    if typ != 'OK' or not data or not data[0]:
        return []
    return data[0].split()[-max_uids:]


def _build_ssl_context() -> ssl.SSLContext:
    try:
        import certifi  # type: ignore[import-not-found]
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


class ImapVerificationReader:
    """Leitor IMAP SSL stdlib (usa certifi se disponível, sem dependência obrigatória)."""

    def __init__(
        self,
        *,
        default_host: str = 'imap.smakmail.com',
        port: int = 993,
        timeout: float = 12.0,
        imap_factory: Optional[Callable[[str, int, float, ssl.SSLContext], Any]] = None,
    ) -> None:
        self._default_host = default_host
        self._port = port
        self._timeout = timeout
        self._factory = imap_factory or (lambda h, p, t, ctx: imaplib.IMAP4_SSL(h, p, timeout=t, ssl_context=ctx))

    def _resolve_host(self, provider: str, email_address: str = '') -> str:
        key = (provider or '').strip().lower()
        if key in PROVIDER_IMAP_HOSTS:
            return PROVIDER_IMAP_HOSTS[key]
        if '@' in (email_address or ''):
            domain = email_address.rsplit('@', 1)[1].strip().lower()
            for p_key, host in PROVIDER_IMAP_HOSTS.items():
                if p_key in domain:
                    return host
        return self._default_host

    def _connect(self, email_address: str, password: str, *, provider: str = 'smakmail') -> Any:
        ctx = _build_ssl_context()
        host = self._resolve_host(provider, email_address)
        client = self._factory(host, self._port, self._timeout, ctx)
        typ, data = client.login(email_address.strip(), password.strip())
        if typ != 'OK':
            raise ImapReadError(f'Login IMAP recusado ({typ}): {data}')
        return client

    def fetch_latest_verification(
        self,
        email_address: str,
        password: str,
        *,
        provider: str = 'smakmail',
        ignore_uids: Optional[Set[str]] = None,
    ) -> Optional[VerificationArtifact]:
        ignored = ignore_uids or set()
        client = None
        try:
            client = self._connect(email_address, password, provider=provider)
            for folder in _list_priority_folders(client):
                quoted = f'"{folder}"' if ' ' in folder and not folder.startswith('"') else folder
                sel_typ, _ = client.select(quoted, readonly=True)
                if sel_typ != 'OK':
                    continue
                uids = _search_roblox_uids(client)
                if not uids:
                    continue
                for uid_bytes in reversed(uids):
                    uid_key = f'{folder}:{uid_bytes.decode("ascii", errors="replace")}'
                    if uid_key in ignored:
                        continue
                    typ, fetched = client.uid('FETCH', uid_bytes, '(BODY.PEEK[])')
                    if typ != 'OK' or not fetched:
                        continue
                    raw_msg = next(
                        (
                            bytes(item[1])
                            for item in fetched
                            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray))
                        ),
                        None,
                    )
                    if not raw_msg:
                        continue
                    sender, subject, body = _extract_email_parts(raw_msg)
                    low = f'{sender}\n{subject}\n{body}'.lower()
                    if 'roblox' not in low:
                        continue
                    code, verify_url = extract_roblox_verification(subject, body)
                    if code or verify_url:
                        return VerificationArtifact(
                            code=code,
                            verify_url=verify_url,
                            subject=subject,
                            sender=sender,
                            raw_uid=uid_key,
                        )
            return None
        finally:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass

    def poll_for_verification(
        self,
        email_address: str,
        password: str,
        *,
        provider: str = 'smakmail',
        timeout_seconds: int = 90,
        interval_seconds: int = 4,
        ignore_uids: Optional[Set[str]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Optional[VerificationArtifact]:
        deadline = time.monotonic() + max(1, timeout_seconds)
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return None
            artifact = self.fetch_latest_verification(
                email_address,
                password,
                provider=provider,
                ignore_uids=ignore_uids,
            )
            if artifact is not None:
                return artifact
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            wait_s = min(interval_seconds, remaining)
            if cancel_event is not None:
                if cancel_event.wait(wait_s):
                    return None
            else:
                time.sleep(wait_s)


def _norm_header(value: Any) -> str:
    text = unicodedata.normalize('NFKD', str(value or '').strip().lower())
    return ''.join(ch for ch in text if not unicodedata.combining(ch))


def _parse_numeric_id(raw_id: Any) -> Optional[int]:
    text = str(raw_id or '').strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        try:
            num = float(text)
            return int(num) if num.is_integer() else None
        except ValueError:
            return None


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord('A') + 1)
    return max(0, idx - 1)


def _xlsx_local_name(tag: str) -> str:
    return tag.rsplit('}', 1)[-1] if '}' in tag else tag


def _read_xlsx_first_sheet_rows(raw_bytes: bytes) -> List[List[str]]:
    """Lê as linhas da primeira aba de um arquivo .xlsx usando apenas zipfile + xml.etree."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as err:
        raise ValueError('Arquivo .xlsx inválido ou corrompido') from err

    with zf:
        names = set(zf.namelist())
        shared_strings: List[str] = []
        if 'xl/sharedStrings.xml' in names:
            sst_root = ET.fromstring(zf.read('xl/sharedStrings.xml'))
            for si in sst_root:
                if _xlsx_local_name(si.tag) != 'si':
                    continue
                pieces = [el.text or '' for el in si.iter() if _xlsx_local_name(el.tag) == 't']
                shared_strings.append(''.join(pieces))

        sheet_target = 'xl/worksheets/sheet1.xml'
        if 'xl/workbook.xml' in names and 'xl/_rels/workbook.xml.rels' in names:
            try:
                wb_root = ET.fromstring(zf.read('xl/workbook.xml'))
                rels_root = ET.fromstring(zf.read('xl/_rels/workbook.xml.rels'))
                rel_map: Dict[str, str] = {}
                for rel in rels_root:
                    if _xlsx_local_name(rel.tag) == 'Relationship':
                        rid = rel.attrib.get('Id')
                        tgt = rel.attrib.get('Target')
                        if rid and tgt:
                            rel_map[rid] = tgt.lstrip('/')
                for elem in wb_root.iter():
                    if _xlsx_local_name(elem.tag) == 'sheet':
                        rid = next((v for k, v in elem.attrib.items() if k.endswith('id')), None)
                        if rid and rid in rel_map:
                            cand = rel_map[rid]
                            if not cand.startswith('xl/'):
                                cand = 'xl/' + cand
                            if cand in names:
                                sheet_target = cand
                            break
            except Exception:
                pass

        if sheet_target not in names:
            sheets = sorted(n for n in names if n.startswith('xl/worksheets/') and n.endswith('.xml'))
            if not sheets:
                raise ValueError('Nenhuma planilha encontrada no arquivo .xlsx')
            sheet_target = sheets[0]

        sheet_root = ET.fromstring(zf.read(sheet_target))
        rows_out: List[List[str]] = []
        for row_el in sheet_root.iter():
            if _xlsx_local_name(row_el.tag) != 'row':
                continue
            row_map: Dict[int, str] = {}
            next_col = 0
            for cell in row_el:
                if _xlsx_local_name(cell.tag) != 'c':
                    continue
                ref = cell.attrib.get('r', '')
                m = _CELL_COL_RE.match(ref)
                col_idx = _col_letters_to_index(m.group(1)) if m else next_col
                next_col = col_idx + 1
                ctype = cell.attrib.get('t', '')
                val = ''
                if ctype == 's':
                    v_el = next((ch for ch in cell if _xlsx_local_name(ch.tag) == 'v'), None)
                    if v_el is not None and v_el.text is not None:
                        try:
                            val = shared_strings[int(v_el.text.strip())]
                        except (ValueError, IndexError):
                            val = ''
                elif ctype == 'inlineStr':
                    val = ''.join(el.text or '' for el in cell.iter() if _xlsx_local_name(el.tag) == 't')
                else:
                    v_el = next((ch for ch in cell if _xlsx_local_name(ch.tag) == 'v'), None)
                    if v_el is not None and v_el.text is not None:
                        raw_v = v_el.text.strip()
                        # Remove ".0" de IDs numéricos salvos como float no Excel
                        if ctype == '' and raw_v.endswith('.0') and raw_v[:-2].isdigit():
                            raw_v = raw_v[:-2]
                        val = raw_v
                row_map[col_idx] = val.strip()
            if row_map:
                max_c = max(row_map)
                rows_out.append([row_map.get(i, '') for i in range(max_c + 1)])
        return rows_out


def parse_email_queue_xlsx(
    source: Union[bytes, Path],
    *,
    min_email_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Extrai e-mails (`email_id`, `email`, `password`, `provider`) de um .xlsx sem openpyxl."""
    raw_bytes = source.read_bytes() if isinstance(source, Path) else bytes(source)
    rows = _read_xlsx_first_sheet_rows(raw_bytes)
    if not rows:
        return []

    first = rows[0]
    cols: Dict[str, int] = {}
    for idx, val in enumerate(first):
        norm = _norm_header(val)
        if norm:
            cols[norm] = idx

    if 'email' in cols and ('senha' in cols or 'password' in cols):
        email_col = cols['email']
        pwd_col = cols.get('senha', cols.get('password', -1))
        id_col = cols.get('id', cols.get('id_email'))
        prov_col = cols.get('provedor', cols.get('provider'))
        data_rows = rows[1:]
    elif len(first) >= 3 and '@' in first[1] and first[2]:
        id_col, email_col, pwd_col = 0, 1, 2
        prov_col = 3 if len(first) >= 4 else None
        data_rows = rows
    elif len(first) >= 2 and '@' in first[0] and first[1]:
        id_col, email_col, pwd_col = None, 0, 1
        prov_col = 2 if len(first) >= 3 else None
        data_rows = rows
    else:
        raise ValueError('Planilha .xlsx sem colunas reconhecíveis de Email e Senha')

    entries: List[Dict[str, Any]] = []
    for row_idx, r in enumerate(data_rows, start=1):
        def _at(c: Optional[int]) -> str:
            if c is None or c < 0 or c >= len(r):
                return ''
            return str(r[c] or '').strip()

        email_addr = _at(email_col)
        pwd = _at(pwd_col)
        if not email_addr or '@' not in email_addr or not pwd:
            continue
        email_id = _at(id_col) or str(row_idx)
        if min_email_id is not None:
            num_id = _parse_numeric_id(email_id)
            if num_id is None or num_id < min_email_id:
                continue
        provider = _at(prov_col) or 'smakmail'
        entries.append({
            'email_id': email_id,
            'email': email_addr,
            'password': pwd,
            'provider': provider,
        })
    return entries


def parse_email_queue_text(
    text: str,
    *,
    min_email_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Interpreta texto colado (`id|email|senha|provedor`, `email:senha`, TSV, CSV ou JSON)."""
    raw = (text or '').strip()
    if not raw:
        return []
    if raw.startswith('[') or raw.startswith('{'):
        loaded = json.loads(raw)
        raw_items = [loaded] if isinstance(loaded, dict) else ([x for x in loaded if isinstance(x, dict)] if isinstance(loaded, list) else [])
        out: List[Dict[str, Any]] = []
        for item in raw_items:
            eid = str(item.get('email_id') or '').strip()
            if min_email_id is not None:
                num_id = _parse_numeric_id(eid)
                if num_id is None or num_id < min_email_id:
                    continue
            out.append(item)
        return out

    entries: List[Dict[str, Any]] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith('#'):
            continue
        sep = '\t' if '\t' in s else ('|' if '|' in s else (';' if ';' in s else (',' if ',' in s else ':')))
        parts = [p.strip() for p in s.split(sep)]
        if len(parts) < 2:
            continue
        entry: Optional[Dict[str, Any]] = None
        if '@' in parts[0]:
            entry = {
                'email_id': '',
                'email': parts[0],
                'password': parts[1],
                'provider': parts[2] if len(parts) >= 3 and parts[2] else 'smakmail',
            }
        elif len(parts) >= 3 and '@' in parts[1]:
            entry = {
                'email_id': parts[0],
                'email': parts[1],
                'password': parts[2],
                'provider': parts[3] if len(parts) >= 4 and parts[3] else 'smakmail',
            }
        if entry is None:
            continue
        if min_email_id is not None:
            num_id = _parse_numeric_id(entry['email_id'])
            if num_id is None or num_id < min_email_id:
                continue
        entries.append(entry)
    return entries


def _default_local_source_specs() -> List[Tuple[str, str, str, Path]]:
    home = Path.home()
    return [
        (
            'cloudblue_sqlite',
            'Fila SQLite do Painel CloudBlue (:8787)',
            'sqlite',
            home / 'Documents' / 'CONTROLE VSPHONE' / 'CONTROLE_CLOUDBLUE' / 'painel_contas' / 'data' / 'contas_cloudblue.sqlite',
        ),
        (
            'resseler_xlsx',
            'Planilha emails_500_a_1000.xlsx (Resseler_Planejamento)',
            'xlsx',
            home / 'Documents' / 'Resseler_Planejamento' / '.private' / 'emails_500_a_1000.xlsx',
        ),
        (
            'appsmith_xlsx',
            'Planilha emails_500_a_1000.xlsx (Appsmith/criador_contas)',
            'xlsx',
            home / 'Desktop' / 'Appsmith' / 'criador_contas' / '.private' / 'emails_500_a_1000.xlsx',
        ),
    ]


def _read_sqlite_queue_readonly(path: Path, *, min_email_id: Optional[int] = None) -> List[Dict[str, Any]]:
    uri = f'file:{quote(str(path))}?mode=ro'
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT email_id, email, password, provider
            FROM email_queue
            WHERE status = 'available'
            ORDER BY
                CASE WHEN email_id GLOB '[0-9]*' THEN 0 ELSE 1 END,
                CAST(email_id AS INTEGER) ASC,
                id ASC
            """
        ).fetchall()
    finally:
        conn.close()

    entries: List[Dict[str, Any]] = []
    for r in rows:
        eid = str(r['email_id'] or '').strip()
        if min_email_id is not None:
            num_id = _parse_numeric_id(eid)
            if num_id is None or num_id < min_email_id:
                continue
        entries.append({
            'email_id': eid,
            'email': str(r['email'] or '').strip(),
            'password': str(r['password'] or '').strip(),
            'provider': str(r['provider'] or 'smakmail').strip() or 'smakmail',
        })
    return entries


def discover_local_email_sources(
    specs: Optional[Iterable[Tuple[str, str, str, Path]]] = None,
) -> List[Dict[str, Any]]:
    """Lista fontes locais de e-mail existentes no Mac (somente leitura) para importação em 1 clique."""
    found: List[Dict[str, Any]] = []
    for src_id, label, kind, path in (specs if specs is not None else _default_local_source_specs()):
        if not path.is_file():
            continue
        count: Optional[int] = None
        try:
            if kind == 'sqlite':
                count = len(_read_sqlite_queue_readonly(path))
            elif kind == 'xlsx':
                count = len(parse_email_queue_xlsx(path))
        except Exception:
            count = None
        found.append({
            'id': src_id,
            'label': label,
            'kind': kind,
            'path': str(path),
            'available_count': count,
        })
    return found


def load_entries_from_local_source(
    source_id: str,
    *,
    min_email_id: Optional[int] = None,
    specs: Optional[Iterable[Tuple[str, str, str, Path]]] = None,
) -> List[Dict[str, Any]]:
    target = (source_id or '').strip()
    for src_id, _label, kind, path in (specs if specs is not None else _default_local_source_specs()):
        if src_id != target:
            continue
        if not path.is_file():
            raise ValueError(f'Fonte local não encontrada: {path}')
        if kind == 'sqlite':
            return _read_sqlite_queue_readonly(path, min_email_id=min_email_id)
        if kind == 'xlsx':
            return parse_email_queue_xlsx(path, min_email_id=min_email_id)
        raise ValueError(f'Tipo de fonte não suportado: {kind}')
    raise ValueError(f'Fonte local desconhecida: {source_id!r}')


def decode_xlsx_base64(raw_b64: str, *, min_email_id: Optional[int] = None) -> List[Dict[str, Any]]:
    clean = (raw_b64 or '').strip()
    if ',' in clean and clean.lower().startswith('data:'):
        clean = clean.split(',', 1)[1]
    try:
        data = base64.b64decode(clean)
    except Exception as err:
        raise ValueError('Base64 do arquivo .xlsx inválido') from err
    return parse_email_queue_xlsx(data, min_email_id=min_email_id)


@dataclass
class _CreatorDraft:
    queue_id: Optional[int]
    email_id: str
    email: str
    email_password: str
    provider: str
    remaining: int
    username: str
    password: str
    birth_date: str
    draft_id: str = field(default_factory=lambda: secrets.token_hex(6))
    revision: int = 1
    code: str = ''
    verify_url: str = ''
    seen_uids: Set[str] = field(default_factory=set)


@dataclass
class _AutopilotState:
    enabled: bool = False
    phase: str = 'idle'
    detail: str = 'Piloto automático desligado.'
    verify_email: bool = True
    auto_continue: bool = True
    run_id: str = ''
    draft_id: str = ''
    username_retries: int = 0
    completed_in_run: int = 0
    email_submitted: bool = False
    email_verified: bool = False
    last_error: str = ''
    started_at: str = ''
    updated_at: str = ''

    def to_dict(self) -> Dict[str, Any]:
        return {
            'enabled': self.enabled,
            'phase': self.phase,
            'detail': self.detail,
            'verify_email': self.verify_email,
            'auto_continue': self.auto_continue,
            'run_id': self.run_id,
            'draft_id': self.draft_id,
            'username_retries': self.username_retries,
            'completed_in_run': self.completed_in_run,
            'email_submitted': self.email_submitted,
            'email_verified': self.email_verified,
            'last_error': self.last_error,
            'started_at': self.started_at,
            'updated_at': self.updated_at,
        }


class EmbeddedCreatorManager:
    """Controlador thread-safe do criador de contas embutido no Painel VSPhone (:8788)."""

    def __init__(
        self,
        store: AccountStore,
        *,
        imap_reader: Optional[ImapVerificationReader] = None,
        imap_poll_timeout: int = 90,
        imap_poll_interval: int = 4,
        clipboard_fn: Optional[Callable[[str], bool]] = None,
        open_url_fn: Optional[Callable[[str], bool]] = None,
        bridge: Optional[ChromeBridgeManager] = None,
    ) -> None:
        self._store = store
        self._imap = imap_reader or ImapVerificationReader()
        self._imap_timeout = max(5, int(imap_poll_timeout))
        self._imap_interval = max(1, int(imap_poll_interval))
        self._clipboard_fn = clipboard_fn or copy_to_macos_clipboard
        self._open_url_fn = open_url_fn or open_url_in_default_browser
        self._bridge = bridge
        self._lock = threading.RLock()
        self._skip_ids: Set[int] = set()
        self._draft: Optional[_CreatorDraft] = None
        self._imap_busy = False
        self._imap_cancel = threading.Event()
        self._status = 'Pronto'
        self._status_kind = ''
        self._saved_session_count = 0
        self._saved_stock_count = 0
        self._saved_new_count = 0
        self._last_saved: Optional[Dict[str, Any]] = None
        self._autopilot = _AutopilotState()
        self._finalizing_draft_id: str = ''
        if self._bridge is not None:
            self._bridge.add_cookie_listener(self._on_bridge_fresh_cookie)
        self._ensure_draft_locked()

    def _ensure_draft_locked(self, *, status: Optional[str] = None, status_kind: str = '') -> None:
        if self._draft is not None:
            return
        self._load_next_locked(status=status, status_kind=status_kind)

    def _load_next_locked(self, *, status: Optional[str] = None, status_kind: str = '') -> None:
        self._imap_cancel.set()
        self._imap_cancel = threading.Event()
        self._imap_busy = False

        item, remaining = self._store.peek_next_queue_email(skip_ids=self._skip_ids)
        if item is None:
            self._draft = None
            self._status = status or 'Fila de e-mails vazia. Importe e-mails no Painel ou crie sem e-mail.'
            self._status_kind = status_kind
            return

        username = generate_roblox_username()
        password = generate_roblox_password(avoid_substring=username)
        birth = generate_birth_date_str()
        self._draft = _CreatorDraft(
            queue_id=item['id'],
            email_id=item['email_id'] or str(item['id']),
            email=item['email'],
            email_password=item['password'],
            provider=item['provider'] or 'smakmail',
            remaining=remaining,
            username=username,
            password=password,
            birth_date=birth,
        )
        self._status = status or f'Conta #{self._draft.email_id} pronta para criar no seu navegador.'
        self._status_kind = status_kind

    def _create_standalone_draft_locked(self) -> None:
        self._imap_cancel.set()
        self._imap_cancel = threading.Event()
        self._imap_busy = False
        username = generate_roblox_username()
        password = generate_roblox_password(avoid_substring=username)
        birth = generate_birth_date_str()
        self._draft = _CreatorDraft(
            queue_id=None,
            email_id='avulsa',
            email='',
            email_password='',
            provider='',
            remaining=0,
            username=username,
            password=password,
            birth_date=birth,
        )
        self._status = 'Credenciais avulsas geradas (sem e-mail da fila).'
        self._status_kind = 'ok'

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            self._ensure_draft_locked()
            return self._state_unlocked()

    def _state_unlocked(self) -> Dict[str, Any]:
        counts = self._store.count_queue_emails()
        new_acc_total = self._store.count_new_accounts()
        d = self._draft
        base: Dict[str, Any] = {
            'queue_available': counts['available'],
            'queue_used': counts['used'],
            'new_accounts_total': new_acc_total,
            'skipped_count': len(self._skip_ids),
            'saved_session_count': self._saved_session_count,
            'saved_stock_count': self._saved_stock_count,
            'saved_new_count': self._saved_new_count,
            'last_saved': dict(self._last_saved) if self._last_saved else None,
            'status': self._status,
            'status_kind': self._status_kind,
            'signup_url': DEFAULT_ROBLOX_SIGNUP_URL,
            'settings_url': DEFAULT_ROBLOX_ACCOUNT_SETTINGS_URL,
            'autopilot': self._autopilot.to_dict(),
            'bridge': self._bridge.get_status(include_cookie=True) if self._bridge is not None else {
                'connected': False,
                'has_fresh_cookie': False,
                'cookie_length': 0,
                'fresh_cookie': '',
            },
        }
        if d is None:
            return {
                **base,
                'has_draft': False,
                'imap_busy': False,
            }
        return {
            **base,
            'has_draft': True,
            'draft_id': d.draft_id,
            'revision': d.revision,
            'has_email': bool(d.email),
            'queue_id': d.queue_id,
            'email_id': d.email_id,
            'email': d.email,
            'provider': d.provider,
            'username': d.username,
            'password': d.password,
            'birth_date': d.birth_date,
            'birth_date_human': format_birth_date_human(d.birth_date),
            'remaining': d.remaining,
            'code': d.code,
            'verify_url': d.verify_url,
            'imap_busy': self._imap_busy,
        }

    def get_bridge_state(self) -> Dict[str, Any]:
        """Snapshot enxuto e seguro para a extensão Chrome (nunca expõe senha do e-mail)."""
        with self._lock:
            self._ensure_draft_locked()
            d = self._draft
            counts = self._store.count_queue_emails()
            fresh_ck = self._bridge.get_fresh_cookie() if self._bridge is not None else ''
            payload: Dict[str, Any] = {
                'has_draft': d is not None,
                'queue_available': counts['available'],
                'signup_url': DEFAULT_ROBLOX_SIGNUP_URL,
                'settings_url': DEFAULT_ROBLOX_ACCOUNT_SETTINGS_URL,
                'status': self._status,
                'status_kind': self._status_kind,
                'imap_busy': self._imap_busy,
                'has_fresh_cookie': bool(fresh_ck),
                'autopilot': self._autopilot.to_dict(),
            }
            if d is not None:
                payload.update({
                    'draft_id': d.draft_id,
                    'revision': d.revision,
                    'email_id': d.email_id,
                    'email': d.email,
                    'has_email': bool(d.email and d.email_password),
                    'username': d.username,
                    'password': d.password,
                    'birth_date': d.birth_date,
                    'code': d.code,
                    'verify_url': d.verify_url,
                })
            return payload

    def _set_autopilot_phase_locked(
        self,
        phase: str,
        detail: str,
        *,
        status_kind: str = '',
        error: str = '',
    ) -> None:
        self._autopilot.phase = phase
        self._autopilot.detail = detail
        self._autopilot.updated_at = _now_iso()
        self._autopilot.last_error = error
        self._status = detail
        self._status_kind = status_kind

    def _dispatch_bridge_async(
        self,
        cmd_type: str,
        params: Dict[str, Any],
        *,
        wait_seconds: float = 8.0,
        on_done: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        bridge = self._bridge
        if bridge is None:
            if on_done is not None:
                on_done({'ok': False, 'error': 'Ponte com o Chrome não configurada.'})
            return

        def _worker() -> None:
            try:
                res = bridge.dispatch_command(cmd_type, params, wait_seconds=wait_seconds)
            except Exception as exc:
                res = {'ok': False, 'error': str(exc)}
            if on_done is not None:
                on_done(res)

        threading.Thread(target=_worker, daemon=True).start()

    def _advance_after_fresh_cookie_locked(self, cookie: str) -> None:
        ap = self._autopilot
        d = self._draft
        if not ap.enabled or d is None or ap.draft_id != d.draft_id:
            return
        if ap.phase not in ('filling_signup', 'waiting_challenge'):
            return
        if ap.verify_email and d.email and d.email_password:
            self._set_autopilot_phase_locked(
                'adding_email',
                f'Login detectado para {d.username}! Abrindo configurações para vincular {d.email}...',
                status_kind='ok',
            )
            run_id = ap.run_id
            draft_id = d.draft_id

            def _after_nav(res: Dict[str, Any]) -> None:
                if res.get('ok'):
                    return
                with self._lock:
                    if self._autopilot.enabled and self._autopilot.run_id == run_id and self._autopilot.draft_id == draft_id:
                        self._set_autopilot_phase_locked(
                            'paused_error',
                            f'Cookie salvo, mas falhou ao abrir /my/account: {res.get("error") or "erro"}',
                            status_kind='err',
                            error=str(res.get('error') or 'Falha ao abrir configurações'),
                        )

            self._dispatch_bridge_async(
                'navigate_roblox',
                {'url': DEFAULT_ROBLOX_ACCOUNT_SETTINGS_URL},
                wait_seconds=6.0,
                on_done=_after_nav,
            )
        else:
            self._set_autopilot_phase_locked(
                'finalizing',
                f'Cookie capturado para {d.username}! Salvando direto no ESTOQUE...',
                status_kind='ok',
            )
            self._spawn_autopilot_finalize(ap.run_id, d.draft_id, cookie_hint=cookie)

    def _on_bridge_fresh_cookie(self, cookie: str, _source: str) -> None:
        clean = extract_roblosecurity_cookie(cookie)
        if not clean:
            return
        with self._lock:
            self._advance_after_fresh_cookie_locked(clean)

    def _prepare_current_draft_async(self, run_id: str, draft_id: str, *, clear_first: bool = True) -> None:
        if clear_first:
            def _after_clear(res: Dict[str, Any]) -> None:
                with self._lock:
                    ap = self._autopilot
                    d = self._draft
                    if not ap.enabled or ap.run_id != run_id or d is None or d.draft_id != draft_id:
                        return
                    if not res.get('ok'):
                        err_msg = str(res.get('error') or 'Falha ao limpar cookies do Roblox no Chrome.')
                        self._set_autopilot_phase_locked('paused_error', err_msg, status_kind='err', error=err_msg)
                        return
                    self._set_autopilot_phase_locked(
                        'filling_signup',
                        f'Preenchendo cadastro de {d.username} ({d.email_id}) no Chrome...',
                        status_kind='ok',
                    )

            self._dispatch_bridge_async(
                'clear_roblox_cookies',
                {'open_signup': True, 'signup_url': DEFAULT_ROBLOX_SIGNUP_URL},
                wait_seconds=8.0,
                on_done=_after_clear,
            )
        else:
            def _after_nav(res: Dict[str, Any]) -> None:
                with self._lock:
                    ap = self._autopilot
                    d = self._draft
                    if not ap.enabled or ap.run_id != run_id or d is None or d.draft_id != draft_id:
                        return
                    if not res.get('ok'):
                        err_msg = str(res.get('error') or 'Falha ao abrir página de cadastro no Chrome.')
                        self._set_autopilot_phase_locked('paused_error', err_msg, status_kind='err', error=err_msg)
                        return
                    self._set_autopilot_phase_locked(
                        'filling_signup',
                        f'Preenchendo cadastro de {d.username} ({d.email_id}) no Chrome...',
                        status_kind='ok',
                    )

            self._dispatch_bridge_async(
                'navigate_roblox',
                {'url': DEFAULT_ROBLOX_SIGNUP_URL},
                wait_seconds=6.0,
                on_done=_after_nav,
            )

    def _spawn_autopilot_finalize(self, run_id: str, draft_id: str, *, cookie_hint: str = '') -> None:
        with self._lock:
            if self._finalizing_draft_id == draft_id:
                return
            self._finalizing_draft_id = draft_id

        def _worker() -> None:
            try:
                cookie_val = extract_roblosecurity_cookie(cookie_hint)
                if not cookie_val and self._bridge is not None:
                    cookie_val = extract_roblosecurity_cookie(self._bridge.get_fresh_cookie())
                    if not cookie_val and self._bridge.is_connected():
                        pulled = self._bridge.dispatch_command('pull_cookie', {}, wait_seconds=5.0)
                        if pulled.get('ok') and not pulled.get('cookie_stale'):
                            cookie_val = extract_roblosecurity_cookie(str(pulled.get('cookie') or ''))

                next_draft_id: Optional[str] = None
                should_continue = False
                should_clear_at_end = False
                saved_user = ''
                completed_count = 0

                with self._lock:
                    ap = self._autopilot
                    d = self._draft
                    if d is None or d.draft_id != draft_id:
                        return
                    if not ap.enabled or ap.run_id != run_id:
                        return
                    if not cookie_val:
                        err_msg = (
                            f'Cookie .ROBLOSECURITY não encontrado ao finalizar {d.username}. '
                            'Clique em Puxar Cookie ou Concluir manualmente.'
                        )
                        self._set_autopilot_phase_locked('paused_error', err_msg, status_kind='err', error=err_msg)
                        return

                    note_tag = 'E-mail verificado (Piloto Auto)' if ap.email_verified else 'Criada via Piloto Auto'
                    saved = self._store.upsert_created_account_to_stock(
                        {
                            'email_id': d.email_id,
                            'username': d.username,
                            'password': d.password,
                            'email': d.email,
                            'email_password': d.email_password,
                            'cookies': cookie_val,
                            'notes': note_tag,
                        },
                        status='estoque',
                    )
                    if self._bridge is not None:
                        self._bridge.mark_cookie_consumed(cookie_val)
                    if d.queue_id is not None:
                        self._store.mark_queue_email_used(d.queue_id)

                    self._saved_session_count += 1
                    self._saved_stock_count += 1
                    ap.completed_in_run += 1
                    completed_count = ap.completed_in_run
                    saved_user = saved['username']
                    self._last_saved = {
                        'id': saved['id'],
                        'username': saved_user,
                        'destination': 'estoque',
                        'has_cookie': True,
                    }

                    if d.queue_id is None:
                        self._create_standalone_draft_locked()
                    else:
                        self._load_next_locked()

                    if ap.auto_continue and self._draft is not None:
                        ap.draft_id = self._draft.draft_id
                        ap.username_retries = 0
                        ap.email_submitted = False
                        ap.email_verified = False
                        next_draft_id = self._draft.draft_id
                        should_continue = True
                        self._set_autopilot_phase_locked(
                            'preparing',
                            f'Conta {saved_user} salva no ESTOQUE! Limpando cookies sem logout para #{self._draft.email_id}...',
                            status_kind='ok',
                        )
                    else:
                        should_clear_at_end = True
                        ap.enabled = False
                        ap.draft_id = self._draft.draft_id if self._draft is not None else ''
                        ap.email_submitted = False
                        ap.email_verified = False
                        reason = 'fila concluída' if self._draft is None else 'modo 1 conta'
                        self._set_autopilot_phase_locked(
                            'idle',
                            f'Conta {saved_user} salva no ESTOQUE! Piloto encerrado ({completed_count} conta(s) · {reason}).',
                            status_kind='ok',
                        )

                if should_continue and next_draft_id:
                    self._prepare_current_draft_async(run_id, next_draft_id, clear_first=True)
                elif should_clear_at_end and self._bridge is not None and self._bridge.is_connected():
                    self._bridge.dispatch_command(
                        'clear_roblox_cookies',
                        {'open_signup': False, 'signup_url': DEFAULT_ROBLOX_SIGNUP_URL},
                        wait_seconds=6.0,
                    )
            finally:
                with self._lock:
                    if self._finalizing_draft_id == draft_id:
                        self._finalizing_draft_id = ''

        threading.Thread(target=_worker, daemon=True).start()

    def _start_imap_poll_locked(self, draft: _CreatorDraft) -> None:
        if not draft.email or not draft.email_password:
            self._status = 'Este rascunho não tem e-mail/senha IMAP vinculado.'
            self._status_kind = 'err'
            return
        if self._imap_busy:
            return
        self._imap_busy = True
        self._status = f'Consultando IMAP ({draft.provider or "smakmail"}) para {draft.email}...'
        self._status_kind = ''
        cancel_evt = self._imap_cancel

        def _worker() -> None:
            try:
                art = self._imap.poll_for_verification(
                    draft.email,
                    draft.email_password,
                    provider=draft.provider or 'smakmail',
                    timeout_seconds=self._imap_timeout,
                    interval_seconds=self._imap_interval,
                    ignore_uids=draft.seen_uids,
                    cancel_event=cancel_evt,
                )
            except Exception as exc:
                with self._lock:
                    if self._draft is draft:
                        self._imap_busy = False
                        self._status = f'Erro IMAP: {exc}'
                        self._status_kind = 'err'
                        if (
                            self._autopilot.enabled
                            and self._autopilot.phase == 'waiting_imap'
                            and self._autopilot.draft_id == draft.draft_id
                        ):
                            self._set_autopilot_phase_locked(
                                'paused_error',
                                f'Erro IMAP ({exc}). Tente Ler IMAP novamente ou clique em Pular E-mail e Salvar.',
                                status_kind='err',
                                error=str(exc),
                            )
                return

            with self._lock:
                if self._draft is not draft:
                    return
                self._imap_busy = False
                if cancel_evt.is_set():
                    return
                if art is None:
                    self._status = 'Nenhum código/link do Roblox encontrado no tempo limite. Tente Ler IMAP novamente.'
                    self._status_kind = 'err'
                    if (
                        self._autopilot.enabled
                        and self._autopilot.phase == 'waiting_imap'
                        and self._autopilot.draft_id == draft.draft_id
                    ):
                        self._set_autopilot_phase_locked(
                            'paused_error',
                            'Timeout ao aguardar e-mail IMAP. Você pode tentar novamente ou Pular E-mail e Salvar no ESTOQUE.',
                            status_kind='err',
                            error='IMAP timeout',
                        )
                    return
                if art.raw_uid:
                    draft.seen_uids.add(art.raw_uid)
                if art.code:
                    draft.code = art.code
                    self._clipboard_fn(art.code)
                if art.verify_url:
                    draft.verify_url = art.verify_url
                    if not art.code:
                        self._clipboard_fn(art.verify_url)
                if art.code and art.verify_url:
                    self._status = f'IMAP OK: código {art.code} copiado e link capturado!'
                elif art.code:
                    self._status = f'IMAP OK: código {art.code} copiado!'
                else:
                    self._status = 'IMAP OK: link de verificação capturado!'
                self._status_kind = 'ok'

                if (
                    self._autopilot.enabled
                    and self._autopilot.phase == 'waiting_imap'
                    and self._autopilot.draft_id == draft.draft_id
                ):
                    run_id = self._autopilot.run_id
                    if art.verify_url and is_allowed_roblox_url(art.verify_url):
                        self._set_autopilot_phase_locked(
                            'verifying_email',
                            f'Link IMAP capturado! Abrindo verificação no Chrome para {draft.username}...',
                            status_kind='ok',
                        )

                        def _after_verify_nav(res: Dict[str, Any]) -> None:
                            if res.get('ok'):
                                return
                            with self._lock:
                                if (
                                    self._autopilot.enabled
                                    and self._autopilot.run_id == run_id
                                    and self._autopilot.draft_id == draft.draft_id
                                ):
                                    self._set_autopilot_phase_locked(
                                        'paused_error',
                                        f'Link IMAP recebido, mas falhou ao abrir no Chrome: {res.get("error") or "erro"}',
                                        status_kind='err',
                                        error=str(res.get('error') or 'Falha ao abrir link'),
                                    )

                        self._dispatch_bridge_async(
                            'navigate_roblox',
                            {'url': art.verify_url},
                            wait_seconds=6.0,
                            on_done=_after_verify_nav,
                        )
                    elif art.code:
                        self._set_autopilot_phase_locked(
                            'verifying_email',
                            f'Código IMAP {art.code} capturado! Preenchendo verificação no Chrome...',
                            status_kind='ok',
                        )

        threading.Thread(target=_worker, daemon=True).start()

    def handle_action(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        action = str(payload.get('action') or '').strip().lower()

        if action == 'autopilot_start':
            with self._lock:
                if self._bridge is None or not self._bridge.is_connected():
                    self._status = (
                        'Conecte a extensão do Chrome antes de iniciar o Piloto Auto '
                        '(chrome://extensions -> Carregar sem compactação -> panel/chrome_extension).'
                    )
                    self._status_kind = 'err'
                    return self._state_unlocked()
                self._ensure_draft_locked()
                d = self._draft
                if d is None:
                    self._status = 'Fila de e-mails vazia. Importe e-mails ou clique em Criar sem E-mail antes de iniciar o piloto.'
                    self._status_kind = 'err'
                    return self._state_unlocked()
                user_in = str(payload.get('username') or '').strip()
                pwd_in = str(payload.get('password') or '').strip()
                if user_in and user_in != d.username:
                    d.username = user_in
                    d.revision += 1
                if pwd_in and pwd_in != d.password:
                    d.password = pwd_in
                    d.revision += 1

                verify_email = bool(payload.get('verify_email', True))
                auto_continue = bool(payload.get('auto_continue', True))
                clear_first = bool(payload.get('clear_first', True))
                now = _now_iso()
                self._autopilot = _AutopilotState(
                    enabled=True,
                    phase='preparing',
                    detail=f'Iniciando Piloto Auto para {d.username} ({d.email_id})...',
                    verify_email=verify_email,
                    auto_continue=auto_continue,
                    run_id=secrets.token_hex(6),
                    draft_id=d.draft_id,
                    username_retries=0,
                    completed_in_run=0,
                    email_submitted=False,
                    email_verified=False,
                    last_error='',
                    started_at=now,
                    updated_at=now,
                )
                self._status = self._autopilot.detail
                self._status_kind = 'ok'
                run_id = self._autopilot.run_id
                draft_id = d.draft_id
                snap = self._state_unlocked()

            self._prepare_current_draft_async(run_id, draft_id, clear_first=clear_first)
            return snap

        if action == 'autopilot_stop':
            with self._lock:
                self._imap_cancel.set()
                self._imap_cancel = threading.Event()
                self._imap_busy = False
                done_count = self._autopilot.completed_in_run
                self._autopilot.enabled = False
                self._set_autopilot_phase_locked(
                    'idle',
                    f'Piloto automático parado ({done_count} conta(s) salva(s) nesta rodada).',
                    status_kind='',
                )
                return self._state_unlocked()

        if action == 'autopilot_skip_email':
            with self._lock:
                ap = self._autopilot
                d = self._draft
                if d is None:
                    return self._state_unlocked()
                if not ap.enabled:
                    self._status = 'Piloto automático não está ativo.'
                    self._status_kind = 'err'
                    return self._state_unlocked()
                self._imap_cancel.set()
                self._imap_cancel = threading.Event()
                self._imap_busy = False
                self._set_autopilot_phase_locked(
                    'finalizing',
                    f'Pulando verificação de e-mail para {d.username} — salvando direto no ESTOQUE...',
                    status_kind='ok',
                )
                run_id = ap.run_id
                draft_id = d.draft_id
                snap = self._state_unlocked()
            self._spawn_autopilot_finalize(run_id, draft_id)
            return snap

        if action == 'autopilot_retry':
            with self._lock:
                ap = self._autopilot
                d = self._draft
                if not ap.enabled or d is None:
                    return self._state_unlocked()
                run_id = ap.run_id
                draft_id = d.draft_id
                fresh_ck = self._bridge.get_fresh_cookie() if self._bridge is not None else ''
                if fresh_ck:
                    ap.phase = 'waiting_challenge'
                    self._advance_after_fresh_cookie_locked(fresh_ck)
                    return self._state_unlocked()
                self._set_autopilot_phase_locked(
                    'preparing',
                    f'Retomando Piloto Auto para {d.username}...',
                    status_kind='ok',
                )
                snap = self._state_unlocked()
            self._prepare_current_draft_async(run_id, draft_id, clear_first=False)
            return snap

        if action == 'pull_cookie':
            if self._bridge is None:
                with self._lock:
                    self._status = 'Ponte com o Chrome não configurada neste servidor.'
                    self._status_kind = 'err'
                    return self._state_unlocked()
            res = self._bridge.dispatch_command('pull_cookie', {}, wait_seconds=5.0)
            with self._lock:
                if not res.get('ok'):
                    self._status = str(res.get('error') or 'Falha ao puxar cookie do Chrome.')
                    self._status_kind = 'err'
                else:
                    cookie_val = extract_roblosecurity_cookie(str(res.get('cookie') or ''))
                    if not cookie_val:
                        self._status = 'Nenhum cookie .ROBLOSECURITY ativo encontrado no Chrome.'
                        self._status_kind = 'err'
                    elif res.get('cookie_stale'):
                        self._status = 'O cookie no Chrome ainda é o da conta anterior. Apague os cookies do Roblox antes da próxima conta.'
                        self._status_kind = 'err'
                    else:
                        self._status = f'Cookie puxado do Chrome ({len(cookie_val)} chars) — vai direto pro ESTOQUE!'
                        self._status_kind = 'ok'
                return self._state_unlocked()

        if action == 'clear_cookies':
            if self._bridge is None:
                with self._lock:
                    self._status = 'Ponte com o Chrome não configurada neste servidor.'
                    self._status_kind = 'err'
                    return self._state_unlocked()
            open_signup = bool(payload.get('open_signup', True))
            res = self._bridge.dispatch_command(
                'clear_roblox_cookies',
                {'open_signup': open_signup, 'signup_url': DEFAULT_ROBLOX_SIGNUP_URL},
                wait_seconds=6.0,
            )
            with self._lock:
                if not res.get('ok'):
                    self._status = str(res.get('error') or 'Falha ao apagar cookies do Roblox no Chrome.')
                    self._status_kind = 'err'
                else:
                    n = int(res.get('removed_cookies') or 0)
                    nav = ' e cadastro aberto' if res.get('navigated_to_signup') else ''
                    self._status = f'{n} cookie(s) do Roblox apagado(s) sem logout{nav}! Pronto para próxima conta.'
                    self._status_kind = 'ok'
                return self._state_unlocked()

        if action == 'finalize':
            # Se o cookie não foi colado manualmente, tenta usar o capturado automaticamente ou puxar do Chrome antes de travar o lock
            cookie_in = extract_roblosecurity_cookie(str(payload.get('cookie') or ''))
            if not cookie_in and self._bridge is not None:
                cookie_in = extract_roblosecurity_cookie(self._bridge.get_fresh_cookie())
                if not cookie_in and self._bridge.is_connected():
                    pulled_res = self._bridge.dispatch_command('pull_cookie', {}, wait_seconds=4.0)
                    if pulled_res.get('ok') and not pulled_res.get('cookie_stale'):
                        cookie_in = extract_roblosecurity_cookie(str(pulled_res.get('cookie') or ''))

            clear_after = bool(payload.get('clear_cookies_after', False))
            with self._lock:
                self._ensure_draft_locked()
                d = self._draft
                if d is None:
                    return self._state_unlocked()

                user_in = str(payload.get('username') or '').strip()
                pwd_in = str(payload.get('password') or '').strip()
                final_user = (user_in or d.username).strip()
                final_pwd = (pwd_in or d.password).strip()
                notes_in = str(payload.get('notes') or '').strip()
                instance_in = str(payload.get('instance') or 'Barra Flutuante (Painel 8788)').strip()
                if not final_user:
                    self._status = 'Informe o Usuario_Roblox antes de concluir.'
                    self._status_kind = 'err'
                    return self._state_unlocked()

                if cookie_in:
                    saved = self._store.upsert_created_account_to_stock(
                        {
                            'email_id': d.email_id,
                            'username': final_user,
                            'password': final_pwd,
                            'email': d.email,
                            'email_password': d.email_password,
                            'cookies': cookie_in,
                            'notes': notes_in,
                        },
                        status='estoque',
                    )
                    dest = 'estoque'
                    self._saved_stock_count += 1
                    msg = f'Conta {saved["username"]} salva direto no ESTOQUE (pronta pra VM)!'
                    if self._bridge is not None:
                        self._bridge.mark_cookie_consumed(cookie_in)
                else:
                    saved = self._store.create_new_account({
                        'email_id': d.email_id,
                        'created_at': dt.datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S'),
                        'username': final_user,
                        'password': final_pwd,
                        'email': d.email,
                        'email_password': d.email_password,
                        'status': 'Sem Cookie',
                        'instance': instance_in,
                        'cookie': '',
                        'notes': notes_in,
                    })
                    dest = 'new_accounts'
                    self._saved_new_count += 1
                    msg = f'Conta {saved["username"]} salva em Contas Novas (sem cookie).'

                if d.queue_id is not None:
                    self._store.mark_queue_email_used(d.queue_id)
                self._saved_session_count += 1
                self._last_saved = {
                    'id': saved['id'],
                    'username': saved['username'],
                    'destination': dest,
                    'has_cookie': bool(cookie_in),
                }
                if self._autopilot.enabled:
                    self._autopilot.enabled = False
                    self._autopilot.phase = 'idle'
                    self._autopilot.detail = 'Piloto pausado após conclusão manual.'
                    self._autopilot.updated_at = _now_iso()
                if d.queue_id is None:
                    self._create_standalone_draft_locked()
                    self._status = msg + ' Próxima pronta.'
                    self._status_kind = 'ok'
                else:
                    self._load_next_locked(status=msg + ' Próxima carregada.', status_kind='ok')

            # Se marcado "limpar cookies ao concluir" e a extensão estiver conectada, limpa sem logout e já abre o cadastro!
            if clear_after and self._bridge is not None and self._bridge.is_connected():
                clr = self._bridge.dispatch_command(
                    'clear_roblox_cookies',
                    {'open_signup': True, 'signup_url': DEFAULT_ROBLOX_SIGNUP_URL},
                    wait_seconds=6.0,
                )
                with self._lock:
                    if clr.get('ok'):
                        n_rm = int(clr.get('removed_cookies') or 0)
                        self._status = f'{msg} {n_rm} cookie(s) limpo(s) no Chrome (sem logout) — próxima pronta!'
                        self._status_kind = 'ok'
                    else:
                        self._status = f'{msg} Aviso ao limpar Chrome: {clr.get("error") or "falha"}'
                        self._status_kind = 'ok'

            with self._lock:
                return self._state_unlocked()

        with self._lock:
            if action == 'copy':
                val = str(payload.get('value') or '')
                label = str(payload.get('label') or 'Valor').strip()
                if val:
                    self._clipboard_fn(val)
                    self._status = f'{label} copiado!'
                    self._status_kind = 'ok'
                return self._state_unlocked()

            if action == 'open_url':
                target_url = str(payload.get('url') or '').strip() or DEFAULT_ROBLOX_SIGNUP_URL
                opened = self._open_url_fn(target_url)
                if opened:
                    self._status = 'URL aberta no navegador padrão do Mac.'
                    self._status_kind = 'ok'
                else:
                    self._status = 'Não foi possível abrir a URL automaticamente.'
                    self._status_kind = 'err'
                return self._state_unlocked()

            if action == 'reset_skipped':
                self._skip_ids.clear()
                self._load_next_locked(status='E-mails pulados restaurados na fila.', status_kind='ok')
                return self._state_unlocked()

            if action == 'reload':
                self._load_next_locked()
                return self._state_unlocked()

            if action == 'new_without_email':
                self._create_standalone_draft_locked()
                return self._state_unlocked()

            self._ensure_draft_locked()
            d = self._draft
            if d is None:
                return self._state_unlocked()

            user_in = str(payload.get('username') or '').strip()
            pwd_in = str(payload.get('password') or '').strip()
            if user_in:
                d.username = user_in
            if pwd_in:
                d.password = pwd_in

            if action == 'regen':
                d.username = generate_roblox_username()
                d.password = generate_roblox_password(avoid_substring=d.username)
                d.birth_date = generate_birth_date_str()
                d.revision += 1
                self._clipboard_fn(d.username)
                self._status = f'Novo usuário {d.username} gerado e copiado!'
                self._status_kind = 'ok'
            elif action == 'poll_imap':
                self._start_imap_poll_locked(d)
            elif action == 'skip':
                if self._autopilot.enabled:
                    self._autopilot.enabled = False
                    self._autopilot.phase = 'idle'
                    self._autopilot.detail = 'Piloto pausado ao pular conta manualmente.'
                    self._autopilot.updated_at = _now_iso()
                if d.queue_id is None:
                    self._create_standalone_draft_locked()
                else:
                    skipped_label = d.email_id
                    self._skip_ids.add(d.queue_id)
                    self._load_next_locked(
                        status=f'E-mail #{skipped_label} pulado (mantido na fila). Próximo carregado.',
                    )
            else:
                raise ValueError(f'Ação inválida do criador: {action}')

            return self._state_unlocked()

    def import_emails(self, entries: List[Dict[str, Any]]) -> Dict[str, Any]:
        with self._lock:
            res = self._store.import_email_queue(entries)
            if (self._draft is None or self._draft.queue_id is None) and res['available'] > 0:
                self._load_next_locked(
                    status=f'{res["imported"]} e-mail(s) importado(s). Conta #{res["available"]} na fila!',
                    status_kind='ok',
                )
            elif self._draft is not None and self._draft.queue_id is not None:
                _, remaining = self._store.peek_next_queue_email(skip_ids=self._skip_ids)
                self._draft.remaining = remaining
            return {**res, 'creator': self._state_unlocked()}

    def handle_bridge_event(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Processa eventos enviados pela extensão Chrome durante o Piloto Auto."""
        event = str(payload.get('event') or '').strip().lower()
        if event in ('autopilot_start', 'autopilot_stop', 'autopilot_skip_email', 'autopilot_retry'):
            self.handle_action({'action': event, **payload})
            return self.get_bridge_state()

        draft_id = str(payload.get('draft_id') or '').strip()
        detail = str(payload.get('detail') or '').strip()

        with self._lock:
            ap = self._autopilot
            d = self._draft
            if not ap.enabled or d is None:
                return self.get_bridge_state()
            if draft_id and draft_id != d.draft_id:
                # Evento atrasado de uma conta anterior -> ignora silenciosamente
                return self.get_bridge_state()

            if event == 'signup_filling':
                if ap.phase == 'filling_signup' and detail:
                    self._set_autopilot_phase_locked('filling_signup', detail, status_kind='')
            elif event == 'username_taken':
                if ap.phase == 'filling_signup':
                    if ap.username_retries >= MAX_AUTOPILOT_USERNAME_RETRIES:
                        err_msg = (
                            f'Usuário recusado {MAX_AUTOPILOT_USERNAME_RETRIES} vezes seguidas. '
                            'Verifique a página no Chrome e clique em Retomar.'
                        )
                        self._set_autopilot_phase_locked('paused_error', err_msg, status_kind='err', error=err_msg)
                    else:
                        ap.username_retries += 1
                        d.username = generate_roblox_username()
                        d.password = generate_roblox_password(avoid_substring=d.username)
                        d.revision += 1
                        self._set_autopilot_phase_locked(
                            'filling_signup',
                            f'Usuário anterior indisponível — tentando {d.username} ({ap.username_retries}/{MAX_AUTOPILOT_USERNAME_RETRIES})...',
                            status_kind='',
                        )
            elif event == 'signup_submitted':
                if ap.phase in ('filling_signup', 'waiting_challenge'):
                    fresh_ck = self._bridge.get_fresh_cookie() if self._bridge is not None else ''
                    if fresh_ck:
                        self._advance_after_fresh_cookie_locked(fresh_ck)
                    else:
                        self._set_autopilot_phase_locked(
                            'waiting_challenge',
                            detail or f'Cadastro enviado ({d.username}). Resolva o desafio na aba se aparecer — o piloto continua sozinho após o login.',
                            status_kind='',
                        )
            elif event == 'challenge_visible':
                if ap.phase in ('filling_signup', 'waiting_challenge'):
                    self._set_autopilot_phase_locked(
                        'waiting_challenge',
                        detail or 'Desafio detectado na tela — conclua na aba do Chrome e o piloto continua automaticamente.',
                        status_kind='',
                    )
                elif ap.phase in ('adding_email', 'verifying_email'):
                    self._set_autopilot_phase_locked(
                        ap.phase,
                        detail or 'Desafio detectado na etapa de e-mail — conclua na aba do Chrome para continuar.',
                        status_kind='',
                    )
            elif event == 'email_submitted':
                if ap.phase == 'adding_email':
                    ap.email_submitted = True
                    self._set_autopilot_phase_locked(
                        'waiting_imap',
                        f'E-mail {d.email} enviado! Lendo IMAP ({d.provider or "smakmail"}) para verificar...',
                        status_kind='',
                    )
                    self._start_imap_poll_locked(d)
            elif event == 'email_verified':
                if ap.phase in ('adding_email', 'waiting_imap', 'verifying_email'):
                    ap.email_verified = True
                    self._imap_cancel.set()
                    self._imap_cancel = threading.Event()
                    self._imap_busy = False
                    self._set_autopilot_phase_locked(
                        'finalizing',
                        f'E-mail verificado para {d.username}! Salvando conta direto no ESTOQUE...',
                        status_kind='ok',
                    )
                    self._spawn_autopilot_finalize(ap.run_id, d.draft_id)
            elif event in ('rate_limited', 'page_error'):
                err_msg = detail or ('Rate limit detectado no Roblox. Aguarde ou troque de IP e clique em Retomar.' if event == 'rate_limited' else 'Erro inesperado na página do Roblox.')
                self._set_autopilot_phase_locked('paused_error', err_msg, status_kind='err', error=err_msg)
            else:
                raise ValueError(f'Evento de ponte inválido: {event!r}')

            return self.get_bridge_state()

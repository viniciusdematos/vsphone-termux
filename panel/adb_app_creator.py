#!/usr/bin/env python3
"""Criador automático de contas Roblox pelo APP Android (via ADB, sem root).

Fluxo por e-mail da planilha:
  1. Limpa os dados locais do app (`pm clear`, NUNCA chama logout da Roblox).
  2. Abre o app Roblox no Moto G8 (ADB), preenche "Criar conta" com data +18
     (01 de Janeiro, ano entre 1995 e 2006), usuário e senha.
  3. Faz login automático no app após o cadastro.
  4. Vincula o e-mail da planilha em Configurações > Informações da conta >
     E-mail e confirma pelo link recebido via IMAP (smakmail/chetkomail/plovmail).
  5. Extrai o cookie `.ROBLOSECURITY` do banco WebView do app via backup ADB
     parcial (rápido, sem root).
  6. Valida o cookie e o e-mail verificado na API da Roblox.
  7. Salva a conta direto em `estoque` no Painel VSPhone (http://127.0.0.1:8788).

Sem dependências externas de rede: stdlib + Pillow + tesseract CLI (OCR) + adb.
"""
from __future__ import annotations

import argparse
import base64
import csv
from dataclasses import dataclass
import datetime as dt
import email as stdlib_email
from email.header import decode_header
import imaplib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import sqlite3
import ssl
import string
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib

try:
    from PIL import Image
except Exception:  # pragma: no cover - dependência checada em runtime
    Image = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = REPO_ROOT / 'panel' / 'data'
DEFAULT_STATE_PATH = DEFAULT_DATA_DIR / 'adb_app_creator_state.json'
DEFAULT_LOG_PATH = DEFAULT_DATA_DIR / 'adb_app_creator.log'
DEFAULT_XLSX_PATH = (
    Path.home() / 'Documents' / 'Resseler_Planejamento' / '.private' / 'emails_500_a_1000.xlsx'
)
DEFAULT_PANEL_URL = 'http://127.0.0.1:8788'
DEFAULT_SERIAL = ''

ROBLOX_PACKAGE = 'com.roblox.client'
CHROME_PACKAGE = 'com.android.chrome'
BACKUP_PACKAGE = 'com.android.backupconfirm'
GMS_PACKAGE = 'com.google.android.gms'
ROBLOX_SPLASH_ACTIVITY = f'{ROBLOX_PACKAGE}/com.roblox.client.startup.ActivitySplash'

BASE_W = 1080
BASE_H = 2300

# Coordenadas-base (Moto G8 Power, 1080x2300) dos elementos fixos do app.
TAP_IME_ARROW = (985, 2140)
TAP_BACKUP_CONFIRM = (795, 2190)
TAP_GMS_DISMISS_X = (978, 1249)
TAP_MENU_HAMBURGER = (82, 172)
TAP_USERNAME_FIELD = (540, 655)
TAP_PICKER_OK = (540, 2120)
TAP_DATE_FIELD_FALLBACK = (540, 410)
TAP_EMAIL_FIELD_FALLBACK = (540, 1190)
TAP_EMAIL_PENCIL_X = 958

USERNAME_RE = re.compile(r'^(?!_)(?!.*_$)[A-Za-z0-9]+(?:_[A-Za-z0-9]+)?$')
TICKET_URL_RE = re.compile(
    r'https://www\.roblox\.com/account/settings/verify-email\?ticket=[^\s"\'<>)]+',
    re.IGNORECASE,
)
ANY_ROBLOX_VERIFY_URL_RE = re.compile(
    r'https://(?:www\.)?roblox\.com/[^\s"\'<>)]*(?:verify|ticket|confirm)[^\s"\'<>)]*',
    re.IGNORECASE,
)
CODE_CONTEXT_RE = re.compile(
    r'(?:code|codigo|c[oó]digo|otp|pin|verification|verificacao|verifica[cç][aã]o|enter)[^0-9]{0,40}\b(\d{6})\b',
    re.IGNORECASE,
)
BARE_SIX_DIGITS_RE = re.compile(r'(?<!\d)(\d{6})(?!\d)')
HTML_TAG_RE = re.compile(r'<[^>]+>')
WARNING_COOKIE_RE = re.compile(r'(_\|WARNING:-DO-NOT-SHARE-THIS\.--[^\s;,"\']+)')
ROBLOSECURITY_KV_RE = re.compile(r'\.ROBLOSECURITY\s*=\s*([^\s;,"\']+)', re.IGNORECASE)

PROVIDER_IMAP_HOSTS: Dict[str, str] = {
    'smakmail': 'imap.smakmail.com',
    'chetkomail': 'imap.smakmail.com',
    'plovmail': 'imap.plovmail.com',
}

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
_MONTH_TOKENS = (
    'janeiro', 'fevereiro', 'marco', 'abril', 'maio', 'junho',
    'julho', 'agosto', 'setembro', 'outubro', 'novembro', 'dezembro',
)


# --------------------------------------------------------------------------- #
# Erros
# --------------------------------------------------------------------------- #

class CreatorError(RuntimeError):
    """Erro base do criador via ADB."""


class FatalCreatorError(CreatorError):
    """Erro que deve interromper o lote (aparelho ausente, painel fora, bloqueio)."""


class DeviceError(FatalCreatorError):
    """Falha de comunicação com o aparelho via ADB."""


class PanelError(FatalCreatorError):
    """Falha ao salvar/consultar o Painel VSPhone."""


class AccountFlowError(CreatorError):
    """Falha em uma conta específica (permite registrar e seguir)."""


# --------------------------------------------------------------------------- #
# Utilidades de texto / geração
# --------------------------------------------------------------------------- #

def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec='seconds')


def norm_txt(value: Any) -> str:
    text = unicodedata.normalize('NFKD', str(value or ''))
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r'\s+', ' ', text).strip().lower()


_FATAL_BLOCK_RE = re.compile(
    r'\b(captcha|arkose|funcaptcha|rate[\s_-]?limit|too many requests|bloquead[oa]|bloqueio|challenge)\b'
)


def is_fatal_block_error(err_text: str) -> bool:
    """Detecta bloqueio/CAPTCHA real sem dar falso positivo em palavras como 'desbloquear'."""
    return bool(_FATAL_BLOCK_RE.search(norm_txt(err_text)))


def is_valid_roblox_username(username: str) -> bool:
    return 3 <= len(username) <= 20 and bool(USERNAME_RE.match(username))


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
    """Senha forte só com letras e números (segura para `adb shell input text`)."""
    target_len = max(12, int(length))
    upper = string.ascii_uppercase
    lower = string.ascii_lowercase
    digits = string.digits
    pool = upper + lower + digits
    avoid_low = (avoid_substring or '').lower()
    for _ in range(30):
        chars = [
            secrets.choice(upper),
            secrets.choice(lower),
            secrets.choice(digits),
        ] + [secrets.choice(pool) for _ in range(target_len - 3)]
        secrets.SystemRandom().shuffle(chars)
        pwd = ''.join(chars)
        if len(avoid_low) < 3 or avoid_low not in pwd.lower():
            return pwd
    return ''.join(secrets.choice(pool) for _ in range(target_len))


def random_adult_birth_year(
    *,
    min_year: int = 1995,
    max_year: int = 2006,
    today: Optional[dt.date] = None,
) -> int:
    """Sorteia ano de nascimento (01/01) garantidamente +18 anos."""
    today = today or dt.date.today()
    safe_max = min(int(max_year), today.year - 18)
    safe_min = min(int(min_year), safe_max)
    if safe_max < 1970:
        raise ValueError('Faixa de ano inválida para +18')
    return secrets.choice(range(safe_min, safe_max + 1))


def age_years_for_jan1(birth_year: int, today: Optional[dt.date] = None) -> int:
    today = today or dt.date.today()
    return today.year - int(birth_year) - (1 if (today.month, today.day) < (1, 1) else 0)


def extract_roblosecurity_cookie(raw_value: str) -> str:
    text = (raw_value or '').strip()
    if not text:
        return ''
    match = WARNING_COOKIE_RE.search(text)
    if match:
        return match.group(1).strip()
    kv = ROBLOSECURITY_KV_RE.search(text)
    if kv:
        candidate = kv.group(1).strip().strip('"\'')
        return candidate if candidate.startswith('_|WARNING:') else ''
    if text.startswith('_|WARNING:'):
        for sep in (';', ' ', '\n', '\r', '\t', ','):
            if sep in text:
                text = text.split(sep, 1)[0]
        return text.strip()
    return ''


def extract_roblox_verification(subject: str, body: str) -> Tuple[Optional[str], Optional[str]]:
    plain = HTML_TAG_RE.sub(' ', body or '')
    combined = f'{subject or ""}\n{plain}'
    match = TICKET_URL_RE.search(body or '') or TICKET_URL_RE.search(combined)
    if not match:
        match = ANY_ROBLOX_VERIFY_URL_RE.search(body or '')
    verify_url = match.group(0).rstrip('.,;"\'') if match else None
    code_match = CODE_CONTEXT_RE.search(combined)
    code = code_match.group(1) if code_match else None
    if not code:
        for m in BARE_SIX_DIGITS_RE.finditer(combined):
            candidate = m.group(1)
            if candidate not in {'000000', '111111', '123456'}:
                code = candidate
                break
    return code, verify_url


def extract_picker_year(text: str) -> Optional[int]:
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    for line in lines:
        low = norm_txt(line)
        if any(month in low for month in _MONTH_TOKENS):
            years = re.findall(r'\b(19\d{2}|20\d{2})\b', line)
            if years:
                return int(years[-1])
    years = re.findall(r'\b(19\d{2}|20\d{2})\b', text or '')
    if len(years) >= 2:
        return int(years[len(years) // 2])
    return int(years[0]) if years else None


# --------------------------------------------------------------------------- #
# Planilha de e-mails (.xlsx) — somente stdlib
# --------------------------------------------------------------------------- #

def _xml_local_name(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def _xlsx_local_name(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def _col_letters_to_index(letters: str) -> int:
    value = 0
    for ch in letters.upper():
        value = value * 26 + (ord(ch) - ord('A') + 1)
    return value - 1


def _read_xlsx_all_sheets_rows(raw_bytes: bytes) -> List[List[List[str]]]:
    """Lê todas as abas de um .xlsx como listas de linhas (valores em texto)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except Exception as err:
        raise ValueError('Arquivo .xlsx inválido ou corrompido') from err

    with zf:
        shared_strings: List[str] = []
        if 'xl/sharedStrings.xml' in zf.namelist():
            root = ET.fromstring(zf.read('xl/sharedStrings.xml'))
            for si in root:
                if _xlsx_local_name(si.tag) != 'si':
                    continue
                shared_strings.append(''.join(el.text or '' for el in si.iter() if _xlsx_local_name(el.tag) == 't'))

        sheet_paths: List[str] = []
        if 'xl/workbook.xml' in zf.namelist() and 'xl/_rels/workbook.xml.rels' in zf.namelist():
            rels: Dict[str, str] = {}
            rel_root = ET.fromstring(zf.read('xl/_rels/workbook.xml.rels'))
            for rel in rel_root:
                if _xlsx_local_name(rel.tag) == 'Relationship':
                    target = str(rel.attrib.get('Target') or '').replace('\\', '/')
                    if target.startswith('/'):
                        target = target.lstrip('/')
                    elif not target.startswith('xl/'):
                        target = 'xl/' + target
                    rels[str(rel.attrib.get('Id') or '')] = target
            wb_root = ET.fromstring(zf.read('xl/workbook.xml'))
            for elem in wb_root.iter():
                if _xlsx_local_name(elem.tag) != 'sheet':
                    continue
                rid = ''
                for k, v in elem.attrib.items():
                    if _xlsx_local_name(k) == 'id':
                        rid = v
                if rid in rels and rels[rid] in zf.namelist():
                    sheet_paths.append(rels[rid])
        if not sheet_paths:
            sheet_paths = sorted(
                name for name in zf.namelist() if re.match(r'^xl/worksheets/sheet\d+\.xml$', name)
            )
        if not sheet_paths:
            raise ValueError('Nenhuma planilha encontrada no arquivo .xlsx')

        sheets: List[List[List[str]]] = []
        for sheet_path in sheet_paths:
            root = ET.fromstring(zf.read(sheet_path))
            rows: List[List[str]] = []
            for row_el in root.iter():
                if _xlsx_local_name(row_el.tag) != 'row':
                    continue
                cells: Dict[int, str] = {}
                max_col = -1
                for cell in row_el:
                    if _xlsx_local_name(cell.tag) != 'c':
                        continue
                    ref = str(cell.attrib.get('r') or '')
                    col_match = re.match(r'([A-Za-z]+)', ref)
                    col_idx = _col_letters_to_index(col_match.group(1)) if col_match else max_col + 1
                    ctype = str(cell.attrib.get('t') or '')
                    value = ''
                    if ctype == 's':
                        v_el = next((ch for ch in cell if _xlsx_local_name(ch.tag) == 'v'), None)
                        if v_el is not None and (v_el.text or '').strip().isdigit():
                            idx = int((v_el.text or '').strip())
                            if 0 <= idx < len(shared_strings):
                                value = shared_strings[idx]
                    elif ctype == 'inlineStr':
                        value = ''.join(el.text or '' for el in cell.iter() if _xlsx_local_name(el.tag) == 't')
                    else:
                        v_el = next((ch for ch in cell if _xlsx_local_name(ch.tag) == 'v'), None)
                        if v_el is not None and v_el.text is not None:
                            value = v_el.text
                    cells[col_idx] = str(value or '').strip()
                    max_col = max(max_col, col_idx)
                rows.append([cells.get(i, '') for i in range(max_col + 1)])
            sheets.append(rows)
        return sheets


def parse_email_queue_xlsx_excel_ids(
    path: Path,
    *,
    start_id: int,
    end_id: int,
) -> List[Dict[str, str]]:
    """Extrai e-mails da planilha cujo ID numerico esteja em [start_id, end_id]."""
    if not Path(path).is_file():
        raise FileNotFoundError(f'Planilha não encontrada: {path}')
    raw = Path(path).read_bytes()
    sheets = _read_xlsx_all_sheets_rows(raw)
    found: Dict[int, Dict[str, str]] = {}
    for rows in sheets:
        for row in rows:
            if not row or len(row) < 3:
                continue
            raw_id = str(row[0] or '').strip()
            if not re.fullmatch(r'\d+', raw_id):
                continue  # cabeçalho ou linha inválida
            num_id = int(raw_id)
            if num_id < int(start_id) or num_id > int(end_id):
                continue
            email_addr = str(row[1] or '').strip()
            password = str(row[2] or '').strip()
            provider = str(row[3] or 'smakmail').strip() if len(row) > 3 else 'smakmail'
            if '@' not in email_addr or not password:
                continue
            if num_id not in found:
                found[num_id] = {
                    'email_id': raw_id,
                    'email': email_addr,
                    'password': password,
                    'provider': provider or 'smakmail',
                }
    return [found[k] for k in sorted(found)]


# --------------------------------------------------------------------------- #
# Leitor IMAP (verificação de e-mail Roblox)
# --------------------------------------------------------------------------- #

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


def _list_folders(client: Any) -> List[str]:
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


@dataclass(frozen=True)
class VerificationArtifact:
    code: Optional[str]
    verify_url: Optional[str]
    subject: str = ''
    sender: str = ''
    raw_uid: str = ''


class ImapVerificationReader:
    def __init__(
        self,
        *,
        default_host: str = 'imap.smakmail.com',
        port: int = 993,
        timeout: float = 12.0,
    ) -> None:
        self._default_host = default_host
        self._port = int(port)
        self._timeout = float(timeout)

    def _resolve_host(self, provider: str, email_address: str = '') -> str:
        key = (provider or '').strip().lower()
        if key in PROVIDER_IMAP_HOSTS:
            return PROVIDER_IMAP_HOSTS[key]
        if '@' in (email_address or ''):
            domain = email_address.rsplit('@', 1)[1].strip().lower()
            for p_key, host in PROVIDER_IMAP_HOSTS.items():
                if p_key in domain:
                    return host
            if 'vkusmail' in domain:
                return 'imap.smakmail.com'
        return self._default_host

    def _connect(self, email_address: str, password: str, *, provider: str = 'smakmail') -> Any:
        ctx = ssl.create_default_context()
        host = self._resolve_host(provider, email_address)
        client = imaplib.IMAP4_SSL(host, self._port, timeout=self._timeout, ssl_context=ctx)
        typ, data = client.login(email_address.strip(), password.strip())
        if typ != 'OK':
            raise AccountFlowError(f'Login IMAP recusado ({typ}): {data}')
        return client

    def list_roblox_uids(self, email_address: str, password: str, *, provider: str = 'smakmail') -> Set[str]:
        client = None
        uids: Set[str] = set()
        try:
            client = self._connect(email_address, password, provider=provider)
            for folder in _list_folders(client):
                quoted = f'"{folder}"' if ' ' in folder and not folder.startswith('"') else folder
                sel_typ, _ = client.select(quoted, readonly=True)
                if sel_typ != 'OK':
                    continue
                for uid in _search_roblox_uids(client, max_uids=30):
                    uids.add(f'{folder}:{uid.decode("ascii", errors="replace")}')
        except Exception:
            return set()
        finally:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass
        return uids

    def fetch_verification(
        self,
        email_address: str,
        password: str,
        *,
        provider: str = 'smakmail',
        ignore_uids: Optional[Set[str]] = None,
        username: str = '',
    ) -> Optional[VerificationArtifact]:
        ignored = ignore_uids or set()
        client = None
        try:
            client = self._connect(email_address, password, provider=provider)
            for folder in _list_folders(client):
                quoted = f'"{folder}"' if ' ' in folder and not folder.startswith('"') else folder
                sel_typ, _ = client.select(quoted, readonly=True)
                if sel_typ != 'OK':
                    continue
                uids = _search_roblox_uids(client)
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
                    if not (code or verify_url):
                        continue
                    if username and username.lower() not in low and email_address.lower() not in low:
                        continue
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
        interval_seconds: int = 3,
        ignore_uids: Optional[Set[str]] = None,
        username: str = '',
        cancel_event: Optional[Any] = None,
    ) -> Optional[VerificationArtifact]:
        deadline = time.monotonic() + max(3, int(timeout_seconds))
        last_err = ''
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return None
            try:
                art = self.fetch_verification(
                    email_address,
                    password,
                    provider=provider,
                    ignore_uids=ignore_uids,
                    username=username,
                )
                if art is not None:
                    return art
            except Exception as exc:
                last_err = str(exc)
            time.sleep(max(1, int(interval_seconds)))
        if last_err:
            raise AccountFlowError(f'Timeout aguardando e-mail Roblox no IMAP ({last_err})')
        return None


# --------------------------------------------------------------------------- #
# Cliente do Painel VSPhone (:8788)
# --------------------------------------------------------------------------- #

class PanelClient:
    def __init__(self, base_url: str = DEFAULT_PANEL_URL, *, timeout: float = 10.0) -> None:
        self.base_url = (base_url or DEFAULT_PANEL_URL).rstrip('/')
        self.timeout = float(timeout)
        # Não usa proxy do ambiente para localhost.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> Tuple[int, Any]:
        url = f'{self.base_url}{path}'
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8') if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method.upper())
        req.add_header('Accept', 'application/json')
        if data is not None:
            req.add_header('Content-Type', 'application/json; charset=utf-8')
        try:
            with self._opener.open(req, timeout=float(timeout or self.timeout)) as resp:
                raw = resp.read().decode('utf-8', errors='replace')
                try:
                    return int(resp.status), json.loads(raw) if raw else {}
                except ValueError:
                    return int(resp.status), raw
        except urllib.error.HTTPError as err:
            raw = err.read().decode('utf-8', errors='replace')
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = raw
            return int(err.code), body
        except Exception as exc:
            raise PanelError(f'Painel VSPhone indisponível em {self.base_url}: {exc}') from exc

    def health(self) -> Dict[str, Any]:
        code, body = self._request('GET', '/api/health', timeout=4.0)
        if code != 200 or not isinstance(body, dict) or not body.get('ok'):
            raise PanelError(f'Painel VSPhone não respondeu OK em /api/health (HTTP {code})')
        return body

    def list_accounts(self) -> List[Dict[str, Any]]:
        code, body = self._request('GET', '/api/accounts')
        if code != 200 or not isinstance(body, dict):
            raise PanelError(f'Falha ao listar contas no painel (HTTP {code})')
        accounts = body.get('accounts')
        return accounts if isinstance(accounts, list) else []

    def find_stock_by_email(self, email_addr: str) -> Optional[Dict[str, Any]]:
        target = (email_addr or '').strip().lower()
        if not target:
            return None
        for acc in self.list_accounts():
            if str(acc.get('email') or '').strip().lower() != target:
                continue
            if str(acc.get('status') or '').strip().lower() == 'estoque' and str(acc.get('cookies') or '').strip():
                return acc
        return None

    def save_stock_account(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        code, body = self._request('POST', '/api/accounts', payload)
        if code in (200, 201) and isinstance(body, dict) and body.get('ok') and isinstance(body.get('account'), dict):
            return body['account']
        if code == 400 and isinstance(body, dict) and 'já existe' in str(body.get('error') or '').lower():
            # Atualiza conta existente pelo username (idempotência em retomada).
            username = str(payload.get('username') or '').strip()
            existing = next(
                (a for a in self.list_accounts() if str(a.get('username') or '').lower() == username.lower()),
                None,
            )
            if existing is not None:
                update_fields = {
                    k: payload[k]
                    for k in ('password', 'email', 'email_password', 'cookies', 'status', 'notes')
                    if payload.get(k)
                }
                ucode, ubody = self._request('PUT', f'/api/accounts/{int(existing["id"])}', update_fields)
                if ucode == 200 and isinstance(ubody, dict) and ubody.get('ok') and isinstance(ubody.get('account'), dict):
                    return ubody['account']
                raise PanelError(f'Falha ao atualizar conta existente no painel: HTTP {ucode} {ubody}')
        raise PanelError(f'Falha ao salvar conta no painel: HTTP {code} {body}')

    def generate_webmail_link(self, account_id: int) -> str:
        """Solicita ao painel a geração (best-effort) do Link Mágico do webmail."""
        code, body = self._request('POST', f'/api/accounts/{int(account_id)}/webmail-link', {}, timeout=20.0)
        if code == 200 and isinstance(body, dict) and body.get('ok') and isinstance(body.get('account'), dict):
            return str(body['account'].get('webmail_link') or '').strip()
        return ''

    def save_stock_account_with_webmail(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        acc = self.save_stock_account(payload)
        if (
            not str(acc.get('webmail_link') or '').strip()
            and acc.get('id') is not None
            and str(payload.get('email') or '').strip()
            and str(payload.get('email_password') or '')
        ):
            try:
                link = self.generate_webmail_link(int(acc['id']))
                if link:
                    acc['webmail_link'] = link
            except Exception:
                pass
        return acc


# --------------------------------------------------------------------------- #
# Validação na API Roblox
# --------------------------------------------------------------------------- #

def fetch_roblox_account_info(cookie: str, *, timeout: float = 15.0) -> Dict[str, Any]:
    clean = extract_roblosecurity_cookie(cookie)
    if not clean:
        raise AccountFlowError('Cookie .ROBLOSECURITY vazio ou inválido')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers = {
        'User-Agent': 'Mozilla/5.0',
        'Accept': 'application/json',
        'Cookie': f'.ROBLOSECURITY={clean}',
    }

    def _get_json(url: str) -> Dict[str, Any]:
        req = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode('utf-8', errors='replace') or '{}')
        except urllib.error.HTTPError as err:
            raise AccountFlowError(f'Roblox API HTTP {err.code} em {url}') from err
        except Exception as exc:
            raise AccountFlowError(f'Erro consultando Roblox API {url}: {exc}') from exc

    auth = _get_json('https://users.roblox.com/v1/users/authenticated')
    email_info = _get_json('https://accountsettings.roblox.com/v1/email')
    return {
        'user_id': auth.get('id'),
        'name': auth.get('name'),
        'display_name': auth.get('displayName'),
        'email_masked': email_info.get('emailAddress'),
        'email_verified': bool(email_info.get('verified')),
    }


# --------------------------------------------------------------------------- #
# ADB / tela / OCR
# --------------------------------------------------------------------------- #

class AdbPhone:
    def __init__(
        self,
        *,
        serial: str = DEFAULT_SERIAL,
        adb_path: str = 'adb',
        tmp_dir: Path = DEFAULT_DATA_DIR / 'adb_tmp',
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.serial = (serial or '').strip()
        self.adb_path = adb_path
        self.tmp_dir = Path(tmp_dir)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._log = log_fn or (lambda _msg: None)
        self._shot_counter = 0
        self.tesseract = shutil.which('tesseract') or ''
        if Image is None:
            raise FatalCreatorError('Pillow (PIL) não instalado. Instale com: python3 -m pip install pillow')
        if not self.tesseract:
            raise FatalCreatorError('tesseract não encontrado no PATH. Instale com: brew install tesseract')
        self.screen_w, self.screen_h = self._detect_screen_size()
        self._adb_base = [self.adb_path]
        if self.serial:
            self._adb_base += ['-s', self.serial]

    def _log_phone(self, msg: str) -> None:
        self._log(f'[adb] {msg}')

    def adb(self, args: List[str], *, timeout: float = 30.0, binary: bool = False) -> Any:
        cmd = [*self._adb_base, *args]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=float(timeout))
        except subprocess.TimeoutExpired as exc:
            raise DeviceError(f'ADB expirou ({timeout}s): {" ".join(cmd[1:])}') from exc
        except FileNotFoundError as exc:
            raise DeviceError(f'adb não encontrado: {self.adb_path}') from exc
        if binary:
            if proc.returncode != 0:
                raise DeviceError(proc.stderr.decode('utf-8', errors='replace')[:300])
            return proc.stdout
        out = proc.stdout.decode('utf-8', errors='replace')
        err = proc.stderr.decode('utf-8', errors='replace')
        if proc.returncode != 0 and not out.strip():
            raise DeviceError(f'ADB falhou ({proc.returncode}): {err.strip()[:300]}')
        return out

    def shell(self, cmd: str, *, timeout: float = 30.0) -> str:
        return str(self.adb(['shell', cmd], timeout=timeout))

    def check_device(self) -> None:
        out = str(self.adb(['devices'], timeout=10))
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        target = None
        for ln in lines[1:]:
            parts = ln.split()
            if len(parts) >= 2 and parts[1] == 'device':
                if not self.serial or parts[0] == self.serial:
                    target = parts[0]
                    if self.serial:
                        break
        if target is None:
            raise DeviceError(
                'Moto G8 não encontrado/autorizado no ADB. Verifique o cabo USB e a depuração USB.'
            )
        if not self.serial:
            self.serial = target
            self._adb_base = [self.adb_path, '-s', target]

    def _detect_screen_size(self) -> Tuple[int, int]:
        try:
            out = self.shell('wm size', timeout=10)
            match = re.findall(r'(\d+)x(\d+)', out)
            if match:
                w, h = int(match[-1][0]), int(match[-1][1])
                if w > 0 and h > 0:
                    return w, h
        except Exception:
            pass
        return BASE_W, BASE_H

    def tx(self, x: float) -> int:
        return int(round(x * self.screen_w / BASE_W))

    def ty(self, y: float) -> int:
        return int(round(y * self.screen_h / BASE_H))

    def tap_base(self, x: float, y: float) -> None:
        self.shell(f'input tap {self.tx(x)} {self.ty(y)}')

    def tap(self, x: int, y: int) -> None:
        self.shell(f'input tap {int(x)} {int(y)}')

    def swipe_base(self, x1: float, y1: float, x2: float, y2: float, duration_ms: int = 350) -> None:
        self.shell(
            f'input swipe {self.tx(x1)} {self.ty(y1)} {self.tx(x2)} {self.ty(y2)} {int(duration_ms)}'
        )

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 350) -> None:
        self.shell(f'input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration_ms)}')

    def keyevent(self, code: Any) -> None:
        self.shell(f'input keyevent {code}')

    def input_text(self, text: str, *, delay: float = 0.09) -> None:
        """Digita caractere por caractere (o `input text` em lote perde caracteres no app)."""
        clean = str(text or '')
        if not clean:
            return
        for ch in clean:
            arg = '%s' if ch == ' ' else ch
            self.shell(f'input text {shlex.quote(arg)}')
            if delay:
                time.sleep(float(delay))

    def dump_ui_nodes(self) -> List[Dict[str, Any]]:
        try:
            self.shell('uiautomator dump /sdcard/ui.xml >/dev/null 2>&1', timeout=15)
            raw = self.shell('cat /sdcard/ui.xml', timeout=10)
            if '<hierarchy' not in raw:
                return []
            root = ET.fromstring(raw[raw.index('<?xml'):] if '<?xml' in raw else raw[raw.index('<hierarchy'):])
        except Exception:
            return []
        nodes: List[Dict[str, Any]] = []
        for el in root.iter():
            if _xml_local_name(el.tag) != 'node':
                continue
            attrs = dict(el.attrib)
            bounds = attrs.get('bounds') or ''
            m = re.match(r'\[(\d+),(\d+)\]\[(\d+),(\d+)\]', bounds)
            bounds_t = tuple(int(v) for v in m.groups()) if m else None
            nodes.append({
                'text': attrs.get('text') or '',
                'content_desc': attrs.get('content-desc') or '',
                'resource_id': attrs.get('resource-id') or '',
                'class': attrs.get('class') or '',
                'password': attrs.get('password') == 'true',
                'focused': attrs.get('focused') == 'true',
                'bounds': bounds_t,
            })
        return nodes

    def focused_edit(self) -> Optional[Dict[str, Any]]:
        nodes = self.dump_ui_nodes()
        edits = [
            n for n in nodes
            if n.get('resource_id', '').endswith('gl_edit_text')
            or n.get('class') == 'android.widget.EditText'
        ]
        if not edits:
            return None
        for n in edits:
            if n.get('focused'):
                return n
        return edits[0]

    def clear_focused_field(self, count: int = 40, *, delay: float = 0.05) -> None:
        # Envia MOVE_END + DELs em lote por chamada ADB (evita ~80 spawns lentos).
        total = max(1, int(count))
        chunk_size = 20
        first = True
        remaining = total
        while remaining > 0:
            batch = min(chunk_size, remaining)
            codes = (['123'] if first else []) + ['67'] * batch
            first = False
            self.shell('input keyevent ' + ' '.join(codes), timeout=15)
            remaining -= batch
            if delay and remaining > 0:
                time.sleep(float(delay))

    def focus(self) -> str:
        try:
            out = self.shell("dumpsys window | grep -E 'mCurrentFocus' | head -1", timeout=10)
        except Exception:
            return ''
        return out.strip()

    def input_shown(self) -> bool:
        try:
            out = self.shell("dumpsys input_method | grep -m1 'mInputShown='", timeout=10)
        except Exception:
            return False
        return 'mInputShown=true' in out

    def wake_unlock(self) -> None:
        try:
            self.shell('input keyevent 224', timeout=10)  # WAKEUP
        except Exception:
            pass

    def stay_awake(self) -> None:
        try:
            self.shell('svc power stayon true', timeout=10)
            self.shell('settings put system screen_off_timeout 1800000', timeout=10)
        except Exception:
            pass

    def screenshot_path(self) -> Path:
        self._shot_counter += 1
        path = self.tmp_dir / f'shot_{os.getpid()}_{self._shot_counter:05d}.png'
        try:
            data = self.adb(['exec-out', 'screencap', '-p'], timeout=25, binary=True)
        except Exception:
            # fallback: salva no aparelho e puxa
            remote = '/sdcard/adb_creator_shot.png'
            self.shell(f'screencap -p {remote}', timeout=20)
            data = self.adb(['exec-out', f'cat {remote}'], timeout=25, binary=True)
        if not isinstance(data, (bytes, bytearray)) or not bytes(data).startswith(b'\x89PNG'):
            raise DeviceError('Falha ao capturar tela do aparelho (PNG inválido)')
        path.write_bytes(bytes(data))
        return path

    def _run_tesseract(self, image_path: Path, *, psm: int = 6, tsv: bool = False) -> str:
        args = [self.tesseract, str(image_path), 'stdout', '-l', 'eng', '--psm', str(psm)]
        if tsv:
            args.append('tsv')
        proc = subprocess.run(args, capture_output=True, text=True, timeout=45)
        return proc.stdout or ''

    def ocr(self, image_path: Path, *, psm: int = 6, crop: Optional[Tuple[int, int, int, int]] = None) -> str:
        if crop:
            im = Image.open(image_path).convert('RGB').crop(crop)
            cropped = self.tmp_dir / f'crop_{os.getpid()}_{self._shot_counter:05d}_{psm}.png'
            im.save(cropped)
            try:
                return self._run_tesseract(cropped, psm=psm)
            finally:
                try:
                    cropped.unlink()
                except OSError:
                    pass
        return self._run_tesseract(image_path, psm=psm)

    def ocr_words(self, image_path: Path, *, psm: int = 6) -> List[Dict[str, Any]]:
        raw = self._run_tesseract(image_path, psm=psm, tsv=True)
        words: List[Dict[str, Any]] = []
        reader = csv.DictReader(io.StringIO(raw), delimiter='\t')
        for row in reader:
            text = str(row.get('text') or '').strip()
            if not text:
                continue
            try:
                conf = float(row.get('conf') or 0)
            except ValueError:
                conf = 0.0
            if conf < 0:
                continue
            left = int(float(row.get('left') or 0))
            top = int(float(row.get('top') or 0))
            width = int(float(row.get('width') or 0))
            height = int(float(row.get('height') or 0))
            words.append({
                'text': text,
                'norm': norm_txt(text),
                'conf': conf,
                'left': left,
                'top': top,
                'width': width,
                'height': height,
                'cx': left + width // 2,
                'cy': top + height // 2,
            })
        return words


def find_blue_button(shot_path: Path, width: int = BASE_W, height: int = BASE_H) -> Optional[Dict[str, int]]:
    """Localiza o botão azul principal (Criar conta / Continuar / Adicionar senha)."""
    if Image is None:
        return None
    im = Image.open(shot_path).convert('RGB')

    def _is_blue(px: Tuple[int, int, int]) -> bool:
        r, g, b = px
        return b > 135 and b > r + 45 and g < 165 and b > g + 30

    runs: List[Tuple[int, int]] = []
    in_run = False
    start = 0
    y_start = int(height * 0.04)
    y_end = int(height * 0.98)
    for y in range(y_start, y_end, 2):
        if _is_blue(im.getpixel((width // 2, y))):
            if not in_run:
                start = y
                in_run = True
        elif in_run:
            runs.append((start, y))
            in_run = False
    if in_run:
        runs.append((start, y_end))

    merged: List[Tuple[int, int]] = []
    for run in runs:
        if merged and run[0] - merged[-1][1] <= int(height * 0.04):
            merged[-1] = (merged[-1][0], run[1])
        else:
            merged.append(run)

    best: Optional[Tuple[int, int, int, int, int]] = None
    min_height = int(height * 0.024)
    min_span = int(width * 0.55)
    for y0, y1 in merged:
        h = y1 - y0
        if h < min_height:
            continue
        sample_ys = [y0 + max(2, h // 6), (y0 + y1) // 2, y1 - max(2, h // 6)]
        xs: List[int] = []
        for yy in sample_ys:
            for x in range(0, width, 4):
                if _is_blue(im.getpixel((x, yy))):
                    xs.append(x)
        if not xs:
            continue
        span = max(xs) - min(xs)
        if span < min_span:
            continue
        score = span * h
        if best is None or score > best[0]:
            best = (score, (y0 + y1) // 2, (min(xs) + max(xs)) // 2, y0, y1)
    if best is None:
        return None
    return {'y': best[1], 'x': best[2], 'y0': best[3], 'y1': best[4]}


def find_white_button(
    shot_path: Path,
    *,
    width: int = BASE_W,
    height: int = BASE_H,
    y_min_ratio: float = 0.45,
    y_max_ratio: float = 0.98,
) -> Optional[Dict[str, int]]:
    """Localiza botão largo claro/branco (ex.: Confirmar aniversário no bottom sheet)."""
    if Image is None:
        return None
    im = Image.open(shot_path).convert('RGB')

    def _is_light(px: Tuple[int, int, int]) -> bool:
        r, g, b = px
        return r > 225 and g > 225 and b > 225

    y_start = int(height * y_min_ratio)
    y_end = min(height, int(height * y_max_ratio))
    runs: List[Tuple[int, int]] = []
    in_run = False
    start = 0
    cx = width // 2
    for y in range(y_start, y_end, 2):
        if _is_light(im.getpixel((cx, y))):
            if not in_run:
                start = y
                in_run = True
        elif in_run:
            runs.append((start, y))
            in_run = False
    if in_run:
        runs.append((start, y_end))
    merged: List[Tuple[int, int]] = []
    for run in runs:
        if merged and run[0] - merged[-1][1] <= 8:
            merged[-1] = (merged[-1][0], run[1])
        else:
            merged.append(run)

    best: Optional[Tuple[int, int, int, int, int]] = None
    min_height = int(height * 0.022)
    min_span = int(width * 0.55)
    for y0, y1 in merged:
        h = y1 - y0
        if h < min_height or h > int(height * 0.18):
            continue
        sample_ys = [y0 + max(2, h // 5), (y0 + y1) // 2, y1 - max(2, h // 5)]
        xs: List[int] = []
        for yy in sample_ys:
            for x in range(0, width, 4):
                if _is_light(im.getpixel((x, yy))):
                    xs.append(x)
        if not xs:
            continue
        span = max(xs) - min(xs)
        if span < min_span:
            continue
        score = span * h
        if best is None or score > best[0]:
            best = (score, (y0 + y1) // 2, (min(xs) + max(xs)) // 2, y0, y1)
    if best is None:
        return None
    return {'y': best[1], 'x': best[2], 'y0': best[3], 'y1': best[4]}


def find_word(words: List[Dict[str, Any]], pattern: str, *, min_conf: float = 0.0) -> Optional[Dict[str, Any]]:
    rx = re.compile(pattern, re.IGNORECASE)
    for word in words:
        if float(word.get('conf', 0)) < min_conf:
            continue
        if rx.search(str(word.get('norm') or norm_txt(word.get('text')))):
            return word
    return None


def username_status_from_screen(
    shot_path: Path,
    ocr_text: str,
    *,
    width: int = BASE_W,
    height: int = BASE_H,
) -> str:
    """Retorna 'available', 'taken' ou 'unknown' a partir do OCR/cor do status do usuário."""
    text = norm_txt(ocr_text)
    if 'testar' in text or 'tentar:' in text:
        return 'taken'
    if 'nao esta sendo usado' in text or 'esta disponivel' in text:
        im = Image.open(shot_path).convert('RGB')
        red = 0
        green = 0
        y0 = int(height * 0.30)
        y1 = int(height * 0.41)
        x0 = int(width * 0.025)
        x1 = int(width * 0.13)
        for y in range(y0, min(y1, height), 2):
            for x in range(x0, min(x1, width), 2):
                r, g, b = im.getpixel((x, y))
                if r > 140 and r > g + 45 and r > b + 45:
                    red += 1
                elif g > 110 and g > r + 25 and g > b + 15:
                    green += 1
        if red > 50 and red > green * 2:
            return 'taken'
        return 'available'
    if 'em uso' in text or 'indisponivel' in text:
        return 'taken'
    return 'unknown'


# --------------------------------------------------------------------------- #
# Extração do cookie via backup ADB parcial (sem root)
# --------------------------------------------------------------------------- #

class AdbBackupCookieExtractor:
    def __init__(self, phone: AdbPhone, *, log_fn: Optional[Callable[[str], None]] = None) -> None:
        self.phone = phone
        self._log = log_fn or (lambda _m: None)
        self.tmp_dir = phone.tmp_dir

    def _cookie_from_sqlite_bytes(self, data: bytes) -> str:
        db_path = self.tmp_dir / f'cookies_{os.getpid()}.db'
        try:
            db_path.write_bytes(data)
            conn = sqlite3.connect(str(db_path))
            try:
                rows = conn.execute(
                    "SELECT value FROM cookies WHERE host_key LIKE '%roblox.com' "
                    "AND name = '.ROBLOSECURITY' ORDER BY last_access_utc DESC LIMIT 5"
                ).fetchall()
            finally:
                conn.close()
            for (value,) in rows:
                cookie = extract_roblosecurity_cookie(str(value or ''))
                if cookie:
                    return cookie
            return ''
        finally:
            try:
                db_path.unlink()
            except OSError:
                pass

    def _stop_backup_proc(self, proc: subprocess.Popen, out_path: Path) -> None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
        except Exception:
            pass
        try:
            out_path.unlink()
        except OSError:
            pass

    def _cancel_backup_confirm_if_needed(self) -> None:
        time.sleep(1.2)
        try:
            focus = self.phone.focus()
            if BACKUP_PACKAGE in focus:
                self.phone.keyevent(4)  # BACK só na tela de confirmação de backup
        except Exception:
            pass

    def extract(self, *, partial_timeout: float = 25.0, full_timeout: float = 180.0) -> str:
        try:
            return self._extract_partial(timeout=partial_timeout)
        except Exception as partial_err:
            self._log(f'Backup parcial falhou ({partial_err}); tentando backup completo...')
            self._cancel_backup_confirm_if_needed()
            time.sleep(1.0)
            return self._extract_full(timeout=full_timeout)

    def _start_backup_process(self, out_path: Path) -> subprocess.Popen:
        try:
            out_path.unlink()
        except OSError:
            pass
        proc = subprocess.Popen(
            [*self.phone._adb_base, 'backup', '-f', str(out_path), '-noapk', ROBLOX_PACKAGE],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        found_prompt = False
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if BACKUP_PACKAGE in self.phone.focus():
                found_prompt = True
                break
            time.sleep(0.15)
        if not found_prompt:
            self._stop_backup_proc(proc, out_path)
            raise DeviceError('Tela de confirmação de backup do Android não apareceu')
        time.sleep(0.4)
        self.phone.tap_base(*TAP_BACKUP_CONFIRM)
        return proc

    def _extract_partial(self, *, timeout: float = 25.0) -> str:
        out_path = self.tmp_dir / f'roblox_partial_{os.getpid()}.ab'
        proc = self._start_backup_process(out_path)
        fh = None
        cookie = ''
        try:
            deadline = time.monotonic() + float(timeout)
            while not out_path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            if not out_path.exists():
                raise DeviceError('Backup ADB não iniciou o arquivo')
            fh = open(out_path, 'rb')
            header = b''
            while header.count(b'\n') < 4 and time.monotonic() < deadline:
                chunk = fh.read(1)
                if not chunk:
                    time.sleep(0.03)
                    continue
                header += chunk
            if header.count(b'\n') < 4:
                raise DeviceError('Cabeçalho do backup ADB inválido')
            dec = zlib.decompressobj()
            buf = bytearray()
            cur_pos = 0
            while time.monotonic() < deadline and not cookie:
                chunk = fh.read(65536)
                if not chunk:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                    continue
                buf.extend(dec.decompress(chunk))
                while True:
                    if len(buf) - cur_pos < 512:
                        break
                    hdr = bytes(buf[cur_pos:cur_pos + 512])
                    if hdr[0] == 0:
                        break
                    name = hdr[:100].split(b'\0', 1)[0].decode('utf-8', errors='replace')
                    try:
                        size = int(hdr[124:136].split(b'\0', 1)[0].strip() or b'0', 8)
                    except ValueError:
                        size = 0
                    if len(buf) - cur_pos - 512 < size:
                        break
                    data = bytes(buf[cur_pos + 512:cur_pos + 512 + size])
                    if name.endswith('app_webview/Default/Cookies'):
                        cookie = self._cookie_from_sqlite_bytes(data)
                        if cookie:
                            break
                    cur_pos += 512 + ((size + 511) // 512) * 512
            if not cookie:
                raise DeviceError('Cookie .ROBLOSECURITY não encontrado no backup parcial')
            return cookie
        finally:
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass
            self._stop_backup_proc(proc, out_path)
            self._cancel_backup_confirm_if_needed()

    def _extract_full(self, *, timeout: float = 180.0) -> str:
        out_path = self.tmp_dir / f'roblox_full_{os.getpid()}.ab'
        proc = self._start_backup_process(out_path)
        cookie = ''
        try:
            deadline = time.monotonic() + float(timeout)
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.5)
            if not out_path.exists():
                raise DeviceError('Backup ADB completo não foi gravado')
            data = out_path.read_bytes()
            idx = 0
            for _ in range(4):
                idx = data.index(b'\n', idx) + 1
            tar_bytes = zlib.decompressobj().decompress(data[idx:])
            pos = 0
            while pos + 512 <= len(tar_bytes):
                hdr = tar_bytes[pos:pos + 512]
                if hdr[0] == 0:
                    break
                name = hdr[:100].split(b'\0', 1)[0].decode('utf-8', errors='replace')
                try:
                    size = int(hdr[124:136].split(b'\0', 1)[0].strip() or b'0', 8)
                except ValueError:
                    size = 0
                data_bytes = tar_bytes[pos + 512:pos + 512 + size]
                if name.endswith('app_webview/Default/Cookies'):
                    cookie = self._cookie_from_sqlite_bytes(data_bytes)
                pos += 512 + ((size + 511) // 512) * 512
                if cookie:
                    break
            if not cookie:
                raise DeviceError('Cookie .ROBLOSECURITY não encontrado no backup completo')
            return cookie
        finally:
            self._stop_backup_proc(proc, out_path)


# --------------------------------------------------------------------------- #
# Automação do app Roblox
# --------------------------------------------------------------------------- #

class RobloxAppAutomation:
    def __init__(
        self,
        phone: AdbPhone,
        *,
        imap: Optional[ImapVerificationReader] = None,
        log_fn: Optional[Callable[[str], None]] = None,
        error_dir: Optional[Path] = None,
    ) -> None:
        self.phone = phone
        self.imap = imap or ImapVerificationReader()
        self._log = log_fn or (lambda _msg: None)
        self.backup = AdbBackupCookieExtractor(phone, log_fn=log_fn)
        self.error_dir = Path(error_dir) if error_dir else (phone.tmp_dir / 'errors')
        self.error_dir.mkdir(parents=True, exist_ok=True)
        self.last_partial: Optional[Dict[str, Any]] = None

    # ------------------------- utilidades de tela ------------------------- #

    def _shot(self) -> Path:
        return self.phone.screenshot_path()

    def _text(self, shot: Optional[Path] = None, *, crop: Optional[Tuple[int, int, int, int]] = None) -> Tuple[Path, str]:
        path = shot or self._shot()
        return path, self.phone.ocr(path, crop=crop)

    def _save_error_screenshot(self, tag: str, shot: Optional[Path] = None) -> str:
        try:
            path = shot or self._shot()
            target = self.error_dir / f'{tag}_{int(time.time())}.png'
            target.write_bytes(path.read_bytes())
            return str(target)
        except Exception:
            return ''

    def _sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, float(seconds)))

    def _dismiss_gms_prompt(self) -> bool:
        """Fecha o diálogo do Gerenciador de Senhas do Google (chave de acesso / salvar senha)."""
        focus = self.phone.focus()
        if GMS_PACKAGE not in focus:
            return False
        self._log('Fechando diálogo do Gerenciador de Senhas do Google...')
        self._sleep(0.5)
        self.phone.tap_base(*TAP_GMS_DISMISS_X)
        self._sleep(0.8)
        if GMS_PACKAGE in self.phone.focus():
            # fallback: BACK fecha apenas o bottom sheet do GMS
            self.phone.keyevent(4)
            self._sleep(0.8)
        return True

    def _wait_for(self, predicate: Callable[[str, Path], bool], *, timeout: float, poll: float = 0.7, desc: str = '') -> Tuple[Path, str]:
        deadline = time.monotonic() + float(timeout)
        last_shot: Optional[Path] = None
        last_text = ''
        while time.monotonic() < deadline:
            if self._dismiss_gms_prompt():
                continue
            shot = self._shot()
            text = self.phone.ocr(shot)
            last_shot, last_text = shot, text
            if predicate(text, shot):
                return shot, text
            self._sleep(poll)
        err = self._save_error_screenshot('timeout', last_shot)
        raise AccountFlowError(f'Timeout aguardando {desc or "tela esperada"}. Screenshot: {err} | OCR: {norm_txt(last_text)[:220]}')

    def _wait_for_text(
        self,
        keywords: Iterable[str],
        *,
        timeout: float,
        desc: str = '',
    ) -> Tuple[Path, str]:
        keys = [norm_txt(k) for k in keywords if norm_txt(k)]

        def _pred(text: str, _shot: Path) -> bool:
            low = norm_txt(text)
            return any(k in low for k in keys)

        return self._wait_for(_pred, timeout=timeout, desc=desc or '/'.join(keys))

    def _tap_blue_button(self, *, timeout: float = 8.0, desc: str = 'botão azul') -> None:
        deadline = time.monotonic() + float(timeout)
        last_shot: Optional[Path] = None
        while time.monotonic() < deadline:
            shot = self._shot()
            last_shot = shot
            btn = find_blue_button(shot, width=self.phone.screen_w, height=self.phone.screen_h)
            if btn is not None:
                self.phone.tap(int(btn['x']), int(btn['y']))
                return
            self._sleep(0.5)
        err = self._save_error_screenshot('blue_button', last_shot)
        raise AccountFlowError(f'Botão azul não encontrado ({desc}). Screenshot: {err}')

    def _tap_action(
        self,
        patterns: Iterable[str],
        *,
        timeout: float = 8.0,
        desc: str = 'ação',
    ) -> None:
        """Toca no botão principal: primeiro detecta botão azul; senão acha o texto via OCR."""
        deadline = time.monotonic() + float(timeout)
        last_shot: Optional[Path] = None
        while time.monotonic() < deadline:
            shot = self._shot()
            last_shot = shot
            btn = find_blue_button(shot, width=self.phone.screen_w, height=self.phone.screen_h)
            if btn is not None:
                self.phone.tap(int(btn['x']), int(btn['y']))
                return
            words = self.phone.ocr_words(shot)
            for pattern in patterns:
                word = find_word(words, pattern)
                if word is not None:
                    self.phone.tap(int(word['cx']), int(word['cy']))
                    return
            self._sleep(0.5)
        err = self._save_error_screenshot('action', last_shot)
        raise AccountFlowError(f'Botão/ação não encontrado ({desc}). Screenshot: {err}')

    # ------------------------- fluxo principal ------------------------- #

    def _hide_stray_keyboard(self) -> bool:
        """Fecha teclado remanescente (ex.: de um app anterior) sem usar BACK no Roblox."""
        if not self.phone.input_shown():
            return False
        focus = self.phone.focus()
        if focus and ROBLOX_PACKAGE not in focus:
            return False
        self.phone.tap_base(95, 2240)  # seta "ocultar" do Gboard (canto inferior esquerdo)
        self._sleep(0.8)
        if self.phone.input_shown():
            self.phone.tap_base(*TAP_IME_ARROW)
            self._sleep(0.7)
        return True

    def prepare_fresh_app(self) -> None:
        """Reseta os dados locais do app SEM logout (o cookie antigo continua válido)."""
        self._log('Preparando app limpo (pm clear local, sem logout)...')
        self.phone.stay_awake()
        self.phone.wake_unlock()
        self._hide_stray_keyboard()
        self.phone.shell(f'am force-stop {ROBLOX_PACKAGE}')
        out = self.phone.shell(f'pm clear {ROBLOX_PACKAGE}')
        if 'Success' not in out:
            raise DeviceError(f'pm clear falhou para {ROBLOX_PACKAGE}: {out.strip()}')
        self._sleep(0.6)
        self.phone.shell(f'am start -n {ROBLOX_SPLASH_ACTIVITY} >/dev/null 2>&1')
        deadline = time.monotonic() + 40.0
        last_shot: Optional[Path] = None
        last_refocus_at = 0.0
        while time.monotonic() < deadline:
            if self._dismiss_gms_prompt():
                continue
            focus = self.phone.focus()
            if focus and ROBLOX_PACKAGE not in focus and GMS_PACKAGE not in focus:
                now = time.monotonic()
                if now - last_refocus_at >= 3.0:
                    self._log(f'App fora do foco ({focus}); trazendo Roblox para frente...')
                    self.phone.shell(f'am start -n {ROBLOX_SPLASH_ACTIVITY} >/dev/null 2>&1')
                    last_refocus_at = now
                self._sleep(1.2)
                continue
            if self._hide_stray_keyboard():
                self._log('Teclado remanescente fechado.')
            shot = self._shot()
            last_shot = shot
            text = norm_txt(self.phone.ocr(shot))
            if (
                'criar conta' in text
                or ('entrar' in text and ('termos' in text or 'privacidade' in text))
            ):
                self._log('Tela inicial do app pronta.')
                return
            self._sleep(0.8)
        err = self._save_error_screenshot('welcome_timeout', last_shot)
        raise AccountFlowError(f'App Roblox não chegou na tela inicial (Criar conta/Entrar). Screenshot: {err}')

    @staticmethod
    def _looks_like_date_picker(norm_text: str) -> bool:
        if 'selecione a data' in norm_text:
            return True
        if 'nome de usuario' in norm_text or 'continuar' in norm_text:
            return False
        has_month = any(month in norm_text for month in _MONTH_TOKENS)
        has_year = bool(re.search(r'\b(19\d{2}|20\d{2})\b', norm_text))
        return 'data de nascimento' in norm_text and has_month and has_year

    def _open_signup_date_picker(self) -> None:
        self._log('Abrindo Criar conta no app...')
        self._tap_action([r'^criar$', r'criar conta'], timeout=8.0, desc='Criar conta')
        deadline = time.monotonic() + 10.0
        last_text = ''
        while time.monotonic() < deadline:
            shot = self._shot()
            text = self.phone.ocr(shot)
            last_text = text
            low = norm_txt(text)
            if self._looks_like_date_picker(low):
                return
            if 'nome de usuario' in low:
                # picker não abriu automaticamente; toca no campo de data
                self.phone.tap_base(*TAP_DATE_FIELD_FALLBACK)
                self._sleep(1.2)
                continue
            self._sleep(0.6)
        raise AccountFlowError(f'Não abriu o seletor de data. OCR: {norm_txt(last_text)[:200]}')

    def _set_adult_birth_date(self, target_year: int) -> int:
        """Ajusta o ano no picker (dia 1 / Janeiro) para +18 e retorna o ano escolhido."""
        if not (1970 <= int(target_year) <= dt.date.today().year - 18):
            raise AccountFlowError(f'Ano de nascimento inválido para +18: {target_year}')

        def _current_year() -> Optional[int]:
            shot = self._shot()
            crop = (0, int(self.phone.screen_h * 0.60), self.phone.screen_w, int(self.phone.screen_h * 0.88))
            text = self.phone.ocr(shot, crop=crop)
            return extract_picker_year(text)

        coarse = int(round((2020 - int(target_year)) / 3.5))
        if coarse > 0:
            for _ in range(min(coarse, 12)):
                self.phone.swipe_base(840, 1700, 840, 2180, 350)
                self._sleep(1.05)
        chosen: Optional[int] = None
        for _attempt in range(10):
            self._sleep(0.6)
            year = _current_year()
            if year is None:
                continue
            if 1995 <= year <= 2006 and age_years_for_jan1(year) >= 18:
                chosen = year
                break
            if year > 2006:
                self.phone.swipe_base(840, 1700, 840, 2180, 350)
            else:
                self.phone.swipe_base(840, 2180, 840, 1700, 350)
            self._sleep(1.05)
        if chosen is None:
            shot = self._shot()
            err = self._save_error_screenshot('picker_year', shot)
            raise AccountFlowError(f'Não consegui ajustar o ano para +18 no picker. Screenshot: {err}')
        self._log(f'Data de nascimento selecionada no seletor: 1 Janeiro {chosen} ({age_years_for_jan1(chosen)} anos)')
        # O bottom sheet do seletor tem um botão branco "Confirmar aniversário" em y variável.
        closed = False
        shot: Optional[Path] = None
        text = ''
        for _attempt in range(5):
            self._sleep(0.7)
            shot = self._shot()
            low = norm_txt(self.phone.ocr(shot))
            text = low
            if not self._looks_like_date_picker(low):
                closed = True
                break
            words = self.phone.ocr_words(shot)
            confirm = find_word(words, r'^confirmar$') or find_word(words, r'aniversario')
            if confirm is not None:
                self.phone.tap(int(confirm['cx']), int(confirm['cy']))
            else:
                wbtn = find_white_button(
                    shot,
                    width=self.phone.screen_w,
                    height=self.phone.screen_h,
                    y_min_ratio=0.45,
                    y_max_ratio=0.98,
                )
                if wbtn is not None:
                    self.phone.tap(int(wbtn['x']), int(wbtn['y']))
                else:
                    # fallback por coordenada (layout mais antigo)
                    self.phone.tap_base(*TAP_PICKER_OK)
            self._sleep(1.1)
            shot = self._shot()
            text = norm_txt(self.phone.ocr(shot))
            if not self._looks_like_date_picker(text):
                closed = True
                break
        if not closed:
            err = self._save_error_screenshot('date_confirm', shot)
            raise AccountFlowError(f'Seletor de data não fechou após confirmar. Screenshot: {err}')
        if str(chosen) not in text:
            err = self._save_error_screenshot('date_confirm', shot)
            raise AccountFlowError(f'Data {chosen} não apareceu no formulário. Screenshot: {err} | OCR: {text[:180]}')
        return chosen

    def _focus_username_field(self) -> None:
        for attempt in range(5):
            if attempt == 0:
                self.phone.tap_base(*TAP_USERNAME_FIELD)
            else:
                shot = self._shot()
                words = self.phone.ocr_words(shot)
                nome = find_word(words, r'^nome$')
                if nome is not None:
                    tap_y = int(nome['top'] + nome['height'] + 90)
                    self.phone.tap(int(self.phone.screen_w // 2), tap_y)
                else:
                    self.phone.tap_base(*TAP_USERNAME_FIELD)
            self._sleep(1.2)
            if self.phone.input_shown():
                return
        raise AccountFlowError('Campo de nome de usuário não recebeu foco (teclado não abriu).')

    def _fill_username(self, username: str) -> str:
        """Digita o usuário (conferindo o valor real do campo) e troca se estiver em uso."""
        self._sleep(0.8)  # deixa a animação de fechamento do seletor de data terminar
        self._focus_username_field()
        current = username
        for attempt in range(5):
            if not is_valid_roblox_username(current):
                current = generate_roblox_username()
            self.phone.input_text(current)
            self._sleep(0.9)
            edit = self.phone.focused_edit()
            if edit is not None:
                actual = str(edit.get('text') or '')
                if actual != current:
                    self._log(f'Campo de usuário recebeu {actual!r} (esperado {current!r}); corrigindo...')
                    self.phone.clear_focused_field()
                    self._sleep(0.4)
                    self.phone.input_text(current)
                    self._sleep(0.8)
                    edit = self.phone.focused_edit()
                    if edit is not None:
                        actual = str(edit.get('text') or '')
                    if actual and actual != current and is_valid_roblox_username(actual):
                        current = actual
                        self._log(f'Usando o valor efetivamente digitado: {current}')
                else:
                    self._log(f'Campo de usuário conferido: {actual}')
            self._sleep(0.8)
            shot = self._shot()
            text = self.phone.ocr(shot)
            status = username_status_from_screen(shot, text, width=self.phone.screen_w, height=self.phone.screen_h)
            self._log(f'Checando usuário {current}: {status} | OCR: {norm_txt(text)[-140:]}')
            if status == 'available':
                self._log(f'Usuário disponível: {current}')
                return current
            if status == 'taken':
                self._log(f'Usuário {current} já em uso; gerando outro...')
                self._save_error_screenshot('username_taken', shot)
                self.phone.keyevent(123)  # MOVE_END
                self.phone.shell('input keyevent ' + ' '.join(['67'] * 28))
                self._sleep(0.6)
                current = generate_roblox_username()
                continue
            # status desconhecido: espera mais um pouco
            self._sleep(1.5)
            shot = self._shot()
            text = self.phone.ocr(shot)
            status = username_status_from_screen(shot, text, width=self.phone.screen_w, height=self.phone.screen_h)
            self._log(f'Checando usuário {current} (2ª): {status} | OCR: {norm_txt(text)[-140:]}')
            if status == 'available':
                self._log(f'Usuário disponível: {current}')
                return current
            if status == 'taken':
                self._save_error_screenshot('username_taken', shot)
                self.phone.keyevent(123)
                self.phone.shell('input keyevent ' + ' '.join(['67'] * 28))
                self._sleep(0.6)
                current = generate_roblox_username()
                continue
            self._save_error_screenshot('username_unknown', shot)
        raise AccountFlowError('Não foi possível encontrar um nome de usuário disponível.')

    def _type_and_verify_password(self, password: str) -> None:
        """Digita a senha devagar e confere o valor real no campo antes de continuar."""
        for attempt in range(4):
            self.phone.input_text(password)
            self._sleep(0.8)
            edit = self.phone.focused_edit()
            if edit is None:
                self._log('Não consegui ler o campo de senha via uiautomator; seguindo...')
                return
            actual = str(edit.get('text') or '')
            if actual != password:
                # campo oculto (bolinhas): toca no olho para revelar e confere
                if set(actual) <= {'•', '*', '·', ' '} or edit.get('password'):
                    bounds = edit.get('bounds')
                    eye_y = ((bounds[1] + bounds[3]) // 2) if bounds else self.phone.ty(638)
                    self.phone.tap(int(self.phone.tx(955)), int(eye_y))
                    self._sleep(0.5)
                    edit2 = self.phone.focused_edit()
                    if edit2 is not None:
                        actual = str(edit2.get('text') or '')
            if actual == password:
                self._log(f'Senha conferida no campo ({len(password)} caracteres).')
                return
            self._log(f'Senha digitada ficou diferente ({len(actual)} caracteres); limpando e repetindo...')
            self.ensure_password_focus()
            self.phone.clear_focused_field()
            self._sleep(0.4)
        raise AccountFlowError('Não foi possível digitar a senha corretamente no campo.')

    def ensure_password_focus(self) -> None:
        edit = self.phone.focused_edit()
        if edit is not None and edit.get('focused'):
            if not self.phone.input_shown():
                bounds = edit.get('bounds')
                if bounds:
                    self.phone.tap((bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2)
                    self._sleep(1.0)
            return
        self.phone.tap_base(540, 638)
        self._sleep(1.0)

    def _hide_keyboard(self) -> None:
        if self.phone.input_shown():
            self.phone.tap_base(*TAP_IME_ARROW)
            self._sleep(0.9)
        if self.phone.input_shown():
            self.phone.tap_base(*TAP_IME_ARROW)
            self._sleep(0.8)

    def _submit_signup_and_set_password(self, username: str, password: str) -> None:
        self._hide_keyboard()
        self._sleep(0.4)
        self._log('Enviando formulário (Continuar)...')
        self._tap_action([r'^continuar$', r'^avancar$', r'^prosseguir$'], timeout=6.0, desc='Continuar')
        # Pode aparecer o diálogo do GMS "Criar chave de acesso"
        self._wait_for_text(['proteger sua conta', 'chave de acesso'], timeout=25.0, desc='tela de senha')
        self._dismiss_gms_prompt()
        self._sleep(0.5)
        # Garante foco no campo de senha
        if not self.phone.input_shown():
            # tenta focar o campo de senha
            self.phone.tap_base(540, 638)
            self._sleep(1.0)
        self._type_and_verify_password(password)
        self._hide_keyboard()
        self._sleep(0.6)
        self._log('Definindo senha da conta (Adicionar senha)...')
        self._tap_action([r'^adicionar$', r'adicionar senha', r'^salvar$'], timeout=5.0, desc='Adicionar senha')
        self._sleep(1.0)
        # Pode aparecer o diálogo do GMS "Salvar senha"
        for _ in range(3):
            if self._dismiss_gms_prompt():
                break
            self._sleep(0.5)
        # Aguarda home logada (inclui o modal "Continue jogando / verificação de idade")
        self._wait_for_text(
            [
                'destaques',
                'para voce',
                'novidade',
                'dispensar',
                'inicio',
                'continue jogando',
                'verificacao de idade',
                'desbloquear',
                'avatar',
            ],
            timeout=35.0,
            desc='home logada',
        )
        self._dismiss_home_popups()

    def _dismiss_home_popups(self) -> None:
        for _ in range(5):
            shot = self._shot()
            words = self.phone.ocr_words(shot)
            low = norm_txt(' '.join(str(w['text']) for w in words))
            if 'continue jogando' in low or 'para liberar mais jogos' in low:
                close_btn = next(
                    (
                        w for w in words
                        if norm_txt(str(w.get('text') or '')) in {'x', '×', '✕'}
                        and int(w.get('cx') or 0) >= int(self.phone.tx(700))
                        and int(self.phone.ty(450)) <= int(w.get('cy') or 0) <= int(self.phone.ty(950))
                    ),
                    None,
                )
                self._log('Fechando modal de verificação de idade (X)...')
                if close_btn is not None:
                    self.phone.tap(int(close_btn['cx']), int(close_btn['cy']))
                else:
                    self.phone.tap_base(875, 758)
                self._sleep(1.0)
                continue
            target = (
                find_word(words, r'^dispensar$')
                or find_word(words, r'^agora nao$')
                or find_word(words, r'^pular$')
                or find_word(words, r'^fechar$')
            )
            if target is None:
                return
            self._log(f'Fechando popup ("{target["text"]}")...')
            self.phone.tap(int(target['cx']), int(target['cy']))
            self._sleep(1.0)

    def _open_account_info(self) -> None:
        self._log('Abrindo Configurações > Informações da conta...')
        self.phone.tap_base(*TAP_MENU_HAMBURGER)
        self._sleep(1.4)
        shot = self._shot()
        words = self.phone.ocr_words(shot)
        cfg = find_word(words, r'^configu')
        if cfg is None:
            self.phone.tap_base(*TAP_MENU_HAMBURGER)
            self._sleep(1.2)
            shot = self._shot()
            words = self.phone.ocr_words(shot)
            cfg = find_word(words, r'^configu')
        if cfg is None:
            err = self._save_error_screenshot('menu_config', shot)
            raise AccountFlowError(f'Menu Configurações não encontrado. Screenshot: {err}')
        self.phone.tap(int(cfg['cx']), int(cfg['cy']))
        self._sleep(1.6)
        shot = self._shot()
        words = self.phone.ocr_words(shot)
        info = find_word(words, r'^informac')
        if info is None:
            self._sleep(1.2)
            shot = self._shot()
            words = self.phone.ocr_words(shot)
            info = find_word(words, r'^informac')
        if info is None:
            err = self._save_error_screenshot('settings_info', shot)
            raise AccountFlowError(f'Opção Informações da conta não encontrada. Screenshot: {err}')
        self.phone.tap(int(info['cx']), int(info['cy']))
        self._sleep(1.8)
        # Aguarda a tela de informações carregar (WebView pode demorar) e o layout estabilizar
        deadline = time.monotonic() + 45.0
        while time.monotonic() < deadline:
            if self._dismiss_gms_prompt():
                continue
            shot = self._shot()
            words = self.phone.ocr_words(shot)
            email_word = find_word(words, r'^e-?mail$') or find_word(words, r'endereco de e-?mail')
            page_loaded = (
                find_word(words, r'^exibic') is not None
                or find_word(words, r'^usuario$') is not None
            )
            if email_word is not None and page_loaded:
                self._sleep(1.5)  # garante que a página terminou de montar antes do toque
                return
            self._sleep(1.0)
        err = self._save_error_screenshot('account_info', shot)
        raise AccountFlowError(f'Tela de informações da conta não carregou (E-mail). Screenshot: {err}')

    def bind_email(self, email_addr: str) -> Set[str]:
        """Abre o diálogo de e-mail no app, envia o e-mail e retorna os UIDs antigos do IMAP."""
        self._open_account_info()
        shot: Optional[Path] = None
        opened = False
        for attempt in range(3):
            shot = self._shot()
            words = self.phone.ocr_words(shot)
            text = norm_txt(' '.join(str(w['text']) for w in words))
            if 'chave de acesso' in text and 'adicionar meu e-mail' not in text and 'insira' not in text:
                # Modal de chave de acesso abriu por engano: cancela e tenta de novo
                cancel = find_word(words, r'^cancelar$')
                if cancel is not None:
                    self.phone.tap(int(cancel['cx']), int(cancel['cy']))
                else:
                    self.phone.tap_base(107, 995)
                self._sleep(1.2)
                continue
            if 'adicionar meu e-mail' in text or 'insira' in text:
                opened = True
                break
            email_word = find_word(words, r'^e-?mail$') or find_word(words, r'endereco de e-?mail')
            if email_word is None:
                err = self._save_error_screenshot('email_row', shot)
                raise AccountFlowError(f'Linha E-mail não encontrada. Screenshot: {err}')
            pen_y = int(email_word['top'] + email_word['height'] * 1.5)
            self._log(f'Abrindo diálogo de e-mail (tentativa {attempt + 1})...')
            self.phone.tap(int(self.phone.tx(TAP_EMAIL_PENCIL_X)), pen_y)
            self._sleep(1.8)
            shot = self._shot()
            text = norm_txt(self.phone.ocr(shot))
            if 'adicionar meu e-mail' in text or 'insira' in text:
                opened = True
                break
        if not opened:
            err = self._save_error_screenshot('email_dialog', shot)
            raise AccountFlowError(f'Diálogo de e-mail não abriu. Screenshot: {err}')
        shot = self._shot()
        words = self.phone.ocr_words(shot)
        insira = find_word(words, r'insira')
        field_y = int(insira['cy']) if insira is not None else self.phone.ty(TAP_EMAIL_FIELD_FALLBACK[1])
        self.phone.tap(self.phone.screen_w // 2, field_y)
        self._sleep(1.2)
        if not self.phone.input_shown():
            # fallback: campo fica na parte de baixo do diálogo
            self.phone.tap(self.phone.screen_w // 2, self.phone.ty(TAP_EMAIL_FIELD_FALLBACK[1]))
            self._sleep(1.0)
        if not self.phone.input_shown():
            err = self._save_error_screenshot('email_field_focus', shot)
            raise AccountFlowError(f'Campo de e-mail não recebeu foco. Screenshot: {err}')
        self.phone.input_text(email_addr)
        self._sleep(0.6)
        edit = self.phone.focused_edit()
        if edit is not None:
            actual = str(edit.get('text') or '')
            if actual != email_addr:
                self._log(f'Campo de e-mail recebeu {actual!r}; corrigindo...')
                self.phone.clear_focused_field()
                self._sleep(0.4)
                self.phone.input_text(email_addr)
                self._sleep(0.6)
                edit = self.phone.focused_edit()
                actual = str(edit.get('text') or '') if edit is not None else ''
            if actual == email_addr:
                self._log('E-mail conferido no campo.')
        # A tecla de ação do teclado (IME) envia o formulário
        self.phone.tap_base(*TAP_IME_ARROW)
        self._sleep(1.0)
        shot = self._shot()
        text = norm_txt(self.phone.ocr(shot))
        if 'enviado' not in text and 'verificacao' not in text:
            if self.phone.input_shown():
                self._hide_keyboard()
                self._sleep(0.6)
            if not self.phone.input_shown():
                # fallback: botão azul do diálogo
                btn = find_blue_button(shot, width=self.phone.screen_w, height=self.phone.screen_h)
                if btn is not None:
                    self.phone.tap(int(btn['x']), int(btn['y']))
                    self._sleep(1.2)
        shot, text = self._wait_for_text(['enviado', 'verificacao'], timeout=12.0, desc='e-mail enviado')
        self._log(f'E-mail {email_addr} adicionado no app; aguardando confirmação no IMAP...')
        return set()

    def _verify_imap_and_link(
        self,
        *,
        email_addr: str,
        email_password: str,
        provider: str,
        username: str,
        ignore_uids: Set[str],
        timeout_seconds: int = 90,
    ) -> VerificationArtifact:
        art = self.imap.poll_for_verification(
            email_addr,
            email_password,
            provider=provider,
            timeout_seconds=timeout_seconds,
            interval_seconds=3,
            ignore_uids=ignore_uids,
            username=username,
        )
        if art is None:
            raise AccountFlowError(f'E-mail de verificação Roblox não chegou para {email_addr}')
        if not art.verify_url:
            raise AccountFlowError(
                f'E-mail Roblox sem link de verificação (code={art.code!r}); confirme manualmente {email_addr}'
            )
        self._log('Link de verificação recebido; abrindo no Chrome do aparelho...')
        self.phone.shell(
            f'am start -a android.intent.action.VIEW -d {shlex.quote(art.verify_url)} >/dev/null 2>&1'
        )
        deadline = time.monotonic() + 35.0
        verified = False
        last_text = ''
        last_shot: Optional[Path] = None
        while time.monotonic() < deadline:
            self._sleep(0.8)
            shot = self._shot()
            last_shot = shot
            text = norm_txt(self.phone.ocr(shot))
            last_text = text
            if 'verificado' in text or 'obrigado' in text:
                verified = True
                break
            if 'erro' in text or 'expirado' in text or 'invalid' in text:
                break
        try:
            self.phone.shell(f'am force-stop {CHROME_PACKAGE}')
        except Exception:
            pass
        if not verified:
            err = self._save_error_screenshot('verify_link', last_shot)
            raise AccountFlowError(f'Link de verificação não confirmou. Screenshot: {err} | OCR: {last_text[:180]}')
        self._log('E-mail confirmado no link da Roblox.')
        if self.last_partial is not None:
            self.last_partial['stage'] = 'email_verified'
            self.last_partial['verify_uid'] = art.raw_uid
        # Volta ao app Roblox
        self.phone.shell(f'am start -n {ROBLOX_SPLASH_ACTIVITY} >/dev/null 2>&1')
        self._sleep(1.8)
        return art

    def create_account_flow(
        self,
        *,
        email_id: str,
        email_addr: str,
        email_password: str,
        provider: str,
        birth_year_min: int = 1995,
        birth_year_max: int = 2006,
        imap_timeout: int = 90,
    ) -> Dict[str, Any]:
        self.last_partial = None
        self.prepare_fresh_app()
        username = generate_roblox_username()
        password = generate_roblox_password(14, avoid_substring=username)
        target_year = random_adult_birth_year(min_year=birth_year_min, max_year=birth_year_max)
        self._open_signup_date_picker()
        chosen_year = self._set_adult_birth_date(target_year)
        final_username = self._fill_username(username)
        # Se o usuário mudou por colisão, garante senha sem conter o username
        if final_username.lower() in password.lower():
            password = generate_roblox_password(14, avoid_substring=final_username)
        self._submit_signup_and_set_password(final_username, password)
        self.last_partial = {
            'username': final_username,
            'password': password,
            'email_id': email_id,
            'email': email_addr,
            'email_password': email_password,
            'birth_year': chosen_year,
            'stage': 'created',
        }
        self._log(f'Conta criada no app: {final_username} (nascimento 1 Janeiro {chosen_year})')

        # Captura UIDs antigos do IMAP antes de disparar o e-mail
        ignore_uids = self.imap.list_roblox_uids(email_addr, email_password, provider=provider)
        self.bind_email(email_addr)
        if self.last_partial is not None:
            self.last_partial['stage'] = 'email_bind_requested'
        art = self._verify_imap_and_link(
            email_addr=email_addr,
            email_password=email_password,
            provider=provider,
            username=final_username,
            ignore_uids=ignore_uids,
            timeout_seconds=imap_timeout,
        )
        self._log('Extraindo cookie .ROBLOSECURITY do app via backup ADB...')
        cookie = self.backup.extract()
        if not extract_roblosecurity_cookie(cookie):
            raise AccountFlowError('Cookie extraído do backup está vazio/inválido')
        info = fetch_roblox_account_info(cookie)
        auth_name = str(info.get('name') or '')
        if auth_name.lower() != final_username.lower():
            raise AccountFlowError(f'Cookie pertence a {auth_name!r}, esperado {final_username!r}')
        if not info.get('email_verified'):
            raise AccountFlowError(f'Roblox ainda mostra e-mail não verificado para {final_username}')
        self._log(
            f'Cookie validado: {auth_name} (id {info.get("user_id")}) · e-mail verificado={info.get("email_verified")}'
        )
        return {
            'username': final_username,
            'password': password,
            'email_id': email_id,
            'email': email_addr,
            'email_password': email_password,
            'cookies': extract_roblosecurity_cookie(cookie),
            'birth_year': chosen_year,
            'roblox_user_id': info.get('user_id'),
            'email_verified': True,
            'verify_uid': art.raw_uid,
        }


# --------------------------------------------------------------------------- #
# Orquestração / estado / log
# --------------------------------------------------------------------------- #

class CreatorState:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data: Dict[str, Any] = {'version': 1, 'updated_at': '', 'done': {}, 'failed': {}, 'last_error': ''}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                self.data.update(loaded)
                self.data.setdefault('done', {})
                self.data.setdefault('failed', {})
        except Exception:
            pass

    def save(self) -> None:
        self.data['updated_at'] = now_iso()
        tmp = self.path.with_suffix(self.path.suffix + f'.{os.getpid()}.tmp')
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)


class FileLogger:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass

    def __call__(self, msg: str) -> None:
        line = f'[{dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] {msg}'
        print(line, flush=True)
        try:
            with open(self.path, 'a', encoding='utf-8') as fp:
                fp.write(line + '\n')
        except Exception:
            pass


def run_batch(
    *,
    start_id: int,
    end_id: int,
    xlsx_path: Path,
    panel_url: str,
    serial: str,
    state_path: Path,
    log_path: Path,
    birth_year_min: int = 1995,
    birth_year_max: int = 2006,
    imap_timeout: int = 90,
    limit: int = 0,
    skip_emails: Optional[Set[str]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    log = log_fn or FileLogger(log_path)
    log(f'Iniciando criador via app Android · e-mails {start_id}..{end_id} · painel {panel_url}')
    entries = parse_email_queue_xlsx_excel_ids(xlsx_path, start_id=start_id, end_id=end_id)
    if not entries:
        raise CreatorError(f'Nenhum e-mail encontrado na planilha {xlsx_path} para IDs {start_id}..{end_id}')
    log(f'Planilha carregada: {len(entries)} e-mail(s) entre #{start_id} e #{end_id}')

    panel = PanelClient(panel_url)
    panel.health()
    existing_accounts = panel.list_accounts()
    stock_by_email: Dict[str, Dict[str, Any]] = {}
    for acc in existing_accounts:
        em = str(acc.get('email') or '').strip().lower()
        if em and str(acc.get('status') or '').strip().lower() == 'estoque' and str(acc.get('cookies') or '').strip():
            stock_by_email[em] = acc
    log(f'Painel OK · {len(existing_accounts)} conta(s) no total, {len(stock_by_email)} já em estoque com e-mail')

    state = CreatorState(state_path)
    phone = AdbPhone(serial=serial, tmp_dir=state_path.parent / 'adb_tmp', log_fn=log)
    phone.check_device()
    log(f'Aparelho ADB: {phone.serial} · tela {phone.screen_w}x{phone.screen_h}')
    automation = RobloxAppAutomation(phone, log_fn=log, error_dir=state_path.parent / 'adb_app_errors')

    skip_lower = {e.strip().lower() for e in (skip_emails or set()) if e.strip()}
    processed_now = 0
    saved_now = 0
    skipped = 0
    failures: List[Dict[str, Any]] = []

    try:
        for entry in entries:
            email_id = entry['email_id']
            email_addr = entry['email']
            if email_addr.lower() in skip_lower:
                log(f'#{email_id} {email_addr}: ignorado por --skip-email')
                skipped += 1
                continue
            # Idempotência: já está em estoque no painel?
            if email_addr.lower() in stock_by_email:
                acc = stock_by_email[email_addr.lower()]
                if email_id not in state.data['done']:
                    state.data['done'][email_id] = {
                        'email_id': email_id,
                        'email': email_addr,
                        'username': acc.get('username'),
                        'panel_account_id': acc.get('id'),
                        'status': 'saved',
                        'completed_at': now_iso(),
                        'note': 'já existia em estoque no painel',
                    }
                    state.save()
                log(f'#{email_id} {email_addr}: já está em estoque como {acc.get("username")} (pulado)')
                skipped += 1
                continue
            if limit and processed_now >= limit:
                log(f'Limite --limit {limit} atingido; encerrando.')
                break
            processed_now += 1
            log(f'=== #{email_id} {email_addr} ===')
            try:
                result = automation.create_account_flow(
                    email_id=email_id,
                    email_addr=email_addr,
                    email_password=entry['password'],
                    provider=entry['provider'],
                    birth_year_min=birth_year_min,
                    birth_year_max=birth_year_max,
                    imap_timeout=imap_timeout,
                )
                notes = (
                    f'ID_Email #{email_id} · Roblox App (ADB {phone.serial}) · '
                    f'e-mail verificado · nascimento 01/01/{result["birth_year"]} (+18)'
                )
                payload = {
                    'username': result['username'],
                    'password': result['password'],
                    'email': result['email'],
                    'email_password': result['email_password'],
                    'cookies': result['cookies'],
                    'status': 'estoque',
                    'notes': notes,
                }
                acc = panel.save_stock_account_with_webmail(payload)
                panel_id = acc.get('id')
                webmail_link = str(acc.get('webmail_link') or '').strip()
                log(
                    f'Conta salva em ESTOQUE: {result["username"]} (id {panel_id}) · '
                    f'e-mail {email_addr} · webmail {"OK" if webmail_link else "pendente"}'
                )
                state.data['done'][email_id] = {
                    'email_id': email_id,
                    'email': email_addr,
                    'username': result['username'],
                    'password': result['password'],
                    'panel_account_id': panel_id,
                    'roblox_user_id': result['roblox_user_id'],
                    'birth_year': result['birth_year'],
                    'email_verified': True,
                    'webmail_link': webmail_link,
                    'status': 'saved',
                    'completed_at': now_iso(),
                }
                state.data['failed'].pop(email_id, None)
                state.data['last_error'] = ''
                state.save()
                saved_now += 1
                # Limpa o app localmente (sem logout) para a próxima conta
                phone.shell(f'am force-stop {ROBLOX_PACKAGE}')
                phone.shell(f'pm clear {ROBLOX_PACKAGE}')
                log('App limpo localmente (sem logout) para a próxima conta.')
            except FatalCreatorError:
                raise
            except Exception as exc:
                err_text = str(exc)
                log(f'ERRO no e-mail #{email_id}: {err_text}')
                partial = dict(automation.last_partial or {})
                if partial.get('username'):
                    # Salva cookie/credenciais da conta já criada antes de limpar o app
                    try:
                        log(f'Conta já criada ({partial["username"]}); extraindo cookie para não perder...')
                        salvage_cookie = automation.backup.extract()
                        clean_cookie = extract_roblosecurity_cookie(salvage_cookie)
                        if clean_cookie:
                            partial['cookies'] = clean_cookie
                            try:
                                info = fetch_roblox_account_info(clean_cookie)
                                partial['roblox_user_id'] = info.get('user_id')
                                partial['email_verified'] = bool(info.get('email_verified'))
                            except Exception as info_err:
                                partial['info_error'] = str(info_err)
                            log(f'Conta {partial["username"]} preservada no estado (cookie extraído).')
                    except Exception as salvage_err:
                        log(f'Falha ao extrair cookie de recuperação: {salvage_err}')
                        partial['salvage_error'] = str(salvage_err)
                    partial['stage'] = partial.get('stage') or 'created'
                state.data['failed'][email_id] = {
                    'email_id': email_id,
                    'email': email_addr,
                    'error': err_text,
                    'failed_at': now_iso(),
                    **partial,
                }
                state.data['last_error'] = f'#{email_id}: {err_text}'
                state.save()
                failures.append({'email_id': email_id, 'email': email_addr, 'error': err_text})
                # Limpa app para tentar próximo e-mail
                try:
                    phone.shell(f'am force-stop {ROBLOX_PACKAGE}')
                    phone.shell(f'pm clear {ROBLOX_PACKAGE}')
                except Exception:
                    pass
                if is_fatal_block_error(err_text):
                    raise FatalCreatorError(f'Bloqueio/desafio detectado: {err_text}') from exc
            finally:
                state.save()
    finally:
        try:
            phone.shell(f'am force-stop {CHROME_PACKAGE}')
        except Exception:
            pass

    summary = {
        'ok': True,
        'start_id': start_id,
        'end_id': end_id,
        'found': len(entries),
        'skipped': skipped,
        'processed_now': processed_now,
        'saved_now': saved_now,
        'failures': failures,
        'state_file': str(state_path),
        'log_file': str(log_path),
    }
    log(
        f'Fim: {saved_now} salva(s) agora · {skipped} pulada(s) · '
        f'{len(failures)} falha(s) · total no estado: {len(state.data["done"])}'
    )
    return summary


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            'Cria contas Roblox automaticamente pelo app Android (ADB, sem root), '
            'vincula e-mails da planilha e salva tudo em estoque no Painel VSPhone.'
        )
    )
    parser.add_argument('--start-id', type=int, default=800, help='ID inicial da planilha (padrão: 800)')
    parser.add_argument('--end-id', type=int, default=900, help='ID final da planilha (padrão: 900)')
    parser.add_argument('--xlsx', default=str(DEFAULT_XLSX_PATH), help='Caminho da planilha emails_500_a_1000.xlsx')
    parser.add_argument('--panel-url', default=DEFAULT_PANEL_URL, help='URL do Painel VSPhone (padrão: http://127.0.0.1:8788)')
    parser.add_argument('--serial', default=DEFAULT_SERIAL, help='Serial do aparelho ADB (padrão: único conectado)')
    parser.add_argument('--state-file', default=str(DEFAULT_STATE_PATH), help='Arquivo de estado/checkpoint')
    parser.add_argument('--log-file', default=str(DEFAULT_LOG_PATH), help='Arquivo de log')
    parser.add_argument('--birth-year-min', type=int, default=1995, help='Ano mínimo de nascimento (padrão: 1995)')
    parser.add_argument('--birth-year-max', type=int, default=2006, help='Ano máximo de nascimento (padrão: 2006, garante +18)')
    parser.add_argument('--imap-timeout', type=int, default=90, help='Timeout em segundos aguardando e-mail no IMAP')
    parser.add_argument('--limit', type=int, default=0, help='Processa no máximo N contas novas nesta execução (0 = todas)')
    parser.add_argument('--skip-email', action='append', default=[], help='E-mail específico para ignorar (repetível)')
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        summary = run_batch(
            start_id=int(args.start_id),
            end_id=int(args.end_id),
            xlsx_path=Path(args.xlsx),
            panel_url=args.panel_url,
            serial=args.serial,
            state_path=Path(args.state_file),
            log_path=Path(args.log_file),
            birth_year_min=int(args.birth_year_min),
            birth_year_max=int(args.birth_year_max),
            imap_timeout=int(args.imap_timeout),
            limit=int(args.limit),
            skip_emails=set(args.skip_email or []),
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if not summary.get('failures') else 2
    except CreatorError as exc:
        print(f'ERRO: {exc}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('Interrompido pelo usuário.', file=sys.stderr)
        return 130


if __name__ == '__main__':
    raise SystemExit(main())

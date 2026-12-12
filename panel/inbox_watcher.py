"""Parser de lotes `user:pass:cookie` e monitor de pasta `importar_clones/` -> `importados/`."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from panel.store import AccountStore

_COOKIE_MARKERS = (
    '.ROBLOSECURITY=_|WARNING:',
    '.roblosecurity=_|WARNING:',
    '_|WARNING:',
)


def _strip_cookie_prefix(raw_cookie: str) -> str:
    c = (raw_cookie or '').strip()
    if c.lower().startswith('.roblosecurity='):
        c = c.split('=', 1)[1].strip()
    if c.startswith('"') and c.endswith('"') and len(c) > 2:
        c = c[1:-1].strip()
    return c


def parse_bulk_line(line: str) -> Optional[Dict[str, Any]]:
    """Interpreta uma linha nos formatos:
    - `user:pass:_|WARNING:...`
    - `user:pass:email:email_pass:_|WARNING:...`
    - `user:pass:email:_|WARNING:...`
    - `user:pass` / `user:pass:email:email_pass`
    Suporta separadores `:`, `|` e `;` sem jamais quebrar o cookie em `_|WARNING:`.
    """
    s = (line or '').strip()
    if not s or s.startswith('#'):
        return None

    cookie_val = ''
    prefix = s
    marker_idx = -1
    for marker in _COOKIE_MARKERS:
        idx = s.find(marker)
        if idx != -1:
            marker_idx = idx
            break

    if marker_idx != -1:
        raw_cookie = s[marker_idx:].strip()
        cookie_val = _strip_cookie_prefix(raw_cookie)
        prefix = s[:marker_idx].rstrip(':|; \t')

    sep = '|' if '|' in prefix else (';' if ';' in prefix else ':')
    parts = [p.strip() for p in prefix.split(sep)] if prefix else []

    if not parts or not parts[0]:
        return None

    item: Dict[str, Any] = {'username': parts[0]}
    if len(parts) >= 2 and parts[1]:
        item['password'] = parts[1]
    if len(parts) >= 3 and parts[2]:
        item['email'] = parts[2]
    if len(parts) >= 4 and parts[3]:
        item['email_password'] = parts[3]
    if len(parts) >= 5 and parts[4] and not cookie_val:
        cookie_val = _strip_cookie_prefix(parts[4])
    if cookie_val:
        item['cookies'] = cookie_val
    return item


def parse_bulk_text(text: str, *, default_status: str = '') -> List[Dict[str, Any]]:
    """Converte texto colado ou arquivo `.txt` (`user:pass:cookie`, etc. ou JSON) em registros."""
    raw = (text or '').strip()
    if not raw:
        return []
    if raw.startswith('[') or raw.startswith('{'):
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            entries = [loaded]
        elif isinstance(loaded, list):
            entries = [x for x in loaded if isinstance(x, dict)]
        else:
            entries = []
    else:
        entries = []
        for line in raw.splitlines():
            parsed = parse_bulk_line(line)
            if parsed is not None:
                entries.append(parsed)

    if default_status:
        for e in entries:
            if not str(e.get('status') or '').strip():
                e['status'] = default_status
    return entries


def _unique_dest(dest_dir: Path, filename: str) -> Path:
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    stamp = dt.datetime.now().strftime('%Y%m%d_%H%M%S')
    idx = 0
    while True:
        tag = f'{stamp}' if idx == 0 else f'{stamp}_{idx}'
        alt = dest_dir / f'{stem}_{tag}{suffix}'
        if not alt.exists():
            return alt
        idx += 1


class InboxFolderWatcher:
    """Monitora uma pasta de arquivos `.txt`, importa clones no painel e move para `importados/`."""

    def __init__(
        self,
        watch_dir: Path,
        store: AccountStore,
        *,
        poll_interval_seconds: float = 3.0,
        default_status: str = 'estoque',
        notify_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.watch_dir = Path(watch_dir)
        self.imported_dir = self.watch_dir / 'importados'
        self.errors_dir = self.watch_dir / 'erros'
        self.store = store
        self.poll_interval_seconds = max(0.5, float(poll_interval_seconds))
        self.default_status = default_status
        self._notify = notify_fn or (lambda msg: print(f'[inbox] {msg}', flush=True))
        self._stop_evt = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._history: List[Dict[str, Any]] = []
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        for d in (self.watch_dir, self.imported_dir, self.errors_dir):
            d.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass

    def _wait_stable(self, path: Path, settle_seconds: float = 0.25) -> bool:
        try:
            st1 = path.stat()
            if settle_seconds > 0:
                time.sleep(settle_seconds)
            st2 = path.stat()
            return st1.st_size == st2.st_size and st1.st_mtime_ns == st2.st_mtime_ns
        except OSError:
            return False

    def _list_pending_files(self) -> List[Path]:
        if not self.watch_dir.is_dir():
            return []
        files: List[Path] = []
        for p in sorted(self.watch_dir.iterdir(), key=lambda x: x.name.lower()):
            if not p.is_file():
                continue
            if p.name.startswith('.'):
                continue
            if p.suffix.lower() not in ('.txt', '.json'):
                continue
            files.append(p)
        return files

    def process_file(self, path: Path, *, check_stability: bool = True) -> Dict[str, Any]:
        if check_stability and not self._wait_stable(path):
            return {'file': path.name, 'skipped': True, 'reason': 'writing_in_progress'}

        raw_text = path.read_text(encoding='utf-8', errors='replace')
        try:
            entries = parse_bulk_text(raw_text, default_status=self.default_status)
        except Exception as err:
            err_dst = _unique_dest(self.errors_dir, path.name)
            shutil.move(str(path), str(err_dst))
            (err_dst.with_suffix(err_dst.suffix + '.erro.txt')).write_text(f'Falha ao ler arquivo: {err}\n', encoding='utf-8')
            rec = {
                'at': dt.datetime.now().isoformat(timespec='seconds'),
                'file': path.name,
                'ok': False,
                'created': 0,
                'updated': 0,
                'errors': [str(err)],
                'moved_to': str(err_dst),
            }
            self._notify(f'{path.name} -> ERRO ({err}); movido para {err_dst.name}')
            return rec

        res = self.store.bulk_import(entries, default_status=self.default_status, preserve_existing_status=True)
        moved_dst = _unique_dest(self.imported_dir, path.name)
        shutil.move(str(path), str(moved_dst))
        try:
            os.chmod(moved_dst, 0o600)
        except OSError:
            pass

        if res['errors']:
            err_report = _unique_dest(self.errors_dir, f'{path.stem}.erros.txt')
            err_report.write_text('\n'.join(res['errors']) + '\n', encoding='utf-8')

        rec = {
            'at': dt.datetime.now().isoformat(timespec='seconds'),
            'file': path.name,
            'ok': True,
            'entries_found': len(entries),
            'created': res['created'],
            'updated': res['updated'],
            'errors': res['errors'],
            'moved_to': str(moved_dst),
        }
        self._notify(
            f'{path.name}: {len(entries)} linhas -> +{res["created"]} novas, '
            f'{res["updated"]} atualizadas, {len(res["errors"])} erros -> movido para importados/{moved_dst.name}'
        )
        return rec

    def scan_once(self, *, check_stability: bool = True) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        with self._lock:
            self._ensure_dirs()
            for p in self._list_pending_files():
                rec = self.process_file(p, check_stability=check_stability)
                if not rec.get('skipped'):
                    self._history.insert(0, rec)
                    self._history = self._history[:30]
                    results.append(rec)
        return results

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            pending = [p.name for p in self._list_pending_files()]
            return {
                'watch_dir': str(self.watch_dir),
                'imported_dir': str(self.imported_dir),
                'errors_dir': str(self.errors_dir),
                'pending_files': pending,
                'recent': list(self._history[:15]),
            }

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name='vsphone-inbox-watcher', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            try:
                self.scan_once(check_stability=True)
            except Exception as err:
                self._notify(f'Aviso no monitor de pasta: {err}')
            self._stop_evt.wait(self.poll_interval_seconds)

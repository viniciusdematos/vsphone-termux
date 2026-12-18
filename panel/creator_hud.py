"""Compilação sob demanda e controle de processo da barra flutuante nativa macOS (NSPanel + WKWebView)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
from typing import Any, Callable, Dict, Optional

ROOT = Path(__file__).resolve().parent


def build_hud_binary(root: Path = ROOT) -> Path:
    """Compila `panel/creator_hud.swift` em `panel/data/native/creator-hud` com cache SHA-256."""
    if sys.platform != 'darwin':
        raise RuntimeError('A barra flutuante nativa só está disponível no macOS.')
    source = Path(root) / 'creator_hud.swift'
    if not source.is_file():
        raise FileNotFoundError(f'Fonte Swift da barra flutuante não encontrado: {source}')

    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    directory = Path(root) / 'data' / 'native'
    binary = directory / 'creator-hud'
    stamp = directory / 'creator-hud.sha256'
    if binary.is_file() and os.access(binary, os.X_OK) and stamp.is_file() and stamp.read_text(encoding='ascii', errors='ignore').strip() == digest:
        return binary

    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f'creator-hud.{os.getpid()}.tmp'
    try:
        result = subprocess.run(
            [
                '/usr/bin/xcrun',
                'swiftc',
                '-parse-as-library',
                '-swift-version',
                '5',
                '-O',
                '-framework',
                'AppKit',
                '-framework',
                'WebKit',
                str(source),
                '-o',
                str(temporary),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(
                'Falha ao compilar a barra flutuante Swift (instale Command Line Tools com xcode-select --install): '
                + (result.stderr or result.stdout)[-2500:]
            )
        temporary.replace(binary)
        os.chmod(binary, 0o755)
        stamp.write_text(digest + '\n', encoding='ascii')
    finally:
        temporary.unlink(missing_ok=True)
    return binary


class FloatingHudManager:
    """Mantém no máximo uma instância da barra flutuante nativa associada ao servidor do painel."""

    def __init__(
        self,
        *,
        root: Path = ROOT,
        build_fn: Optional[Callable[[Path], Path]] = None,
        spawn_fn: Optional[Callable[[Path, str], Any]] = None,
    ) -> None:
        self._root = Path(root)
        self._build_fn = build_fn or build_hud_binary
        self._spawn_fn = spawn_fn or self._default_spawn
        self._lock = threading.Lock()
        self._proc: Optional[Any] = None
        self._last_url: str = ''

    @staticmethod
    def _default_spawn(binary: Path, url: str) -> subprocess.Popen:
        return subprocess.Popen(
            [str(binary), '--url', url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def _is_alive_locked(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            running = self._is_alive_locked()
            pid = int(self._proc.pid) if running and self._proc is not None else None
            if not running:
                self._proc = None
            return {
                'supported': sys.platform == 'darwin',
                'running': running,
                'pid': pid,
                'url': self._last_url if running else '',
            }

    def open_or_focus(self, hud_url: str) -> Dict[str, Any]:
        with self._lock:
            if self._is_alive_locked() and self._proc is not None:
                if self._last_url == hud_url:
                    try:
                        os.kill(self._proc.pid, signal.SIGUSR1)
                    except OSError:
                        pass
                    return {
                        'ok': True,
                        'focused': True,
                        'running': True,
                        'pid': int(self._proc.pid),
                        'url': hud_url,
                    }
                self._terminate_locked()

            binary = self._build_fn(self._root)
            self._proc = self._spawn_fn(binary, hud_url)
            self._last_url = hud_url
            return {
                'ok': True,
                'focused': False,
                'running': True,
                'pid': int(self._proc.pid),
                'url': hud_url,
            }

    def _terminate_locked(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        self._proc = None
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def close(self) -> Dict[str, Any]:
        with self._lock:
            was_running = self._is_alive_locked()
            self._terminate_locked()
            return {'ok': True, 'was_running': was_running, 'running': False}

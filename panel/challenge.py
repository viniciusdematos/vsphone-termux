"""Native macOS Press and Hold input; game entry is verified separately from Roblox logs."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional

from panel.roblox_mac import _log_event

ROOT = Path(__file__).resolve().parent


class ChallengeRecoverableError(ValueError):
    """Raised when Mac Press and Hold hits attempt limit or visual Roblox error dialog."""


@dataclass(frozen=True)
class ChallengeConfig:
    enabled: bool = True
    hold_seconds: float = 25.0
    scan_interval_seconds: float = 1.0
    retry_delay_seconds: float = 4.0
    max_attempts: int = 3
    max_recovery_attempts: int = 0

    @classmethod
    def from_config(cls, raw: Dict[str, Any]) -> 'ChallengeConfig':
        value = raw.get('challenge', {})
        if not isinstance(value, dict):
            raise ValueError('challenge deve ser um objeto JSON')
        unknown = set(value) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError('Opções challenge desconhecidas: ' + ', '.join(sorted(unknown)))
        cfg = cls(**value)
        if not isinstance(cfg.enabled, bool):
            raise ValueError('challenge.enabled deve ser booleano')
        for name, low, high in (
            ('hold_seconds', 1, 30), ('scan_interval_seconds', 0.25, 30), ('retry_delay_seconds', 1, 60)
        ):
            val = getattr(cfg, name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or not low <= val <= high:
                raise ValueError(f'challenge.{name} deve estar entre {low} e {high} segundos')
        if type(cfg.max_attempts) is not int or not 1 <= cfg.max_attempts <= 10:
            raise ValueError('challenge.max_attempts deve estar entre 1 e 10')
        if type(cfg.max_recovery_attempts) is not int or not 0 <= cfg.max_recovery_attempts <= 100:
            raise ValueError('challenge.max_recovery_attempts deve estar entre 0 e 100')
        return cfg


def build_helper(root: Path = ROOT) -> Path:
    source = Path(root) / 'press_hold.swift'
    if not source.is_file():
        raise ValueError(f'Helper nativo ausente: {source}')
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    directory = Path(root) / 'data/native'
    binary = directory / 'press-hold'
    stamp = directory / 'source.sha256'
    if binary.is_file() and os.access(binary, os.X_OK) and stamp.is_file() and stamp.read_text().strip() == digest:
        return binary
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f'press-hold.{os.getpid()}.tmp'
    try:
        result = subprocess.run(
            ['/usr/bin/xcrun', 'swiftc', '-parse-as-library', '-swift-version', '5', '-O',
             str(source), '-o', str(temporary)],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode:
            raise ValueError('Falha ao compilar helper Swift; instale Command Line Tools. ' + result.stderr[-3000:])
        temporary.replace(binary)
        stamp.write_text(digest + '\n', encoding='ascii')
    finally:
        temporary.unlink(missing_ok=True)
    return binary


def invoke(binary: Path, *args: str, timeout: float = 15.0) -> Dict[str, Any]:
    process = subprocess.Popen([str(binary), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        process.terminate()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
        raise
    try:
        reply = json.loads(stdout)
    except (ValueError, TypeError) as err:
        detail = stderr.strip()[-1000:]
        raise ValueError(
            f'Helper Press and Hold não retornou JSON válido (código {process.returncode})' +
            (f': {detail}' if detail else '')
        ) from err
    if not isinstance(reply, dict):
        raise ValueError('Resposta inválida do helper Press and Hold')
    if process.returncode or reply.get('status') == 'error':
        raise ValueError(reply.get('reason', 'Helper Press and Hold falhou'))
    return reply


def check_permissions(binary: Path) -> Dict[str, Any]:
    return invoke(binary, 'check')


class ChallengeController:
    def __init__(
        self, binary: Path, cfg: ChallengeConfig, *, log_path: Optional[Path] = None,
        alias: str = 'mac',
        root: Optional[Path] = None,
        notify_fn: Callable[[str], None] = print,
        invoke_fn: Callable[..., Dict[str, Any]] = invoke,
        clock_fn: Callable[[], float] = time.monotonic,
    ):
        self.binary, self.cfg, self.log_path = binary, cfg, log_path
        self.alias, self.root = alias, root
        self.notify_fn, self.invoke_fn, self.clock_fn = notify_fn, invoke_fn, clock_fn
        self.attempts = 0
        self.next_scan = 0.0

    def prepare(self) -> None:
        report = self.invoke_fn(self.binary, 'check')
        missing = [name for name in ('accessibility', 'screen_recording') if report.get(name) is not True]
        if missing:
            raise ValueError(
                'Automação Press and Hold sem permissões: ' + ', '.join(missing) +
                '. Autorize Acessibilidade e Gravação de Tela em Ajustes do Sistema > Privacidade e Segurança; '
                'depois execute `python3 -m panel.challenge` no mesmo aplicativo/terminal e reinicie o painel.'
            )

    def reset(self) -> None:
        self.attempts = 0
        self.next_scan = 0.0

    def dismiss_error(self, pids: List[int]) -> Optional[Dict[str, Any]]:
        if len(pids) != 1:
            return None
        try:
            report = self.invoke_fn(self.binary, 'dismiss-error', str(pids[0]), timeout=15)
        except (ValueError, OSError, subprocess.SubprocessError):
            return None
        if report.get('status') == 'dismissed':
            btn = report.get('button') or 'Cancel'
            self.notify_fn(f'Diálogo de erro no Roblox fechado clicando em "{btn}".')
            _log_event(self.log_path, 'mac_error_dismissed', **report)
        return report

    def poll(self, pids: List[int], remaining_seconds: float) -> None:
        now = self.clock_fn()
        if not pids or now < self.next_scan:
            return
        # Leave enough time for recognition, focusing, input, and cleanup within the join deadline.
        budget = self.cfg.hold_seconds + 10.0
        if remaining_seconds < budget:
            return
        self.next_scan = now + self.cfg.scan_interval_seconds
        if len(pids) != 1:
            raise ValueError('Mais de um Roblox oficial ativo; alvo Press and Hold ambíguo')
        if self.attempts >= self.cfg.max_attempts:
            report = self.invoke_fn(self.binary, 'scan', str(pids[0]), timeout=10)
            if report.get('error_dialog'):
                raise ChallengeRecoverableError(
                    f'Erro na tela do Roblox: {report.get("error_text") or "Join Error"}'
                )
            if report.get('status') == 'found':
                raise ChallengeRecoverableError('Limite de tentativas Press and Hold atingido; desafio continua visível')
            if report.get('status') != 'not_found':
                raise ValueError('Estado desconhecido do helper Press and Hold')
            return
        report = self.invoke_fn(
            self.binary, 'attempt', str(pids[0]), str(self.cfg.hold_seconds), timeout=budget,
        )
        status = report.get('status')
        if status == 'held':
            self.attempts += 1
            self.next_scan = self.clock_fn() + self.cfg.retry_delay_seconds
            self.notify_fn(f'Press and Hold: interação {self.attempts}/{self.cfg.max_attempts} enviada; aguardando entrada nos logs...')
            _log_event(self.log_path, 'mac_challenge_input', attempt=self.attempts, **report)
        elif status == 'error_dialog':
            _log_event(self.log_path, 'mac_error_dialog_seen', **report)
            raise ChallengeRecoverableError(
                f'Erro na tela do Roblox: {report.get("error_text") or "Join Error"}'
            )
        elif status == 'occluded':
            _log_event(self.log_path, 'mac_challenge_occluded', **report)
        elif status not in ('not_found', 'window_moved'):
            raise ValueError('Estado desconhecido do helper Press and Hold')


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description='Compila o helper Press and Hold e consulta permissões, sem produzir input.')
    parser.parse_args()
    try:
        binary = build_helper()
        report = check_permissions(binary)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if all(report.get(key) is True for key in ('accessibility', 'screen_recording')) else 1
    except (ValueError, OSError, subprocess.SubprocessError) as err:
        print(str(err), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

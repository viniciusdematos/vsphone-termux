#!/usr/bin/env python3
"""Utilitário interativo de terminal para colar `user:pass:cookie` e gerar `.txt` na pasta importar_clones/."""
from __future__ import annotations

import argparse
import codecs
import datetime as dt
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import termios
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from panel.inbox_watcher import parse_bulk_line, parse_bulk_text

DEFAULT_INBOX_DIR = Path(__file__).resolve().parent / 'importar_clones'
DEFAULT_PANEL_PORT = int(os.environ.get('VSPHONE_PANEL_PORT', '8788'))


def extract_valid_clones(raw_text: str) -> Tuple[List[Dict[str, Any]], List[str], List[str]]:
    """Valida texto colado e separa entradas válidas, linhas limpas e linhas inválidas."""
    text = (raw_text or '').strip()
    if not text:
        return [], [], []

    if text.startswith('[') or text.startswith('{'):
        entries = parse_bulk_text(text, default_status='estoque')
        clean_lines = [json.dumps(entries, ensure_ascii=False, indent=2)] if entries else []
        return entries, clean_lines, []

    entries = []
    clean_lines: List[str] = []
    invalid_lines: List[str] = []
    for raw_line in text.splitlines():
        s = raw_line.strip()
        if not s or s.startswith('#'):
            continue
        parsed = parse_bulk_line(s)
        if parsed is not None and (parsed.get('cookies') or parsed.get('password')):
            parsed.setdefault('status', 'estoque')
            entries.append(parsed)
            clean_lines.append(s)
        else:
            invalid_lines.append(s)
    return entries, clean_lines, invalid_lines


def _describe_entry(entry: Dict[str, Any]) -> str:
    user = str(entry.get('username') or '?')
    has_pw = 'sim' if entry.get('password') else 'não'
    cookie = str(entry.get('cookies') or '')
    if cookie:
        has_warn = '_|WARNING:' in cookie
        ck_info = f'OK ({len(cookie)} chars)' if has_warn else f'presente ({len(cookie)} chars, sem _|WARNING:)'
    else:
        ck_info = 'AUSENTE'
    extra = f' | email={entry["email"]}' if entry.get('email') else ''
    return f'{user} | senha={has_pw}{extra} | cookie={ck_info}'


def _unique_txt_path(out_dir: Path, *, now: Optional[dt.datetime] = None) -> Path:
    stamp = (now or dt.datetime.now()).strftime('%Y%m%d_%H%M%S')
    base = out_dir / f'clones_{stamp}.txt'
    if not base.exists():
        return base
    idx = 1
    while True:
        cand = out_dir / f'clones_{stamp}_{idx}.txt'
        if not cand.exists():
            return cand
        idx += 1


def write_clones_txt(out_dir: Path, raw_text: str) -> Dict[str, Any]:
    """Cria atomicamente um `.txt` em `out_dir` com permissão 0600 (sem risco de leitura parcial)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(out_dir, 0o700)
    except OSError:
        pass

    entries, clean_lines, invalid_lines = extract_valid_clones(raw_text)
    if not entries:
        return {
            'ok': False,
            'error': 'Nenhuma conta válida identificada no texto colado.',
            'entries': [],
            'invalid_lines': invalid_lines,
        }

    dest = _unique_txt_path(out_dir)
    tmp_path = out_dir / f'.{dest.name}.tmp.{os.getpid()}'
    content = '\n'.join(clean_lines).rstrip('\n') + '\n'
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return {
        'ok': True,
        'path': str(dest),
        'entries': entries,
        'invalid_lines': invalid_lines,
    }


def trigger_panel_inbox_scan(port: int = DEFAULT_PANEL_PORT, *, timeout: float = 3.0) -> Optional[Dict[str, Any]]:
    """Aciona o scan imediato do painel local se ele estiver rodando na porta configurada."""
    url = f'http://127.0.0.1:{int(port)}/api/inbox/scan'
    req = urllib.request.Request(
        url,
        data=b'{}',
        headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
            return json.loads(raw) if raw.strip() else {'ok': True}
    except (urllib.error.URLError, OSError, ValueError):
        return None


def read_macos_clipboard() -> str:
    try:
        out = subprocess.check_output(['pbpaste'], stderr=subprocess.DEVNULL)
        return out.decode('utf-8', errors='replace')
    except Exception:
        return ''


def read_multiline_unlimited(stream_fd: Optional[int] = None) -> str:
    """Lê linhas arbitrariamente longas (contorna o limite PC_MAX_CANON=1024 do TTY no macOS)."""
    fd = sys.stdin.fileno() if stream_fd is None else stream_fd
    if not os.isatty(fd):
        return os.read(fd, 8 * 1024 * 1024).decode('utf-8', errors='replace') if stream_fd is not None else sys.stdin.read()

    orig_attrs = termios.tcgetattr(fd)
    new_attrs = termios.tcgetattr(fd)
    new_attrs[3] &= ~(termios.ICANON | termios.ECHO)
    new_attrs[3] |= termios.ISIG
    new_attrs[6][termios.VMIN] = 1
    new_attrs[6][termios.VTIME] = 0

    decoder = codecs.getincrementaldecoder('utf-8')('replace')
    lines: List[str] = []
    cur: List[str] = []
    in_paste = False
    esc_buf = ''
    last_was_cr = False

    def flush_line() -> bool:
        """Processa a linha atual. Retorna True quando o usuário sinalizou fim da entrada."""
        nonlocal cur
        line = ''.join(cur)
        cur = []
        stripped = line.strip()
        if not stripped:
            if lines and not in_paste:
                ready, _, _ = select.select([fd], [], [], 0.05)
                if not ready:
                    return True
            return False

        if not lines and stripped.lower() in ('v', 'clip', 'clipboard'):
            clip = read_macos_clipboard()
            if clip.strip():
                lines.extend(clip.splitlines())
                print(f'  [clipboard] Lido da área de transferência ({len(clip.splitlines())} linha(s)).', flush=True)
                return True
            print('  [clipboard] Área de transferência vazia. Cole com Cmd+V.', flush=True)
            return False

        lines.append(line)
        parsed = parse_bulk_line(stripped)
        if parsed is not None and (parsed.get('cookies') or parsed.get('password')):
            print(f'  [+] {_describe_entry(parsed)}', flush=True)
        elif stripped.startswith('{') or stripped.startswith('['):
            print('  [+] JSON detectado...', flush=True)
        else:
            print(f'  [!] Linha ignorada (esperado user:pass:cookie): {stripped[:40]}', flush=True)
        if not in_paste:
            ready, _, _ = select.select([fd], [], [], 0.05)
            if not ready:
                print('      (cole outra conta ou aperte Enter novamente para salvar o .txt)', flush=True)
        return False

    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, new_attrs)
        sys.stdout.write('\x1b[?2004h')
        sys.stdout.flush()

        done = False
        while not done:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            text = decoder.decode(chunk)
            for ch in text:
                if esc_buf:
                    esc_buf += ch
                    if esc_buf == '\x1b[200~':
                        in_paste = True
                        esc_buf = ''
                    elif esc_buf == '\x1b[201~':
                        in_paste = False
                        esc_buf = ''
                    elif len(esc_buf) >= 8 or (len(esc_buf) >= 3 and ch.isalpha()) or ch == '~':
                        esc_buf = ''
                    continue

                if ch == '\x1b':
                    esc_buf = '\x1b'
                    continue

                if ch == '\x04':  # Ctrl+D
                    if cur:
                        flush_line()
                    done = True
                    break

                if ch == '\r':
                    last_was_cr = True
                    if flush_line():
                        done = True
                        break
                    continue

                if ch == '\n':
                    if last_was_cr:
                        last_was_cr = False
                        continue
                    if flush_line():
                        done = True
                        break
                    continue

                last_was_cr = False
                if ch in ('\x7f', '\x08'):
                    if cur:
                        cur.pop()
                    continue

                if ch >= ' ' or ch == '\t':
                    cur.append(ch)
    finally:
        sys.stdout.write('\x1b[?2004l')
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, orig_attrs)

    if cur:
        flush_line()
    return '\n'.join(lines)


def _prompt_continue() -> bool:
    try:
        ans = input('\nDeseja colar mais contas? [s/N]: ').strip().lower()
    except EOFError:
        return False
    return ans in ('s', 'sim', 'y', 'yes')


def run_interactive(out_dir: Path, *, panel_port: int = DEFAULT_PANEL_PORT) -> int:
    print('======================================================')
    print('  COLAR CLONES -> TXT AUTOMÁTICO (PAINEL VSPHONE)')
    print('======================================================')
    print(f'Pasta alvo: {out_dir}')
    print('Formatos aceitos: user:pass:_|WARNING:... | user:pass:email:email_pass:_|WARNING:...')
    print('')

    while True:
        print('Cole 1 ou mais linhas (Cmd+V) — o cookie fica oculto na tela por segurança.')
        print('• Aperte Enter em uma linha vazia (ou Ctrl+D) para salvar o .txt')
        print('• Ou digite "v" + Enter para puxar direto do Cmd+C (área de transferência)\n')

        try:
            raw_text = read_multiline_unlimited()
        except KeyboardInterrupt:
            print('\nCancelado.')
            return 0

        if not raw_text.strip():
            print('\nNenhuma linha colada.')
            if not _prompt_continue():
                return 0
            continue

        result = write_clones_txt(out_dir, raw_text)
        if not result.get('ok'):
            print(f'\n[ERRO] {result.get("error")}')
            if not _prompt_continue():
                return 1
            continue

        entries = result['entries']
        invalid = result['invalid_lines']
        txt_path = Path(result['path'])
        with_cookie = sum(1 for e in entries if e.get('cookies'))
        without_cookie = len(entries) - with_cookie

        print(f'\n[OK] Arquivo criado: {txt_path.name}')
        print(f'     Contas válidas: {len(entries)} (com cookie: {with_cookie}, sem cookie: {without_cookie})')
        if invalid:
            print(f'     Linhas ignoradas: {len(invalid)}')
        if without_cookie > 0:
            print('     [AVISO] Há conta(s) sem cookie .ROBLOSECURITY — elas entram no painel, mas não serão puxadas pelo pull-cookie.')

        scan = trigger_panel_inbox_scan(port=panel_port)
        if scan and scan.get('ok'):
            recs = scan.get('results') or []
            created = sum(int(r.get('created') or 0) for r in recs)
            updated = sum(int(r.get('updated') or 0) for r in recs)
            if recs:
                print(f'[PAINEL] Importado na hora no Painel VSPhone (: {panel_port}): +{created} nova(s), {updated} atualizada(s).')
                print('         O .txt já foi movido automaticamente para importados/.')
            else:
                print(f'[PAINEL] Painel VSPhone (:{panel_port}) ativo — arquivo já processado pelo monitor automático.')
        else:
            print(f'[AVISO] Painel VSPhone (:{panel_port}) não respondeu agora. O arquivo ficou salvo em {txt_path.name}')
            print('        e será importado automaticamente assim que você abrir PAINEL VSPHONE.command.')

        if not _prompt_continue():
            return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Cola user:pass:cookie no terminal e cria o .txt automático em importar_clones/.')
    p.add_argument('--out-dir', type=Path, default=DEFAULT_INBOX_DIR, help='Pasta importar_clones/')
    p.add_argument('--panel-port', type=int, default=DEFAULT_PANEL_PORT, help='Porta do Painel VSPhone local (padrão: 8788)')
    p.add_argument('--from-clipboard', action='store_true', help='Lê direto do pbpaste e cria o .txt sem modo interativo')
    p.add_argument('--stdin', action='store_true', help='Lê direto do stdin (pipe) e cria o .txt sem modo interativo')
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.from_clipboard or args.stdin:
        raw = read_macos_clipboard() if args.from_clipboard else sys.stdin.read()
        res = write_clones_txt(args.out_dir, raw)
        if not res.get('ok'):
            print(f'ERRO: {res.get("error")}', file=sys.stderr)
            return 1
        scan = trigger_panel_inbox_scan(port=args.panel_port)
        print(json.dumps({'ok': True, 'path': res['path'], 'count': len(res['entries']), 'panel_scan': bool(scan and scan.get('ok'))}, ensure_ascii=False))
        return 0
    return run_interactive(args.out_dir, panel_port=args.panel_port)


if __name__ == '__main__':
    raise SystemExit(main())

"""Gerador de "Links Mágicos" do webmail (Vercel) para contas vendidas.

A página https://webmail-ochre.vercel.app/gerador chama `POST /api/generate`
com `{adminPassword, text, baseUrl}` e devolve um link de acesso direto ao
webmail por conta (email:senha). Este módulo automatiza essa chamada para que
toda conta nova criada no painel já nasça com seu link pronto.

Segurança: a senha de administrador NÃO fica no código. Ela é lida de:
  1. variável de ambiente `WEBMAIL_ADMIN_PASSWORD`; ou
  2. arquivo local `panel/data/webmail_admin.json` (fora do git, chmod 0600)
     no formato {"admin_password": "...", "base_url": "https://..."}.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_BASE_URL = 'https://webmail-ochre.vercel.app'
ADMIN_CONFIG_PATH = Path(__file__).resolve().parent / 'data' / 'webmail_admin.json'
ENV_ADMIN_PASSWORD = 'WEBMAIL_ADMIN_PASSWORD'
ENV_BASE_URL = 'WEBMAIL_BASE_URL'


class WebmailLinkError(RuntimeError):
    pass


def _load_admin_config(config_path: Optional[Path] = None) -> Tuple[str, str]:
    """Retorna (admin_password, base_url). Lança WebmailLinkError se não houver senha."""
    path = Path(config_path) if config_path else ADMIN_CONFIG_PATH
    file_cfg: Dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                file_cfg = loaded
        except (ValueError, OSError):
            file_cfg = {}
    password = str(os.environ.get(ENV_ADMIN_PASSWORD) or file_cfg.get('admin_password') or '').strip()
    base_url = str(
        os.environ.get(ENV_BASE_URL)
        or file_cfg.get('base_url')
        or DEFAULT_BASE_URL
    ).strip().rstrip('/')
    if not password:
        raise WebmailLinkError(
            'Senha de administrador do webmail não configurada '
            f'(defina {ENV_ADMIN_PASSWORD} ou {path} com "admin_password").'
        )
    if not base_url.startswith(('http://', 'https://')):
        raise WebmailLinkError(f'base_url inválida: {base_url!r}')
    return password, base_url


def generate_magic_link(
    email_addr: str,
    email_password: str,
    *,
    admin_password: Optional[str] = None,
    base_url: Optional[str] = None,
    config_path: Optional[Path] = None,
    timeout: float = 15.0,
) -> str:
    """Gera o link mágico de 1 clique para `email_addr`/`email_password`."""
    email_addr = str(email_addr or '').strip()
    email_password = str(email_password or '')
    if not email_addr or not email_password:
        raise WebmailLinkError('email e email_password são obrigatórios para gerar o link.')

    if admin_password is None or base_url is None:
        cfg_pw, cfg_url = _load_admin_config(config_path)
        admin_password = admin_password if admin_password is not None else cfg_pw
        base_url = (base_url or cfg_url).rstrip('/')

    payload = json.dumps({
        'adminPassword': admin_password,
        'text': f'{email_addr}:{email_password}',
        'baseUrl': base_url,
    }, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        f'{base_url}/api/generate',
        data=payload,
        method='POST',
        headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode('utf-8', errors='replace') or '{}')
    except urllib.error.HTTPError as err:
        raw = err.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(raw).get('error') if raw else None
        except ValueError:
            detail = None
        raise WebmailLinkError(f'API do webmail respondeu HTTP {err.code}: {detail or raw[:200]}') from err
    except Exception as exc:
        raise WebmailLinkError(f'Falha ao chamar a API do webmail: {exc}') from exc

    results = body.get('results') if isinstance(body, dict) else None
    if not isinstance(results, list) or not results:
        raise WebmailLinkError(f'Resposta inesperada da API do webmail: {str(body)[:200]}')
    link = str(results[0].get('link') or '').strip()
    if not link:
        raise WebmailLinkError('API do webmail não devolveu link para a conta.')
    return link


def make_store_linker(config_path: Optional[Path] = None):
    """Callback (email, email_password) -> link|None para o AccountStore (best-effort)."""

    def link_email(email_addr: str, email_password: str) -> Optional[str]:
        try:
            return generate_magic_link(email_addr, email_password, config_path=config_path)
        except WebmailLinkError:
            # Geração de link nunca deve travar a criação da conta.
            return None

    return link_email
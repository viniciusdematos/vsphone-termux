"""Testes do criador integrado de contas, parser XLSX stdlib, fila de e-mails, new_accounts e barra flutuante."""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile

from panel.account_creator import (
    EmbeddedCreatorManager,
    VerificationArtifact,
    discover_local_email_sources,
    extract_roblosecurity_cookie,
    extract_roblox_verification,
    format_birth_date_human,
    generate_birth_date_str,
    generate_roblox_password,
    generate_roblox_username,
    is_valid_roblox_username,
    load_entries_from_local_source,
    parse_email_queue_text,
    parse_email_queue_xlsx,
)
from panel.chrome_bridge import ChromeBridgeManager, is_allowed_roblox_url, write_extension_bridge_config
from panel.creator_hud import FloatingHudManager
from panel.server import VSPhonePanelServer
from panel.store import AccountStore


def _make_minimal_xlsx_bytes(rows: list[list[str]]) -> bytes:
    """Gera um arquivo .xlsx válido com sharedStrings.xml e sheet1.xml usando apenas stdlib."""
    shared: list[str] = []
    shared_index: dict[str, int] = {}

    def _sid(text: str) -> int:
        if text not in shared_index:
            shared_index[text] = len(shared)
            shared.append(text)
        return shared_index[text]

    def _col_name(idx: int) -> str:
        res = ''
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            res = chr(ord('A') + rem) + res
        return res

    sheet_rows_xml = []
    for r_i, row in enumerate(rows, start=1):
        cells_xml = []
        for c_i, val in enumerate(row):
            ref = f'{_col_name(c_i)}{r_i}'
            if val.isdigit():
                cells_xml.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                cells_xml.append(f'<c r="{ref}" t="s"><v>{_sid(val)}</v></c>')
        sheet_rows_xml.append(f'<row r="{r_i}">{"".join(cells_xml)}</row>')

    sst_items = ''.join(f'<si><t>{s}</t></si>' for s in shared)
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{len(shared)}" uniqueCount="{len(shared)}">'
        f'{sst_items}</sst>'
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows_xml)}</sheetData></worksheet>'
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Emails" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('xl/workbook.xml', wb_xml)
        zf.writestr('xl/_rels/workbook.xml.rels', rels_xml)
        zf.writestr('xl/sharedStrings.xml', sst_xml)
        zf.writestr('xl/worksheets/sheet1.xml', sheet_xml)
    return buf.getvalue()


class _FakeImapReader:
    def __init__(self, artifact: VerificationArtifact | None = None, error: Exception | None = None):
        self.artifact = artifact
        self.error = error
        self.calls: list[tuple[str, str, str]] = []

    def poll_for_verification(
        self,
        email_address: str,
        password: str,
        *,
        provider: str = 'smakmail',
        timeout_seconds: int = 90,
        interval_seconds: int = 4,
        ignore_uids=None,
        cancel_event=None,
    ):
        self.calls.append((email_address, password, provider))
        if self.error is not None:
            raise self.error
        return self.artifact


class _FakeProcess:
    def __init__(self, pid: int = 43210):
        self.pid = pid
        self._rc = None
        self.terminated = False

    def poll(self):
        return self._rc

    def terminate(self):
        self.terminated = True
        self._rc = 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self._rc = -9


class AccountCreatorLogicTests(unittest.TestCase):
    def test_generators_and_extractors(self):
        for _ in range(20):
            u = generate_roblox_username()
            self.assertTrue(is_valid_roblox_username(u), u)
            p = generate_roblox_password(avoid_substring=u)
            self.assertGreaterEqual(len(p), 12)
            self.assertNotIn(u.lower(), p.lower())
        b = generate_birth_date_str()
        self.assertRegex(b, r'^\d{2}/\d{2}/(1998|1999|2000|2001|2002|2003|2004)$')
        self.assertIn('Mai 14, 2001', format_birth_date_human('14/05/2001'))

        code, url = extract_roblox_verification(
            'Roblox Email Verification',
            'Your verification code is 847291. Or click https://www.roblox.com/account/settings/verify-email?ticket=abc123.',
        )
        self.assertEqual(code, '847291')
        self.assertEqual(url, 'https://www.roblox.com/account/settings/verify-email?ticket=abc123')

    def test_cookie_extraction_variants(self):
        raw = '_|WARNING:-DO-NOT-SHARE-THIS.--abcdef123456'
        self.assertEqual(extract_roblosecurity_cookie(raw), raw)
        self.assertEqual(extract_roblosecurity_cookie(f'User1:Pass1:{raw}'), raw)
        self.assertEqual(extract_roblosecurity_cookie(f'.ROBLOSECURITY={raw}; Path=/'), raw)
        self.assertEqual(extract_roblosecurity_cookie('   '), '')

    def test_parse_text_and_xlsx_stdlib(self):
        text_entries = parse_email_queue_text(
            '719|a@smakmail.com|passA|smakmail\n'
            '720|b@plovmail.com|passB|plovmail\n'
            'c@smakmail.com:passC\n',
            min_email_id=720,
        )
        self.assertEqual(len(text_entries), 1)
        self.assertEqual(text_entries[0]['email'], 'b@plovmail.com')
        self.assertEqual(text_entries[0]['provider'], 'plovmail')

        xlsx_bytes = _make_minimal_xlsx_bytes([
            ['ID', 'Email', 'Senha', 'Provedor'],
            ['718', 'old@smakmail.com', 'p718', 'smakmail'],
            ['720', 'new1@smakmail.com', 'p720', 'smakmail'],
            ['721', 'new2@plovmail.com', 'p721', 'plovmail'],
        ])
        parsed_all = parse_email_queue_xlsx(xlsx_bytes)
        self.assertEqual(len(parsed_all), 3)
        parsed_min = parse_email_queue_xlsx(xlsx_bytes, min_email_id=720)
        self.assertEqual([e['email_id'] for e in parsed_min], ['720', '721'])
        self.assertEqual(parsed_min[1]['provider'], 'plovmail')

    def test_local_source_discovery_and_readonly_load(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xlsx_path = root / 'emails.xlsx'
            xlsx_path.write_bytes(_make_minimal_xlsx_bytes([
                ['ID', 'Email', 'Senha', 'Provedor'],
                ['720', 'x@smakmail.com', 'px', 'smakmail'],
            ]))
            db_path = root / 'cloudblue.sqlite'
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                'CREATE TABLE email_queue (id INTEGER PRIMARY KEY, email_id TEXT, email TEXT, password TEXT, provider TEXT, status TEXT)'
            )
            conn.execute("INSERT INTO email_queue VALUES (1, '725', 'y@smakmail.com', 'py', 'smakmail', 'available')")
            conn.execute("INSERT INTO email_queue VALUES (2, '726', 'used@smakmail.com', 'pu', 'smakmail', 'used')")
            conn.commit()
            conn.close()

            specs = [
                ('cb', 'CloudBlue', 'sqlite', db_path),
                ('xl', 'Planilha', 'xlsx', xlsx_path),
                ('missing', 'Missing', 'xlsx', root / 'nope.xlsx'),
            ]
            sources = discover_local_email_sources(specs=specs)
            self.assertEqual(len(sources), 2)
            self.assertEqual(sources[0]['available_count'], 1)
            self.assertEqual(sources[1]['available_count'], 1)

            loaded_cb = load_entries_from_local_source('cb', specs=specs)
            self.assertEqual(len(loaded_cb), 1)
            self.assertEqual(loaded_cb[0]['email'], 'y@smakmail.com')

            loaded_xl = load_entries_from_local_source('xl', specs=specs)
            self.assertEqual(len(loaded_xl), 1)
            self.assertEqual(loaded_xl[0]['email'], 'x@smakmail.com')


class CreatorWorkflowAndRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AccountStore(Path(self.tmp.name) / 'accounts.sqlite3')
        self.copied: list[str] = []
        self.opened: list[str] = []
        self.fake_imap = _FakeImapReader(
            artifact=VerificationArtifact(
                code='654321',
                verify_url='https://www.roblox.com/account/settings/verify-email?ticket=tok99',
                raw_uid='INBOX:42',
            )
        )
        self.creator = EmbeddedCreatorManager(
            self.store,
            imap_reader=self.fake_imap,
            imap_poll_timeout=5,
            imap_poll_interval=1,
            clipboard_fn=lambda s: (self.copied.append(s) or True),
            open_url_fn=lambda u: (self.opened.append(u) or True),
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_finalize_routes_with_cookie_to_estoque_and_without_cookie_to_new_accounts(self):
        imp = self.creator.import_emails([
            {'email_id': '720', 'email': 'one@smakmail.com', 'password': 'p1', 'provider': 'smakmail'},
            {'email_id': '721', 'email': 'two@smakmail.com', 'password': 'p2', 'provider': 'smakmail'},
        ])
        self.assertEqual(imp['imported'], 2)
        self.assertEqual(imp['creator']['email_id'], '720')

        # 1) Finalizar COM cookie -> vai direto para `accounts` em `estoque`, pronto p/ VM puxar!
        cookie_val = '_|WARNING:-DO-NOT-SHARE-THIS.--cookie720valid'
        st1 = self.creator.handle_action({
            'action': 'finalize',
            'username': 'ContaEstoque720',
            'password': 'StrongPass!720',
            'cookie': cookie_val,
        })
        self.assertEqual(st1['last_saved']['destination'], 'estoque')
        self.assertEqual(st1['saved_stock_count'], 1)
        self.assertEqual(st1['email_id'], '721')
        self.assertEqual(self.store.count_new_accounts(), 0)

        pulled = self.store.pull_account_for_vm(vm_label='VSPHONE_01')
        self.assertIsNotNone(pulled)
        self.assertEqual(pulled['username'], 'ContaEstoque720')
        self.assertEqual(pulled['cookies'], cookie_val)
        self.assertEqual(pulled['status'], 'upando')

        # 2) Testar polling IMAP assíncrono no e-mail #721
        self.creator.handle_action({'action': 'poll_imap'})
        for _ in range(30):
            cur = self.creator.get_state()
            if not cur['imap_busy'] and cur.get('code'):
                break
            time.sleep(0.05)
        cur = self.creator.get_state()
        self.assertEqual(cur['code'], '654321')
        self.assertIn('ticket=tok99', cur['verify_url'])

        # 3) Finalizar SEM cookie -> salva em `new_accounts`
        st2 = self.creator.handle_action({
            'action': 'finalize',
            'username': 'ContaNova721',
            'password': 'StrongPass!721',
            'cookie': '',
        })
        self.assertEqual(st2['last_saved']['destination'], 'new_accounts')
        self.assertEqual(st2['saved_new_count'], 1)
        self.assertFalse(st2['has_draft'])
        self.assertEqual(self.store.count_new_accounts(), 1)
        self.assertEqual(self.store.count_queue_emails()['used'], 2)

        # 4) Adicionar cookie e promover para `estoque`
        na = self.store.list_new_accounts()[0]
        self.store.update_new_account(na['id'], {'cookie': '_|WARNING:-DO-NOT-SHARE-THIS.--cookie721'})
        promoted = self.store.promote_new_account_to_stock(na['id'])
        self.assertEqual(promoted['status'], 'estoque')
        self.assertEqual(self.store.count_new_accounts(), 0)

        pulled2 = self.store.pull_account_for_vm(vm_label='VSPHONE_02')
        self.assertIsNotNone(pulled2)
        self.assertEqual(pulled2['username'], 'ContaNova721')

    def test_floating_hud_manager_single_instance(self):
        spawned: list[tuple[Path, str]] = []
        fake_procs: list[_FakeProcess] = []

        def _spawn(binary: Path, url: str):
            p = _FakeProcess(pid=999999)
            spawned.append((binary, url))
            fake_procs.append(p)
            return p

        mgr = FloatingHudManager(build_fn=lambda _r: Path('/tmp/fake-hud'), spawn_fn=_spawn)
        r1 = mgr.open_or_focus('http://127.0.0.1:8788/creator-hud')
        self.assertTrue(r1['ok'])
        self.assertFalse(r1['focused'])
        self.assertEqual(len(spawned), 1)

        # Segunda chamada com mesma URL foca em vez de duplicar processo
        r2 = mgr.open_or_focus('http://127.0.0.1:8788/creator-hud')
        self.assertTrue(r2['focused'])
        self.assertEqual(len(spawned), 1)

        r3 = mgr.close()
        self.assertTrue(r3['was_running'])
        self.assertFalse(r3['running'])
        self.assertTrue(fake_procs[0].terminated)


class CreatorHttpEndpointsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AccountStore(Path(self.tmp.name) / 'accounts.sqlite3')
        self.hud_calls: list[str] = []
        self.hud = FloatingHudManager(
            build_fn=lambda _r: Path('/tmp/fake-hud'),
            spawn_fn=lambda _b, u: (self.hud_calls.append(u) or _FakeProcess(pid=888888)),
        )
        self.server = VSPhonePanelServer(
            ('127.0.0.1', 0),
            store=self.store,
            sync_token='test-sync-token-1234567890',
            static_dir=Path(__file__).resolve().parents[1] / 'panel' / 'static',
            floating_hud=self.hud,
            quiet=True,
        )
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.hud.close()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, payload=None, headers=None):
        data = json.dumps(payload).encode('utf-8') if payload is not None else None
        hdrs = {'Content-Type': 'application/json'} if data is not None else {}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode('utf-8')
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode('utf-8')

    def test_creator_hud_html_and_security_block_via_tunnel(self):
        code, body = self._req('GET', '/creator-hud')
        self.assertEqual(code, 200)
        self.assertIn('Barra Flutuante VSPhone', body)

        # Requisição com cabeçalho de proxy/túnel deve ser bloqueada (403)
        code_ext, _ = self._req('GET', '/creator-hud', headers={'CF-Connecting-IP': '203.0.113.10'})
        self.assertEqual(code_ext, 403)
        code_api, _ = self._req('GET', '/api/creator/state', headers={'X-Forwarded-For': '203.0.113.10'})
        self.assertEqual(code_api, 403)

    def test_http_import_xlsx_finalize_promote_and_hud_open(self):
        xlsx_b64 = base64.b64encode(_make_minimal_xlsx_bytes([
            ['ID', 'Email', 'Senha', 'Provedor'],
            ['730', 'http1@smakmail.com', 'p730', 'smakmail'],
            ['731', 'http2@smakmail.com', 'p731', 'smakmail'],
        ])).decode('ascii')
        code, raw = self._req('POST', '/api/creator/import_emails', {'xlsx_base64': xlsx_b64})
        self.assertEqual(code, 200, raw)
        res = json.loads(raw)
        self.assertEqual(res['imported'], 2)
        self.assertEqual(res['creator']['email_id'], '730')

        # Abrir barra flutuante via API
        code, raw = self._req('POST', '/api/creator/hud/open', {})
        self.assertEqual(code, 200, raw)
        self.assertEqual(self.hud_calls, [f'http://127.0.0.1:{self.port}/creator-hud'])

        # Concluir conta #730 sem cookie -> vai para new_accounts
        code, raw = self._req('POST', '/api/creator/action', {
            'action': 'finalize',
            'username': 'HttpNova730',
            'password': 'Pass730!@',
            'cookie': '',
        })
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)['creator']['last_saved']['destination'], 'new_accounts')

        # Listar new_accounts e atualizar com cookie + promote_if_cookie
        code, raw = self._req('GET', '/api/new_accounts')
        self.assertEqual(code, 200)
        na_id = json.loads(raw)['new_accounts'][0]['id']

        code, raw = self._req('PUT', f'/api/new_accounts/{na_id}', {
            'cookie': '_|WARNING:-DO-NOT-SHARE-THIS.--http730cookie',
            'promote_if_cookie': True,
        })
        self.assertEqual(code, 200, raw)
        upd = json.loads(raw)
        self.assertTrue(upd['promoted'])
        self.assertEqual(upd['account']['status'], 'estoque')

        # Fechar HUD via API
        code, raw = self._req('POST', '/api/creator/hud/close', {})
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(raw)['running'])

    def test_chrome_bridge_auth_cors_auto_cookie_and_clear_without_logout(self):
        ext_origin = 'chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        bridge_tok = self.server.bridge_token

        # 1) Bloqueios de segurança na ponte: sem token -> 401, origem web -> 403, túnel -> 403
        c_no_tok, _ = self._req('POST', '/api/creator/bridge/cookie', {'cookie': 'abc'}, headers={'Origin': ext_origin})
        self.assertEqual(c_no_tok, 401)
        c_evil, _ = self._req(
            'POST',
            '/api/creator/bridge/cookie',
            {'cookie': 'abc'},
            headers={'Origin': 'https://evil.example', 'X-Bridge-Token': bridge_tok},
        )
        self.assertEqual(c_evil, 403)
        c_tunnel, _ = self._req(
            'POST',
            '/api/creator/bridge/cookie',
            {'cookie': 'abc'},
            headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok, 'CF-Connecting-IP': '203.0.113.5'},
        )
        self.assertEqual(c_tunnel, 403)

        # 2) Importa 2 e-mails na fila
        code, raw = self._req('POST', '/api/creator/import_emails', {
            'text': '740|bridge1@smakmail.com|p740|smakmail\n741|bridge2@smakmail.com|p741|smakmail\n',
        })
        self.assertEqual(code, 200, raw)

        # 3) Sobe worker simulando a extensão Chrome fazendo long-poll
        executed_cmds: list[dict] = []
        stop_ext = threading.Event()
        auto_cookie = '_|WARNING:-DO-NOT-SHARE-THIS.--autoChromeCookie740'

        def _fake_chrome_ext():
            while not stop_ext.is_set():
                st_code, st_body = self._req(
                    'GET',
                    '/api/creator/bridge/poll?timeout=1&v=1.0.0',
                    headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
                )
                if st_code != 200:
                    continue
                for cmd in json.loads(st_body).get('commands', []):
                    executed_cmds.append(cmd)
                    if cmd['type'] == 'pull_cookie':
                        res_obj = {'ok': True, 'type': 'pull_cookie', 'cookie': auto_cookie}
                    else:
                        res_obj = {
                            'ok': True,
                            'type': 'clear_roblox_cookies',
                            'removed_cookies': 11,
                            'storage_cleared': True,
                            'navigated_to_signup': True,
                        }
                    self._req(
                        'POST',
                        '/api/creator/bridge/result',
                        {'id': cmd['id'], 'result': res_obj},
                        headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
                    )

        t = threading.Thread(target=_fake_chrome_ext, daemon=True)
        t.start()
        try:
            # Aguarda heartbeat da extensão aparecer conectado
            for _ in range(40):
                if self.server.bridge.is_connected():
                    break
                time.sleep(0.05)
            self.assertTrue(self.server.bridge.is_connected())

            # 4) Finaliza SEM colar cookie no payload + clear_cookies_after=True
            # Deve puxar cookie automaticamente da extensão, salvar direto no ESTOQUE e apagar cookies sem logout!
            code, raw = self._req('POST', '/api/creator/action', {
                'action': 'finalize',
                'username': 'AutoBridge740',
                'password': 'Strong!Pass740',
                'cookie': '',
                'clear_cookies_after': True,
            })
            self.assertEqual(code, 200, raw)
            cr = json.loads(raw)['creator']
            self.assertEqual(cr['last_saved']['destination'], 'estoque')
            self.assertEqual(cr['email_id'], '741')
            self.assertIn('11 cookie(s) limpo(s)', cr['status'])

            cmd_types = [c['type'] for c in executed_cmds]
            self.assertIn('pull_cookie', cmd_types)
            self.assertIn('clear_roblox_cookies', cmd_types)

            # Conta já deve estar puxável por uma VM VSPhone com o cookie exato
            pulled = self.store.pull_account_for_vm(vm_label='VSPHONE_09')
            self.assertIsNotNone(pulled)
            self.assertEqual(pulled['username'], 'AutoBridge740')
            self.assertEqual(pulled['cookies'], auto_cookie)

            # Reenviar o mesmo cookie consumido deve ser marcado como stale e não vazar para a conta #741
            c_dup, raw_dup = self._req(
                'POST',
                '/api/creator/bridge/cookie',
                {'cookie': auto_cookie, 'source': 'auto'},
                headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
            )
            self.assertEqual(c_dup, 200)
            self.assertTrue(json.loads(raw_dup)['stale'])
            self.assertEqual(self.server.bridge.get_fresh_cookie(), '')

            # Botão manual "Apagar Cookies" também funciona isoladamente
            code, raw = self._req('POST', '/api/creator/action', {'action': 'clear_cookies', 'open_signup': True})
            self.assertEqual(code, 200, raw)
            self.assertIn('11 cookie(s) do Roblox apagado(s)', json.loads(raw)['creator']['status'])
        finally:
            stop_ext.set()
            self.server.bridge.shutdown()
            t.join(timeout=3.0)

    def test_write_extension_bridge_config(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = write_extension_bridge_config(Path(td), port=8788, bridge_token='tok_test_1234567890')
            data = json.loads(cfg.read_text(encoding='utf-8'))
            self.assertEqual(data['panel_url'], 'http://127.0.0.1:8788')
            self.assertEqual(data['bridge_token'], 'tok_test_1234567890')

    def test_is_allowed_roblox_url_validation(self):
        self.assertTrue(is_allowed_roblox_url('https://www.roblox.com/CreateAccount'))
        self.assertTrue(is_allowed_roblox_url('https://roblox.com/my/account#!/info'))
        self.assertTrue(is_allowed_roblox_url('https://www.roblox.com/account/settings/verify-email?ticket=abc'))
        self.assertFalse(is_allowed_roblox_url('http://www.roblox.com/CreateAccount'))
        self.assertFalse(is_allowed_roblox_url('https://evilroblox.com/CreateAccount'))
        self.assertFalse(is_allowed_roblox_url('https://roblox.com.evil.test/CreateAccount'))
        self.assertFalse(is_allowed_roblox_url('javascript:alert(1)'))

    def test_autopilot_full_cycle_with_email_verification_and_skip_email(self):
        ext_origin = 'chrome-extension://bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
        bridge_tok = self.server.bridge_token
        verify_link = 'https://www.roblox.com/account/settings/verify-email?ticket=auto750ok'
        fake_imap = _FakeImapReader(
            artifact=VerificationArtifact(code='991122', verify_url=verify_link, raw_uid='INBOX:750')
        )
        self.server.creator._imap = fake_imap
        self.server.creator._imap_timeout = 5
        self.server.creator._imap_interval = 1

        # Segurança: /api/creator/bridge/state e /event exigem X-Bridge-Token e origem chrome-extension://
        c_no_tok, _ = self._req('GET', '/api/creator/bridge/state', headers={'Origin': ext_origin})
        self.assertEqual(c_no_tok, 401)
        c_bad_orig, _ = self._req(
            'POST',
            '/api/creator/bridge/event',
            {'event': 'autopilot_stop'},
            headers={'Origin': 'https://evil.example', 'X-Bridge-Token': bridge_tok},
        )
        self.assertEqual(c_bad_orig, 403)

        # Importa 2 e-mails na fila
        code, raw = self._req('POST', '/api/creator/import_emails', {
            'text': '750|ap1@smakmail.com|secret750|smakmail\n751|ap2@plovmail.com|secret751|plovmail\n',
        })
        self.assertEqual(code, 200, raw)

        # Bridge state nunca pode expor senha do e-mail
        c_st, raw_st = self._req(
            'GET',
            '/api/creator/bridge/state?v=2.0.0',
            headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
        )
        self.assertEqual(c_st, 200, raw_st)
        st_payload = json.loads(raw_st)['state']
        self.assertEqual(st_payload['email'], 'ap1@smakmail.com')
        self.assertNotIn('email_password', st_payload)
        self.assertNotIn('secret750', raw_st)

        executed_cmds: list[dict] = []
        stop_ext = threading.Event()

        def _fake_ext():
            while not stop_ext.is_set():
                st_code, st_body = self._req(
                    'GET',
                    '/api/creator/bridge/poll?timeout=1&v=2.0.0',
                    headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
                )
                if st_code != 200:
                    continue
                for cmd in json.loads(st_body).get('commands', []):
                    executed_cmds.append(cmd)
                    ctype = cmd['type']
                    if ctype == 'clear_roblox_cookies':
                        res_obj = {
                            'ok': True,
                            'type': 'clear_roblox_cookies',
                            'removed_cookies': 7,
                            'storage_cleared': True,
                            'navigated_to_signup': True,
                        }
                    elif ctype == 'navigate_roblox':
                        res_obj = {'ok': True, 'type': 'navigate_roblox', 'url': cmd['params']['url']}
                    else:
                        res_obj = {'ok': True, 'type': 'pull_cookie', 'cookie': ''}
                    self._req(
                        'POST',
                        '/api/creator/bridge/result',
                        {'id': cmd['id'], 'result': res_obj},
                        headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
                    )

        def _wait_phase(target_phase: str, timeout: float = 4.0) -> dict:
            deadline = time.monotonic() + timeout
            last = {}
            while time.monotonic() < deadline:
                _, body = self._req(
                    'GET',
                    '/api/creator/bridge/state?v=2.0.0',
                    headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
                )
                last = json.loads(body)['state']
                if last['autopilot']['phase'] == target_phase:
                    return last
                time.sleep(0.04)
            self.fail(f'Timeout esperando fase {target_phase!r}; fase atual={last.get("autopilot", {}).get("phase")!r}')

        t = threading.Thread(target=_fake_ext, daemon=True)
        t.start()
        try:
            for _ in range(40):
                if self.server.bridge.is_connected():
                    break
                time.sleep(0.05)
            self.assertTrue(self.server.bridge.is_connected())

            # 1) Inicia Piloto Auto
            code, raw = self._req('POST', '/api/creator/action', {
                'action': 'autopilot_start',
                'verify_email': True,
                'auto_continue': True,
                'clear_first': True,
            })
            self.assertEqual(code, 200, raw)
            st_fill = _wait_phase('filling_signup')
            draft1_id = st_fill['draft_id']
            user1_initial = st_fill['username']
            self.assertEqual(st_fill['email_id'], '750')

            # 2) Simula username ocupado -> regenera automaticamente
            code, raw = self._req(
                'POST',
                '/api/creator/bridge/event',
                {'event': 'username_taken', 'draft_id': draft1_id},
                headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
            )
            self.assertEqual(code, 200, raw)
            st_retry = json.loads(raw)['state']
            self.assertNotEqual(st_retry['username'], user1_initial)
            self.assertEqual(st_retry['revision'], 2)
            self.assertEqual(st_retry['autopilot']['username_retries'], 1)
            user1_final = st_retry['username']

            # 3) Cadastro submetido -> pausa aguardando usuário resolver desafio
            code, raw = self._req(
                'POST',
                '/api/creator/bridge/event',
                {'event': 'signup_submitted', 'draft_id': draft1_id},
                headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
            )
            self.assertEqual(code, 200, raw)
            self.assertEqual(json.loads(raw)['state']['autopilot']['phase'], 'waiting_challenge')

            # 4) Usuário resolve desafio -> Chrome captura novo .ROBLOSECURITY -> pilota navega p/ /my/account
            ck750 = '_|WARNING:-DO-NOT-SHARE-THIS.--autopilot750cookie'
            code, raw = self._req(
                'POST',
                '/api/creator/bridge/cookie',
                {'cookie': ck750, 'source': 'auto_cookie_event'},
                headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
            )
            self.assertEqual(code, 200, raw)
            _wait_phase('adding_email')
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if any(c['type'] == 'navigate_roblox' and '/my/account' in c['params'].get('url', '') for c in executed_cmds):
                    break
                time.sleep(0.03)
            self.assertTrue(any(c['type'] == 'navigate_roblox' and '/my/account' in c['params'].get('url', '') for c in executed_cmds))

            # 5) Content script submete e-mail -> backend dispara IMAP -> abre link de verificação no Chrome
            code, raw = self._req(
                'POST',
                '/api/creator/bridge/event',
                {'event': 'email_submitted', 'draft_id': draft1_id},
                headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
            )
            self.assertEqual(code, 200, raw)
            _wait_phase('verifying_email')
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if any(c['type'] == 'navigate_roblox' and c['params'].get('url') == verify_link for c in executed_cmds):
                    break
                time.sleep(0.03)
            self.assertTrue(any(c['type'] == 'navigate_roblox' and c['params'].get('url') == verify_link for c in executed_cmds))

            # 6) Verificação confirmada -> salva #750 no ESTOQUE, limpa cookies sem logout e já prepara #751
            code, raw = self._req(
                'POST',
                '/api/creator/bridge/event',
                {'event': 'email_verified', 'draft_id': draft1_id},
                headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
            )
            self.assertEqual(code, 200, raw)
            st_next = _wait_phase('filling_signup')
            self.assertEqual(st_next['email_id'], '751')
            self.assertEqual(st_next['autopilot']['completed_in_run'], 1)

            pulled1 = self.store.pull_account_for_vm(vm_label='VSPHONE_11')
            self.assertIsNotNone(pulled1)
            self.assertEqual(pulled1['username'], user1_final)
            self.assertEqual(pulled1['cookies'], ck750)
            self.assertEqual(pulled1['email'], 'ap1@smakmail.com')

            # 7) Na conta #751: recebe cookie e usuário clica em "Salvar sem E-mail" -> salva no ESTOQUE e encerra (fila vazia)
            draft2_id = st_next['draft_id']
            user2_final = st_next['username']
            ck751 = '_|WARNING:-DO-NOT-SHARE-THIS.--autopilot751cookie'
            self._req(
                'POST',
                '/api/creator/bridge/event',
                {'event': 'signup_submitted', 'draft_id': draft2_id},
                headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
            )
            self._req(
                'POST',
                '/api/creator/bridge/cookie',
                {'cookie': ck751, 'source': 'auto_cookie_event'},
                headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
            )
            _wait_phase('adding_email')

            code, raw = self._req(
                'POST',
                '/api/creator/bridge/event',
                {'event': 'autopilot_skip_email'},
                headers={'Origin': ext_origin, 'X-Bridge-Token': bridge_tok},
            )
            self.assertEqual(code, 200, raw)
            st_done = _wait_phase('idle')
            self.assertFalse(st_done['autopilot']['enabled'])
            self.assertEqual(st_done['autopilot']['completed_in_run'], 2)

            pulled2 = self.store.pull_account_for_vm(vm_label='VSPHONE_12')
            self.assertIsNotNone(pulled2)
            self.assertEqual(pulled2['username'], user2_final)
            self.assertEqual(pulled2['cookies'], ck751)
        finally:
            stop_ext.set()
            self.server.bridge.shutdown()
            t.join(timeout=3.0)


if __name__ == '__main__':
    unittest.main()

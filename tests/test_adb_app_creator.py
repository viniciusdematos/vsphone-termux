"""Testes do criador automático de contas Roblox via app Android (ADB)."""
from __future__ import annotations

import datetime as dt
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
import zipfile

from PIL import Image

from panel import adb_app_creator as creator


def _build_xlsx(sheets):
    """Cria um .xlsx mínimo em memória: {nome_aba: [[valores...], ...]}."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            '[Content_Types].xml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '</Types>',
        )
        zf.writestr(
            '_rels/.rels',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>',
        )
        sheet_tags = []
        wb_rels = []
        for idx, (_name, rows) in enumerate(sheets.items(), start=1):
            xml_rows = []
            for r_idx, row in enumerate(rows, start=1):
                cells = []
                for c_idx, value in enumerate(row):
                    col = chr(ord('A') + c_idx)
                    text = str(value).replace('&', '&amp;').replace('<', '&lt;')
                    cells.append(f'<c r="{col}{r_idx}" t="inlineStr"><is><t>{text}</t></is></c>')
                xml_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
            sheet_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(xml_rows)}</sheetData></worksheet>'
            )
            zf.writestr(f'xl/worksheets/sheet{idx}.xml', sheet_xml)
            sheet_tags.append(f'<sheet name="{_name}" sheetId="{idx}" r:id="rId{idx}"/>')
            wb_rels.append(
                f'<Relationship Id="rId{idx}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="/xl/worksheets/sheet{idx}.xml"/>'
            )
        zf.writestr(
            'xl/workbook.xml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(sheet_tags)}</sheets></workbook>',
        )
        zf.writestr(
            'xl/_rels/workbook.xml.rels',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(wb_rels)}</Relationships>',
        )
    return buf.getvalue()


class HelperTests(unittest.TestCase):
    def test_username_and_password_generation(self):
        for _ in range(40):
            username = creator.generate_roblox_username()
            self.assertTrue(creator.is_valid_roblox_username(username), username)
            pwd = creator.generate_roblox_password(14, avoid_substring=username)
            self.assertEqual(len(pwd), 14)
            self.assertTrue(any(ch.isupper() for ch in pwd))
            self.assertTrue(any(ch.islower() for ch in pwd))
            self.assertTrue(any(ch.isdigit() for ch in pwd))
            self.assertTrue(all(ch.isalnum() for ch in pwd))
            self.assertNotIn(username.lower(), pwd.lower())

    def test_birth_year_is_always_adult(self):
        today = dt.date(2026, 12, 18)
        for _ in range(200):
            year = creator.random_adult_birth_year(today=today)
            self.assertGreaterEqual(year, 1995)
            self.assertLessEqual(year, 2006)
            age = creator.age_years_for_jan1(year, today=today)
            self.assertGreaterEqual(age, 18)

    def test_birth_year_never_under_18_in_future_years(self):
        year = creator.random_adult_birth_year(min_year=1995, max_year=2015, today=dt.date(2026, 12, 18))
        self.assertLessEqual(year, 2008)

    def test_extract_cookie(self):
        raw = '_|WARNING:-DO-NOT-SHARE-THIS.--abc123; Path=/; HttpOnly'
        self.assertEqual(creator.extract_roblosecurity_cookie(raw), '_|WARNING:-DO-NOT-SHARE-THIS.--abc123')
        self.assertEqual(creator.extract_roblosecurity_cookie(''), '')
        self.assertEqual(creator.extract_roblosecurity_cookie('qualquer coisa'), '')

    def test_extract_verification_ticket(self):
        body = 'Confirme: https://www.roblox.com/account/settings/verify-email?ticket=ABC-123_xyz .'
        code, url = creator.extract_roblox_verification('Verificação de e-mail Roblox', body)
        self.assertEqual(url, 'https://www.roblox.com/account/settings/verify-email?ticket=ABC-123_xyz')
        self.assertIsNone(code)

    def test_extract_verification_code(self):
        code, url = creator.extract_roblox_verification('Roblox', 'Seu código de verificação é 482913')
        self.assertEqual(code, '482913')
        self.assertIsNone(url)

    def test_parse_picker_year(self):
        txt = '2005\n1 Janeiro 2006\n2 Fevereiro 2007'
        self.assertEqual(creator.extract_picker_year(txt), 2006)
        self.assertEqual(creator.extract_picker_year('2020\n1 Janeiro 2020\n2 Fevereiro 2020'), 2020)

    def test_parse_xlsx_range(self):
        xlsx = _build_xlsx({
            'Emails 500 a 1000': [
                ['ID', 'Email', 'Senha', 'Provedor', 'Saúde IMAP', 'Último Check IMAP'],
                ['799', 'fora@vkusmail.com', 'pw799', 'smakmail', '', ''],
                ['800', 'leraonalvarezwin91@vkusmail.com', 'EeMmpGQ%H&&9', 'smakmail', '', ''],
                ['801', 'walynabryway@vkusmail.com', 'bl%7am8%aCB3', 'smakmail', '', ''],
                ['900', 'ultimo@vkusmail.com', 'pw900', 'smakmail', '', ''],
                ['901', 'depois@vkusmail.com', 'pw901', 'smakmail', '', ''],
            ],
            'Planilha1': [
                ['ID', 'Email', 'Senha', 'Provedor'],
                ['750', 'outra@vkusmail.com', 'pw750', 'smakmail'],
            ],
        })
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'emails.xlsx'
            path.write_bytes(xlsx)
            entries = creator.parse_email_queue_xlsx_excel_ids(path, start_id=800, end_id=900)
            self.assertEqual([e['email_id'] for e in entries], ['800', '801', '900'])
            self.assertEqual(entries[0]['email'], 'leraonalvarezwin91@vkusmail.com')
            self.assertEqual(entries[0]['password'], 'EeMmpGQ%H&&9')
            self.assertEqual(entries[0]['provider'], 'smakmail')
            only_801 = creator.parse_email_queue_xlsx_excel_ids(path, start_id=801, end_id=801)
            self.assertEqual([e['email_id'] for e in only_801], ['801'])

    def test_parse_real_xlsx_800_900_if_present(self):
        path = creator.DEFAULT_XLSX_PATH
        if not Path(path).is_file():
            self.skipTest('planilha real não está presente neste ambiente')
        entries = creator.parse_email_queue_xlsx_excel_ids(path, start_id=800, end_id=900)
        self.assertEqual(len(entries), 101)
        self.assertEqual(entries[0]['email_id'], '800')
        self.assertEqual(entries[-1]['email_id'], '900')
        self.assertEqual(entries[0]['email'], 'leraonalvarezwin91@vkusmail.com')


class _DummyPhone:
    def __init__(self, tmp_dir: Path):
        self.tmp_dir = tmp_dir
        self.screen_w = 1080
        self.screen_h = 2300


class CookieExtractorTests(unittest.TestCase):
    def test_cookie_from_sqlite_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / 'src.db'
            conn = sqlite3.connect(str(db_path))
            conn.execute('CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, last_access_utc INTEGER)')
            conn.execute(
                'INSERT INTO cookies VALUES (?, ?, ?, ?)',
                ('.roblox.com', '.ROBLOSECURITY', '_|WARNING:-DO-NOT-SHARE-THIS.--COOKIEVALUE123', 10),
            )
            conn.commit()
            conn.close()
            extractor = creator.AdbBackupCookieExtractor(_DummyPhone(tmp_path))
            cookie = extractor._cookie_from_sqlite_bytes(db_path.read_bytes())
            self.assertEqual(cookie, '_|WARNING:-DO-NOT-SHARE-THIS.--COOKIEVALUE123')
            self.assertFalse((tmp_path / f'cookies_{creator.os.getpid()}.db').exists())

    def test_cookie_missing_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / 'src.db'
            conn = sqlite3.connect(str(db_path))
            conn.execute('CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, last_access_utc INTEGER)')
            conn.execute('INSERT INTO cookies VALUES (?, ?, ?, ?)', ('.other.com', '.ROBLOSECURITY', 'x', 1))
            conn.commit()
            conn.close()
            extractor = creator.AdbBackupCookieExtractor(_DummyPhone(tmp_path))
            self.assertEqual(extractor._cookie_from_sqlite_bytes(db_path.read_bytes()), '')


class ScreenDetectorTests(unittest.TestCase):
    def test_find_blue_button(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shot.png'
            im = Image.new('RGB', (1080, 2300), (15, 15, 15))
            for y in range(1000, 1100):
                for x in range(200, 880):
                    im.putpixel((x, y), (0, 120, 220))
            im.save(path)
            btn = creator.find_blue_button(path)
            self.assertIsNotNone(btn)
            self.assertAlmostEqual(btn['y'], 1050, delta=5)
            self.assertAlmostEqual(btn['x'], 540, delta=5)

    def test_find_blue_button_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shot.png'
            Image.new('RGB', (1080, 2300), (250, 250, 250)).save(path)
            self.assertIsNone(creator.find_blue_button(path))

    def test_find_white_button(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shot.png'
            im = Image.new('RGB', (1080, 2300), (25, 25, 30))
            for y in range(1900, 2020):
                for x in range(55, 1025):
                    im.putpixel((x, y), (245, 245, 245))
            im.save(path)
            btn = creator.find_white_button(path, y_min_ratio=0.45)
            self.assertIsNotNone(btn)
            self.assertAlmostEqual(btn['y'], 1960, delta=45)
            self.assertAlmostEqual(btn['x'], 540, delta=5)

    def test_username_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shot.png'
            im = Image.new('RGB', (1080, 2300), (15, 15, 15))
            for y in range(700, 730):
                for x in range(40, 100):
                    im.putpixel((x, y), (220, 40, 40))
            im.save(path)
            self.assertEqual(
                creator.username_status_from_screen(path, 'Testar: outro\nNome de usuário'),
                'taken',
            )
            im2 = Image.new('RGB', (1080, 2300), (15, 15, 15))
            for y in range(700, 730):
                for x in range(40, 100):
                    im2.putpixel((x, y), (20, 200, 80))
            im2.save(path)
            self.assertEqual(
                creator.username_status_from_screen(path, 'Não está sendo usado'),
                'available',
            )
            self.assertEqual(creator.username_status_from_screen(path, 'qualquer'), 'unknown')


class _PanelHandler(BaseHTTPRequestHandler):
    accounts: list = []
    next_id = 1

    def log_message(self, *_args):
        return

    def _json(self, code, body):
        raw = json.dumps(body).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == '/api/health':
            self._json(200, {'ok': True})
        elif self.path == '/api/accounts':
            self._json(200, {'ok': True, 'accounts': self.accounts})
        else:
            self._json(404, {'ok': False})

    def do_POST(self):
        if self.path.startswith('/api/accounts/') and self.path.endswith('/webmail-link'):
            acc_id = int(self.path.split('/')[-2])
            acc = next((a for a in self.accounts if a.get('id') == acc_id), None)
            if acc is None:
                self._json(404, {'ok': False})
                return
            acc['webmail_link'] = f'https://webmail-ochre.vercel.app/#k={acc.get("email", "")}'
            self._json(200, {'ok': True, 'account': acc})
            return
        if self.path != '/api/accounts':
            self._json(404, {'ok': False})
            return
        length = int(self.headers.get('Content-Length') or 0)
        data = json.loads(self.rfile.read(length).decode('utf-8'))
        if any(a.get('username') == data.get('username') for a in self.accounts):
            self._json(400, {'ok': False, 'error': 'Conta já existe'})
            return
        acc = dict(data)
        acc['id'] = _PanelHandler.next_id
        _PanelHandler.next_id += 1
        self.accounts.append(acc)
        self._json(201, {'ok': True, 'account': acc})

    def do_PUT(self):
        if self.path.startswith('/api/accounts/'):
            acc_id = int(self.path.rsplit('/', 1)[1])
            length = int(self.headers.get('Content-Length') or 0)
            data = json.loads(self.rfile.read(length).decode('utf-8'))
            acc = next((a for a in self.accounts if a.get('id') == acc_id), None)
            if acc is None:
                self._json(404, {'ok': False})
                return
            acc.update(data)
            self._json(200, {'ok': True, 'account': acc})
            return
        self._json(404, {'ok': False})


class PanelClientTests(unittest.TestCase):
    def setUp(self):
        _PanelHandler.accounts = []
        _PanelHandler.next_id = 1
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), _PanelHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.client = creator.PanelClient(self.url)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_health_save_and_find(self):
        self.assertTrue(self.client.health()['ok'])
        acc = self.client.save_stock_account({
            'username': 'Teste1234',
            'password': 'Abcdef12345678',
            'email': 'a@vkusmail.com',
            'email_password': 'pw',
            'cookies': '_|WARNING:-DO-NOT-SHARE-THIS.--x',
            'status': 'estoque',
            'notes': 'teste',
        })
        self.assertEqual(acc['id'], 1)
        found = self.client.find_stock_by_email('A@vkusmail.com')
        self.assertIsNotNone(found)
        self.assertEqual(found['username'], 'Teste1234')
        self.assertIsNone(self.client.find_stock_by_email('outro@vkusmail.com'))

    def test_duplicate_username_updates_existing(self):
        self.client.save_stock_account({
            'username': 'Dup1234', 'password': 'p', 'email': 'a@vkusmail.com',
            'email_password': 'pw', 'cookies': 'c1', 'status': 'estoque', 'notes': 'n1',
        })
        acc = self.client.save_stock_account({
            'username': 'Dup1234', 'password': 'p2', 'email': 'b@vkusmail.com',
            'email_password': 'pw2', 'cookies': 'c2', 'status': 'estoque', 'notes': 'n2',
        })
        self.assertEqual(acc['id'], 1)
        self.assertEqual(acc['email'], 'b@vkusmail.com')
        self.assertEqual(acc['cookies'], 'c2')

    def test_save_stock_account_with_webmail_fallback_generates_link(self):
        acc = self.client.save_stock_account_with_webmail({
            'username': 'MotoG8User1',
            'password': 'p',
            'email': 'moto@vkusmail.com',
            'email_password': 'pw',
            'cookies': 'c1',
            'status': 'estoque',
            'notes': 'n1',
        })
        self.assertEqual(acc['webmail_link'], 'https://webmail-ochre.vercel.app/#k=moto@vkusmail.com')

    def test_is_fatal_block_error_ignores_desbloquear(self):
        self.assertFalse(
            creator.is_fatal_block_error(
                'Timeout aguardando home logada | OCR: x continue jogando faca uma verificacao de idade. desbloquear'
            )
        )
        self.assertTrue(creator.is_fatal_block_error('Bloqueio: CAPTCHA detectado'))
        self.assertTrue(creator.is_fatal_block_error('HTTP 429 rate limit exceeded'))


class CreatorStateTests(unittest.TestCase):
    def test_state_persist_and_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            st = creator.CreatorState(path)
            st.data['done']['801'] = {'email': 'a@vkusmail.com', 'status': 'saved'}
            st.save()
            st2 = creator.CreatorState(path)
            self.assertIn('801', st2.data['done'])
            self.assertEqual(st2.data['done']['801']['status'], 'saved')


if __name__ == '__main__':
    unittest.main()

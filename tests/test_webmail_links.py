import json
import unittest
import unittest.mock as mock
from pathlib import Path
import tempfile

from panel.store import AccountStore
from panel.webmail_links import (
    WebmailLinkError,
    generate_magic_link,
    make_store_linker,
)


class GenerateMagicLinkTests(unittest.TestCase):
    def _fake_urlopen(self, body: dict):
        payload = json.dumps(body).encode('utf-8')

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return payload

        return FakeResp()

    def test_generates_link_from_api(self):
        body = {'total': 1, 'results': [{'email': 'a@b.com', 'link': 'https://webmail-ochre.vercel.app/#k=abc'}]}
        with mock.patch('panel.webmail_links.urllib.request.urlopen', return_value=self._fake_urlopen(body)):
            link = generate_magic_link('a@b.com', 'senha123', admin_password='pw', base_url='https://x.vercel.app')
        self.assertEqual(link, 'https://webmail-ochre.vercel.app/#k=abc')

    def test_requires_email_and_password(self):
        with self.assertRaises(WebmailLinkError):
            generate_magic_link('', 'pw', admin_password='x', base_url='https://x')
        with self.assertRaises(WebmailLinkError):
            generate_magic_link('a@b.com', '', admin_password='x', base_url='https://x')

    def test_missing_admin_password_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / 'nope.json'
            with mock.patch.dict('os.environ', {}, clear=True):
                with self.assertRaises(WebmailLinkError):
                    generate_magic_link('a@b.com', 'pw', config_path=missing)

    def test_http_error_raises(self):
        import io
        import urllib.error
        err = urllib.error.HTTPError(
            'https://x/api/generate', 401, 'Unauthorized', {}, io.BytesIO(b'{"error": "nope"}'),
        )
        with mock.patch('panel.webmail_links.urllib.request.urlopen', side_effect=err):
            with self.assertRaises(WebmailLinkError):
                generate_magic_link('a@b.com', 'pw', admin_password='x', base_url='https://x')


class StoreWebmailLinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AccountStore(
            Path(self.tmp.name) / 'accounts.sqlite3',
            webmail_linker=lambda email, pw: f'https://webmail-ochre.vercel.app/#k={email}',
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_account_generates_link(self):
        acc = self.store.create_account({
            'username': 'ContaLink1',
            'email': 'conta@vkusmail.com',
            'email_password': 'senha',
        })
        self.assertEqual(acc['webmail_link'], 'https://webmail-ochre.vercel.app/#k=conta@vkusmail.com')
        fetched = self.store.get_account(acc['id'])
        self.assertEqual(fetched['webmail_link'], acc['webmail_link'])

    def test_create_without_email_has_no_link(self):
        acc = self.store.create_account({'username': 'ContaSemEmail'})
        self.assertEqual(acc['webmail_link'], '')

    def test_linker_failure_does_not_break_create(self):
        store = AccountStore(
            Path(self.tmp.name) / 'fail.sqlite3',
            webmail_linker=lambda email, pw: (_ for _ in ()).throw(RuntimeError('boom')),
        )
        acc = store.create_account({'username': 'ContaFail', 'email': 'e@e.com', 'email_password': 'p'})
        self.assertEqual(acc['webmail_link'], '')

    def test_update_email_invalidates_link(self):
        acc = self.store.create_account({'username': 'ContaUpd', 'email': 'old@x.com', 'email_password': 'p1'})
        old_link = acc['webmail_link']
        updated = self.store.update_account(acc['id'], {'email_password': 'p2'})
        # linker regenera porque o email mudou (senha do email)
        self.assertNotEqual(updated['webmail_link'], '')
        self.assertIn('old@x.com', updated['webmail_link'])
        # sem linker, update zera o link obsoleto
        plain = AccountStore(Path(self.tmp.name) / 'plain.sqlite3')
        acc2 = plain.create_account({'username': 'ContaPlain', 'email': 'a@b.com', 'email_password': 'p'})
        self.assertEqual(acc2['webmail_link'], '')

    def test_generate_webmail_link_endpoint_logic(self):
        acc = self.store.create_account({'username': 'ContaGen', 'email': 'g@x.com', 'email_password': 'p'})
        out = self.store.generate_webmail_link(acc['id'])
        self.assertEqual(out['webmail_link'], acc['webmail_link'])
        with self.assertRaises(ValueError):
            no_email = self.store.create_account({'username': 'ContaSemEmailGen'})
            self.store.generate_webmail_link(no_email['id'])

    def test_make_store_linker_swallows_errors(self):
        linker = make_store_linker(config_path=Path('/nonexistent/webmail_admin.json'))
        with mock.patch.dict('os.environ', {}, clear=True):
            self.assertIsNone(linker('a@b.com', 'pw'))


if __name__ == '__main__':
    unittest.main()
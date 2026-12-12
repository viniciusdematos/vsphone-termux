import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import panel_sync
from panel.inbox_watcher import InboxFolderWatcher, parse_bulk_text
from panel.mac_handoff import MacHandoffManager
from panel.server import VSPhonePanelServer
from panel.store import AccountStore

FAKE_COOKIE_1 = '_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone.|_TOKEN_ALPHA_111111111111111111111'
FAKE_COOKIE_2 = '_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone.|_TOKEN_BETA_2222222222222222222222'


class ParseBulkAndInboxTests(unittest.TestCase):
    def test_parse_user_pass_cookie_preserves_cookie_with_colons_and_pipes(self) -> None:
        text = '\n'.join([
            '# comentario',
            f'CloneUm:Senha@123:{FAKE_COOKIE_1}',
            f'CloneDois|Pass456|mail@ex.com|MailPass|{FAKE_COOKIE_2}',
            f'CloneTres;Pass789;.ROBLOSECURITY={FAKE_COOKIE_1}',
            'CloneQuatro:SomenteSenha',
        ])
        rows = parse_bulk_text(text, default_status='estoque')
        self.assertEqual(len(rows), 4)

        self.assertEqual(rows[0]['username'], 'CloneUm')
        self.assertEqual(rows[0]['password'], 'Senha@123')
        self.assertNotIn('email', rows[0])
        self.assertEqual(rows[0]['cookies'], FAKE_COOKIE_1)
        self.assertEqual(rows[0]['status'], 'estoque')

        self.assertEqual(rows[1]['username'], 'CloneDois')
        self.assertEqual(rows[1]['password'], 'Pass456')
        self.assertEqual(rows[1]['email'], 'mail@ex.com')
        self.assertEqual(rows[1]['email_password'], 'MailPass')
        self.assertEqual(rows[1]['cookies'], FAKE_COOKIE_2)

        self.assertEqual(rows[2]['username'], 'CloneTres')
        self.assertEqual(rows[2]['password'], 'Pass789')
        self.assertEqual(rows[2]['cookies'], FAKE_COOKIE_1)

        self.assertEqual(rows[3]['username'], 'CloneQuatro')
        self.assertEqual(rows[3]['password'], 'SomenteSenha')
        self.assertNotIn('cookies', rows[3])

    def test_inbox_watcher_imports_txt_and_moves_to_importados(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = AccountStore(base / 'accounts.sqlite3')
            inbox_dir = base / 'importar_clones'
            watcher = InboxFolderWatcher(inbox_dir, store, default_status='estoque', notify_fn=lambda _m: None)

            f1 = inbox_dir / 'lote1.txt'
            f1.write_text(
                f'PirataA:PassA:{FAKE_COOKIE_1}\nPirataB:PassB:{FAKE_COOKIE_2}\n',
                encoding='utf-8',
            )
            results = watcher.scan_once(check_stability=False)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]['created'], 2)
            self.assertFalse(f1.exists())
            self.assertTrue((inbox_dir / 'importados' / 'lote1.txt').is_file())

            a = store.get_by_username('PirataA', include_secrets=True)
            self.assertIsNotNone(a)
            self.assertEqual(a['status'], 'estoque')
            self.assertEqual(a['password'], 'PassA')
            self.assertEqual(a['cookies'], FAKE_COOKIE_1)

            # Mesmo nome de arquivo novamente não sobrescreve o anterior em importados/
            f2 = inbox_dir / 'lote1.txt'
            f2.write_text(f'PirataC:PassC:{FAKE_COOKIE_1}\n', encoding='utf-8')
            results2 = watcher.scan_once(check_stability=False)
            self.assertEqual(results2[0]['created'], 1)
            self.assertFalse(f2.exists())
            moved_files = list((inbox_dir / 'importados').glob('lote1*.txt'))
            self.assertEqual(len(moved_files), 2)


class VSPhonePanelHttpIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        base = Path(self._td.name)
        self.store = AccountStore(base / 'accounts.sqlite3')
        self.inbox = InboxFolderWatcher(base / 'importar_clones', self.store, notify_fn=lambda _m: None)
        self.token = 'test-sync-token-1234567890'
        self.handoff_calls = []

        def fake_handoff(**kw):
            self.handoff_calls.append(kw)
            return {'ok': True, 'username': kw['username']}

        self.mac_handoff = MacHandoffManager(self.store, data_dir=base, runner_fn=fake_handoff)
        self.srv = VSPhonePanelServer(
            ('127.0.0.1', 0),
            store=self.store,
            sync_token=self.token,
            static_dir=ROOT / 'panel/static',
            inbox_watcher=self.inbox,
            mac_handoff=self.mac_handoff,
            quiet=True,
        )
        self.port = self.srv.server_address[1]
        self.base_url = f'http://127.0.0.1:{self.port}'
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._thread.join(timeout=2.0)
        self._td.cleanup()

    def test_pull_cookie_telemetry_and_mac_handoff_end_to_end(self) -> None:
        # 1. Joga arquivo .txt na pasta e escaneia via API local
        txt_file = self.inbox.watch_dir / 'clones.txt'
        txt_file.write_text(
            f'ContaUm:Senha1:{FAKE_COOKIE_1}\nContaDois:Senha2:{FAKE_COOKIE_2}\n',
            encoding='utf-8',
        )
        req_scan = urllib.request.Request(
            f'{self.base_url}/api/inbox/scan',
            data=b'{}',
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req_scan, timeout=5) as resp:
            scan_data = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(scan_data['ok'])
        self.assertEqual(len(scan_data['results']), 1)
        self.assertFalse(txt_file.exists())

        # 2. Ping sem token falha (401) e com token passa (200)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f'{self.base_url}/api/telemetry/ping', timeout=5)
        self.assertEqual(ctx.exception.code, 401)

        # 3. Termux VM 1 e VM 2 puxam clones distintos atomicamente
        acc1 = panel_sync.pull_cookie_from_panel(self.base_url, self.token, vm_label='VSPHONE_01')
        acc2 = panel_sync.pull_cookie_from_panel(self.base_url, self.token, vm_label='VSPHONE_02')
        self.assertEqual(acc1['username'], 'ContaUm')
        self.assertEqual(acc1['cookies'], FAKE_COOKIE_1)
        self.assertEqual(acc1['vm_label'], 'VSPHONE_01')
        self.assertEqual(acc1['status'], 'upando')
        self.assertEqual(acc2['username'], 'ContaDois')
        self.assertEqual(acc2['vm_label'], 'VSPHONE_02')

        # Estoque vazio retorna erro
        with self.assertRaises(RuntimeError):
            panel_sync.pull_cookie_from_panel(self.base_url, self.token, vm_label='VSPHONE_03')

        # 4. Sync de telemetria atualiza level/frutas sem apagar senha nem cookie
        sync_payload = json.dumps({
            'username': 'ContaUm',
            'vm_label': 'VSPHONE_01',
            'level': 1550,
            'race': 'Shark',
            'race_stage': 'V3',
            'devil_fruit': 'Buddha',
            'mythical_fruits': {'Kitsune': {'count': 1, 'category': 'Blox Fruit'}},
        }).encode('utf-8')
        req_sync = urllib.request.Request(
            f'{self.base_url}/api/telemetry/sync',
            data=sync_payload,
            headers={'Content-Type': 'application/json', 'X-Sync-Token': self.token},
            method='POST',
        )
        with urllib.request.urlopen(req_sync, timeout=5) as resp:
            sync_res = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(sync_res['ok'])

        stored = self.store.get_by_username('ContaUm', include_secrets=True)
        self.assertEqual(stored['level'], 1550)
        self.assertEqual(stored['password'], 'Senha1')
        self.assertEqual(stored['cookies'], FAKE_COOKIE_1)
        self.assertIn('Kitsune', stored['mythical_fruits'])

        # 5. Mac handoff usa cookie salvo no SQLite mesmo se payload vier sem cookie
        handoff_res = panel_sync.request_mac_handoff(
            self.base_url,
            self.token,
            username='ContaUm',
            alias='main',
            vm_label='VSPHONE_01',
            blox_fruits_url='https://www.roblox.com/games/start?placeId=2753915549',
            reason='challenge_detected',
            cookie='',
            poll_interval_seconds=0.05,
            sleep_fn=lambda _s: time.sleep(0.02),
        )
        self.assertEqual(handoff_res['status'], 'completed')
        self.assertEqual(len(self.handoff_calls), 1)
        self.assertEqual(self.handoff_calls[0]['cookie'], FAKE_COOKIE_1)

        # 6. UI HTML responde em localhost
        with urllib.request.urlopen(f'{self.base_url}/', timeout=5) as resp:
            html = resp.read().decode('utf-8')
        self.assertIn('Painel VSPhone', html)


if __name__ == '__main__':
    unittest.main()

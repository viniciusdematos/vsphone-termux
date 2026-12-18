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
from panel.paste_clones import extract_valid_clones, read_multiline_unlimited, write_clones_txt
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

    def test_paste_clones_writes_atomic_txt_filters_noise_and_watcher_ignores_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = AccountStore(base / 'accounts.sqlite3')
            inbox_dir = base / 'importar_clones'
            watcher = InboxFolderWatcher(inbox_dir, store, default_status='estoque', notify_fn=lambda _m: None)

            launcher = inbox_dir / 'COLAR CLONES.command'
            launcher.write_text('#!/bin/zsh\necho ok\n', encoding='utf-8')

            long_cookie = '_|WARNING:-DO-NOT-SHARE-THIS.--' + ('A' * 1500)
            pasted = f'Cabecalho aleatorio\nCloneLong:Senha999:{long_cookie}\nCloneCurto:Pass2:{FAKE_COOKIE_2}\n'
            entries, clean_lines, invalid = extract_valid_clones(pasted)
            self.assertEqual(len(entries), 2)
            self.assertEqual(len(clean_lines), 2)
            self.assertEqual(invalid, ['Cabecalho aleatorio'])

            res = write_clones_txt(inbox_dir, pasted)
            self.assertTrue(res['ok'])
            created_path = Path(res['path'])
            self.assertTrue(created_path.is_file())
            self.assertEqual(created_path.stat().st_mode & 0o777, 0o600)

            scan_res = watcher.scan_once(check_stability=False)
            self.assertEqual(len(scan_res), 1)
            self.assertEqual(scan_res[0]['created'], 2)
            self.assertTrue(launcher.is_file())
            acc = store.get_by_username('CloneLong', include_secrets=True)
            self.assertIsNotNone(acc)
            self.assertEqual(acc['cookies'], long_cookie)

    def test_paste_clones_tty_handles_cookie_longer_than_macos_max_canon(self) -> None:
        import os
        import pty

        long_cookie = '_|WARNING:-DO-NOT-SHARE-THIS.--' + ('Z' * 1600)
        payload = f'\x1b[200~BigUser:BigPass:{long_cookie}\r\x1b[201~\r\n'.encode('utf-8')
        master_fd, slave_fd = pty.openpty()
        result_holder = {}

        def reader() -> None:
            result_holder['text'] = read_multiline_unlimited(slave_fd)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        try:
            time.sleep(0.05)
            # Escreve em blocos simulando Cmd+V no Terminal.app
            for i in range(0, len(payload), 256):
                os.write(master_fd, payload[i:i + 256])
                time.sleep(0.005)
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive(), 'Leitura TTY travou em vez de encerrar na linha vazia')
        finally:
            os.close(master_fd)
            os.close(slave_fd)

        self.assertEqual(result_holder.get('text'), f'BigUser:BigPass:{long_cookie}')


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

        # 6. UI HTML responde em localhost com layout limpo (somente míticas, sem lendárias)
        with urllib.request.urlopen(f'{self.base_url}/', timeout=5) as resp:
            html = resp.read().decode('utf-8')
        self.assertIn('Painel VSPhone', html)
        self.assertIn('Level / Raça / Estilo', html)
        self.assertIn('Frutas Míticas', html)
        self.assertIn('Itens Míticos', html)
        self.assertNotIn('legendary_items', html)
        self.assertNotIn('Lendárias', html)

    def test_telemetry_authoritative_replace_filters_and_style_switch(self) -> None:
        self.store.upsert_telemetry({
            'username': 'MythTest',
            'level': 1500,
            'race': 'Shark V2',
            'fighting_style': 'Combat',
            'fighting_style_mastery': 120,
            'inventory_source': 'gc_cache',
            'mythical_fruits': {
                'Kitsune': {'count': 1, 'category': 'fruit', 'sources': ['inventory:gc_cache']},
                'Dough': {'count': 1, 'category': 'fruit', 'sources': ['equipped']},
                'Crimson Kitsune': {'count': 1, 'category': 'skin'},
            },
            'mythical_items': {
                'Hallow Scythe': {'count': 1, 'category': 'swords', 'mastery': 200},
                'Mirror Fractal': {'count': 1, 'category': 'materials'},
                'Pure Red': {'count': 1, 'category': 'aura'},
            },
            'legendary_items': {
                'Eagle': {'count': 1, 'category': 'fruits'},
            },
        })

        acc = self.store.get_by_username('MythTest', include_secrets=False)
        self.assertIsNotNone(acc)
        self.assertEqual(acc['race'], 'Shark')
        self.assertEqual(acc['race_stage'], 'V2')
        self.assertEqual(acc['race_display'], 'Shark V2')
        self.assertEqual(list(acc['mythical_fruits'].keys()), ['Kitsune'])
        self.assertEqual(list(acc['mythical_items'].keys()), ['Hallow Scythe'])
        self.assertEqual(acc['mythical_count'], 2)

        # Busca por fruta lendária não polui resultado
        self.assertEqual(self.store.list_accounts(search='Eagle'), [])

        # Troca de estilo sem maestria não carrega maestria do estilo antigo; commf_getInventory substitui exatamente
        self.store.upsert_telemetry({
            'username': 'MythTest',
            'level': 1600,
            'fighting_style': 'Black Leg',
            'fighting_style_mastery': None,
            'inventory_source': 'commf_getInventory',
            'mythical_fruits': {'Dough': {'count': 1, 'category': 'fruit', 'sources': ['inventory:commf_getInventory']}},
            'mythical_items': {},
        })
        acc2 = self.store.get_by_username('MythTest', include_secrets=False)
        self.assertEqual(acc2['fighting_style'], 'Black Leg')
        self.assertIsNone(acc2['fighting_style_mastery'])
        self.assertEqual(list(acc2['mythical_fruits'].keys()), ['Dough'])
        self.assertEqual(acc2['mythical_items'], {})

        st = self.store.stats()
        self.assertTrue(bool(st['last_sync_at']))
        self.assertEqual(st['total_mythical_fruits'], 1)
        self.assertEqual(st['total_mythical_items'], 0)

    def test_tunnel_or_proxy_headers_block_ui_and_crud_but_allow_sync_token_routes(self) -> None:
        self.store.create_account({
            'username': 'ContaTunel',
            'password': 'SecretPassword123',
            'cookies': FAKE_COOKIE_1,
            'status': 'estoque',
        })

        # Simula requisição vinda de cloudflared (socket 127.0.0.1, mas com Host externo ou headers CF/X-Forwarded-For)
        blocked_header_sets = [
            {'Host': 'demo-random.trycloudflare.com'},
            {'CF-Connecting-IP': '203.0.113.10'},
            {'X-Forwarded-For': '203.0.113.10'},
            {'CF-Ray': '1234567890abcdef-GRU'},
        ]
        for path in ('/', '/api/accounts', '/api/stats'):
            for hdrs in blocked_header_sets:
                req = urllib.request.Request(f'{self.base_url}{path}', headers=hdrs, method='GET')
                with self.assertRaises(urllib.error.HTTPError, msg=f'Deveria bloquear {path} com {hdrs}') as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)

        # POST /api/import também bloqueado via túnel
        req_imp = urllib.request.Request(
            f'{self.base_url}/api/import',
            data=b'{"text":"a:b"}',
            headers={'Content-Type': 'application/json', 'CF-Connecting-IP': '203.0.113.10'},
            method='POST',
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx_imp:
            urllib.request.urlopen(req_imp, timeout=5)
        self.assertEqual(ctx_imp.exception.code, 403)

        # Rotas de VM com X-Sync-Token continuam funcionando normalmente através do túnel
        tunnel_auth_headers = {
            'Host': 'demo-random.trycloudflare.com',
            'CF-Connecting-IP': '203.0.113.10',
            'X-Forwarded-For': '203.0.113.10',
            'X-Sync-Token': self.token,
        }
        req_ping = urllib.request.Request(f'{self.base_url}/api/telemetry/ping', headers=tunnel_auth_headers)
        with urllib.request.urlopen(req_ping, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read().decode('utf-8'))['ok'])

        req_pull = urllib.request.Request(
            f'{self.base_url}/api/accounts/pull-cookie',
            data=json.dumps({'vm_label': 'VSPHONE_01'}).encode('utf-8'),
            headers={**tunnel_auth_headers, 'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req_pull, timeout=5) as resp:
            pulled = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(pulled['ok'])
        self.assertEqual(pulled['account']['username'], 'ContaTunel')
        self.assertEqual(pulled['account']['cookies'], FAKE_COOKIE_1)

        # Sem token pelo túnel continua retornando 401
        req_no_tok = urllib.request.Request(
            f'{self.base_url}/api/accounts/pull-cookie',
            data=b'{"vm_label":"VSPHONE_02"}',
            headers={'Host': 'demo-random.trycloudflare.com', 'CF-Connecting-IP': '203.0.113.10', 'Content-Type': 'application/json'},
            method='POST',
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx_401:
            urllib.request.urlopen(req_no_tok, timeout=5)
        self.assertEqual(ctx_401.exception.code, 401)

    def test_pull_cookie_auto_assigns_sequential_vm_labels_and_persists_in_config(self) -> None:
        import login_cookie

        for idx in range(1, 5):
            self.store.create_account({
                'username': f'AutoClone{idx}',
                'password': f'Pass{idx}',
                'cookies': FAKE_COOKIE_1,
                'status': 'estoque',
            })

        # VM 1 sem vm_label recebe VSPHONE_01 e salva no monitor_termux.json
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            tok_file = base / 'data/sync_token.txt'
            tok_file.parent.mkdir(parents=True, exist_ok=True)
            tok_file.write_text(self.token + '\n', encoding='utf-8')
            cfg_path = base / 'monitor_termux.json'
            cfg = json.loads((ROOT / 'monitor_termux.example.json').read_text(encoding='utf-8'))
            cfg['panel_sync']['url'] = f'{self.base_url}/api/telemetry/sync'
            cfg['panel_sync']['vm_label'] = ''
            cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

            pulled1 = login_cookie.pull_cookie_using_config(cfg_path)
            self.assertEqual(pulled1['username'], 'AutoClone1')
            self.assertEqual(pulled1['vm_label'], 'VSPHONE_01')
            saved_cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            self.assertEqual(saved_cfg['panel_sync']['vm_label'], 'VSPHONE_01')

        # VM 2 com AUTO recebe VSPHONE_02
        pulled2 = panel_sync.pull_cookie_from_panel(self.base_url, self.token, vm_label='AUTO')
        self.assertEqual(pulled2['vm_label'], 'VSPHONE_02')

        # VM com label explícito VSPHONE_10 é respeitado
        pulled3 = panel_sync.pull_cookie_from_panel(self.base_url, self.token, vm_label='VSPHONE_10')
        self.assertEqual(pulled3['vm_label'], 'VSPHONE_10')

        # Próxima VM automática pula para VSPHONE_11 (sem colisão)
        pulled4 = panel_sync.pull_cookie_from_panel(self.base_url, self.token, vm_label='')
        self.assertEqual(pulled4['vm_label'], 'VSPHONE_11')


class MacHandoffRunnerTests(unittest.TestCase):
    def test_run_manual_mac_handoff_uses_real_roblox_mac_api(self) -> None:
        from unittest import mock
        from panel import mac_handoff, roblox_mac

        verified = {
            'valid': True,
            'user_id': 12345,
            'name': 'Rustdd1823',
            'display_name': 'Rustdd1823',
            'matches_expected_username': True,
        }
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / '.mac_handoff.lock'
            with mock.patch.object(roblox_mac, 'verify_cookie', return_value=verified) as m_verify, \
                mock.patch.object(roblox_mac, 'cleanup_roblox_mac', return_value={'clean': True}) as m_clean, \
                mock.patch.object(roblox_mac, 'snapshot_roblox_logs', return_value={'old_Player_last.log'}) as m_snap, \
                mock.patch.object(roblox_mac, 'launch_mac_with_cookie', return_value={'player_pids': [999]}) as m_launch, \
                mock.patch.object(roblox_mac, 'wait_for_game_entry', return_value={'entered': True, 'final_place_id': '2753915549'}) as m_wait, \
                mock.patch.object(roblox_mac, 'quit_roblox_player', return_value={'was_running': True}) as m_quit, \
                mock.patch.object(roblox_mac, 'clear_shared_studio_keychain', return_value={'ok': True, 'deleted': 1}) as m_keychain, \
                mock.patch.object(mac_handoff.challenge, 'build_helper', return_value=Path('/unused/helper')), \
                mock.patch.object(mac_handoff.challenge, 'ChallengeController') as m_controller, \
                mock.patch.object(mac_handoff, '_notify_macos'):
                res = mac_handoff.run_manual_mac_handoff(
                    username='Rustdd1823',
                    cookie=FAKE_COOKIE_1,
                    vm_label='VSPHONE',
                    lock_path=lock_path,
                    notify_fn=lambda _m: None,
                )

        self.assertTrue(res['ok'])
        self.assertEqual(res['username'], 'Rustdd1823')
        m_verify.assert_called_once_with(FAKE_COOKIE_1, expected_username='Rustdd1823')
        m_clean.assert_called_once_with()
        m_snap.assert_called_once_with()
        m_launch.assert_called_once()
        self.assertEqual(m_launch.call_args.args, (FAKE_COOKIE_1, '2753915549'))
        self.assertEqual(m_launch.call_args.kwargs['expected_username'], 'Rustdd1823')
        self.assertEqual(m_launch.call_args.kwargs['verify_fn'](), verified)
        m_controller.return_value.prepare.assert_called_once_with()
        self.assertIs(m_wait.call_args.kwargs['challenge_controller'], m_controller.return_value)
        m_wait.assert_called_once()
        self.assertEqual(m_wait.call_args.kwargs['pre_existing_logs'], {'old_Player_last.log'})
        m_quit.assert_called_once_with()
        m_keychain.assert_called_once_with()

    def test_verify_cookie_distinguishes_403_moderated_from_401_expired(self) -> None:
        from panel import roblox_mac

        class FakeResp:
            def __init__(self, status: int, body: bytes) -> None:
                self.status = status
                self._body = body

            def read(self) -> bytes:
                return self._body

        class FakeConn:
            def __init__(self, status: int, body: bytes) -> None:
                self._resp = FakeResp(status, body)

            def request(self, *_a, **_kw) -> None:
                pass

            def getresponse(self) -> FakeResp:
                return self._resp

            def close(self) -> None:
                pass

        res_403 = roblox_mac.verify_cookie(
            FAKE_COOKIE_1,
            connection_cls=lambda *_a, **_kw: FakeConn(403, b'{"errors":[{"code":0,"message":"User is moderated"}]}'),
        )
        self.assertFalse(res_403['valid'])
        self.assertEqual(res_403['http_status'], 403)
        self.assertEqual(res_403['reason'], 'account_moderated_or_locked')

        res_401 = roblox_mac.verify_cookie(
            FAKE_COOKIE_1,
            connection_cls=lambda *_a, **_kw: FakeConn(401, b'{"errors":[{"code":9002,"message":"User is not authenticated"}]}'),
        )
        self.assertFalse(res_401['valid'])
        self.assertEqual(res_401['http_status'], 401)
        self.assertEqual(res_401['reason'], 'cookie_invalid_or_expired')


class AutoRotatePanelTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        base = Path(self._td.name)
        self.store = AccountStore(base / 'accounts.sqlite3')
        self.token = 'test-auto-rotate-token-999'
        self.srv = VSPhonePanelServer(
            ('127.0.0.1', 0),
            store=self.store,
            sync_token=self.token,
            static_dir=ROOT / 'panel/static',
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

    def test_auto_promote_requires_level_2800_and_godhuman(self) -> None:
        self.store.create_account({
            'username': 'FarmUser',
            'status': 'upando',
            'vm_label': 'VSPHONE_01',
            'cookies': FAKE_COOKIE_1,
        })
        self.store.create_account({
            'username': 'FarmUserLow',
            'status': 'upando',
            'vm_label': 'VSPHONE_02',
            'cookies': FAKE_COOKIE_2,
        })

        # Level 2800 com Electric Claw (sem Godhuman) permanece em upando
        r1 = self.store.upsert_telemetry({
            'username': 'FarmUser',
            'level': 2800,
            'fighting_style': 'Electric Claw',
            'fighting_style_mastery': 600,
            'fighting_styles': {'Electric Claw': 600},
        })
        self.assertFalse(r1['promoted_to_pronta'])
        self.assertEqual(r1['account']['status'], 'upando')

        # Level 2799 com Godhuman permanece em upando
        r2 = self.store.upsert_telemetry({
            'username': 'FarmUserLow',
            'level': 2799,
            'fighting_style': 'Godhuman',
            'fighting_style_mastery': 400,
            'fighting_styles': {'Godhuman': 400},
        })
        self.assertFalse(r2['promoted_to_pronta'])
        self.assertEqual(r2['account']['status'], 'upando')

        # Level 2800 + Godhuman promove automaticamente para pronta
        r3 = self.store.upsert_telemetry({
            'username': 'FarmUser',
            'level': 2800,
            'fighting_style': 'Godhuman',
            'fighting_style_mastery': 600,
            'fighting_styles': {'Godhuman': 600},
        })
        self.assertTrue(r3['promoted_to_pronta'])
        self.assertEqual(r3['account']['status'], 'pronta')

    def test_rotate_finished_endpoint_atomic_switch_and_skip_bad_health(self) -> None:
        self.store.create_account({
            'username': 'DoneUser',
            'status': 'upando',
            'vm_label': 'VSPHONE_02',
            'cookies': FAKE_COOKIE_1,
            'level': 2799,
        })
        bad_acc = self.store.create_account({
            'username': 'DeadStockUser',
            'status': 'estoque',
            'cookies': FAKE_COOKIE_2,
        })
        self.store.record_health_result(
            bad_acc['id'],
            health_status='cookie_invalido',
            health_detail='Expirado',
        )
        self.store.create_account({
            'username': 'FreshStockUser',
            'status': 'estoque',
            'cookies': FAKE_COOKIE_2,
        })

        rot1 = panel_sync.rotate_finished_on_panel(
            self.base_url,
            self.token,
            username='DoneUser',
            vm_label='VSPHONE_02',
            level=2800,
            fighting_style='Godhuman',
            fighting_style_mastery=600,
            fighting_styles={'Godhuman': 600},
            pull_next=True,
        )
        self.assertTrue(rot1['ok'])
        self.assertTrue(rot1['promoted_to_pronta'])
        self.assertFalse(rot1['stock_empty'])
        self.assertEqual(rot1['finished_account']['status'], 'pronta')
        self.assertEqual(rot1['finished_account']['level'], 2800)
        self.assertEqual(rot1['next_account']['username'], 'FreshStockUser')
        self.assertEqual(rot1['next_account']['vm_label'], 'VSPHONE_02')
        self.assertEqual(rot1['next_account']['status'], 'upando')

        # Se a VM marcar o clone puxado como cookie inválido, ele volta sem vm_label e não trava o próximo pull
        mk = panel_sync.mark_pulled_invalid_on_panel(
            self.base_url,
            self.token,
            username='FreshStockUser',
            health_status='cookie_invalido',
            detail='HTTP 401',
        )
        self.assertEqual(mk['account']['health_status'], 'cookie_invalido')
        self.assertEqual(mk['account']['vm_label'], '')

        # Estoque vazio: move a conta finalizada para pronta e sinaliza stock_empty=True
        rot2 = panel_sync.rotate_finished_on_panel(
            self.base_url,
            self.token,
            username='DoneUser',
            vm_label='VSPHONE_02',
            level=2800,
            fighting_style='Godhuman',
            pull_next=True,
        )
        self.assertTrue(rot2['ok'])
        self.assertTrue(rot2['stock_empty'])
        self.assertIsNone(rot2['next_account'])

    def test_auto_rotate_config_endpoints_and_promote_existing(self) -> None:
        self.store.create_account({
            'username': 'AlreadyMaxed',
            'status': 'upando',
            'level': 2800,
            'fighting_style': 'Godhuman',
            'fighting_style_mastery': 600,
            'fighting_styles': {'Godhuman': 600},
        })
        # Atualiza config via localhost -> promove contas já elegíveis
        req = urllib.request.Request(
            f'{self.base_url}/api/auto-rotate/config',
            data=json.dumps({'enabled': True, 'target_level': 2800, 'require_godhuman': True, 'auto_pull_next': True}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(body['ok'])
        self.assertIn('AlreadyMaxed', body['promoted'])
        self.assertEqual(self.store.get_by_username('AlreadyMaxed')['status'], 'pronta')

        # Leitura via X-Sync-Token (para VMs via Tailscale/túnel) funciona
        cfg = panel_sync.fetch_auto_rotate_config(self.base_url, self.token)
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg['target_level'], 2800)


if __name__ == '__main__':
    unittest.main()

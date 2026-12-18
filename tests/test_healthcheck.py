import datetime as dt
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from panel.healthcheck import (
    HealthCheckConfig,
    HealthCheckManager,
    build_launchd_plist,
    check_roblox_account_health,
    is_health_worsening,
)
from panel.server import VSPhonePanelServer
from panel.store import AccountStore, TZ

FAKE_COOKIE = '_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone.|_TEST_HEALTH_COOKIE_001'


def _make_router(routes):
    """Cria um http_fn determinístico baseado em (method, url) -> lista ou callable de (status, headers, json_or_bytes)."""
    calls = []

    def http_fn(method, url, headers, body, timeout):
        calls.append((method, url, headers, body))
        handler = routes.get((method, url))
        if handler is None:
            raise AssertionError(f'Rota não mockada: {method} {url}')
        item = handler(method, url, headers, body) if callable(handler) else handler.pop(0) if isinstance(handler, list) else handler
        status, resp_hdrs, payload = item
        if isinstance(payload, (dict, list)):
            raw = json.dumps(payload).encode('utf-8')
        elif isinstance(payload, str):
            raw = payload.encode('utf-8')
        else:
            raw = payload
        return status, resp_hdrs, raw

    return http_fn, calls


class RobloxHealthCheckerLogicTests(unittest.TestCase):
    def test_hybrid_active_resolves_missing_user_id(self) -> None:
        http_fn, _ = _make_router({
            ('POST', 'https://users.roblox.com/v1/usernames/users'): (
                200, {}, {'data': [{'id': 777123, 'name': 'ContaBoa'}]}
            ),
            ('GET', 'https://users.roblox.com/v1/users/777123'): (
                200, {}, {'id': 777123, 'name': 'ContaBoa', 'isBanned': False}
            ),
            ('GET', 'https://users.roblox.com/v1/users/authenticated'): (
                200, {}, {'id': 777123, 'name': 'ContaBoa'}
            ),
            ('GET', 'https://usermoderation.roblox.com/v1/not-approved'): (
                200, {}, {}
            ),
        })
        res = check_roblox_account_health(
            {'username': 'ContaBoa', 'cookies': FAKE_COOKIE, 'roblox_user_id': None},
            http_fn=http_fn,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(res['health_status'], 'ativa')
        self.assertFalse(res['is_permanent_ban'])
        self.assertEqual(res['roblox_user_id'], 777123)

    def test_public_only_when_no_cookie_saved(self) -> None:
        http_fn, calls = _make_router({
            ('GET', 'https://users.roblox.com/v1/users/555'): (
                200, {}, {'id': 555, 'name': 'SemCookie', 'isBanned': False}
            ),
        })
        res = check_roblox_account_health(
            {'username': 'SemCookie', 'cookies': '', 'roblox_user_id': 555},
            http_fn=http_fn,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(res['health_status'], 'ativa')
        self.assertIn('sem cookie', res['health_detail'].lower())
        self.assertEqual(len(calls), 1)

    def test_permanent_ban_detected_even_when_cookie_expired(self) -> None:
        http_fn, _ = _make_router({
            ('GET', 'https://users.roblox.com/v1/users/999'): (
                200, {}, {'id': 999, 'name': 'ContaBan', 'isBanned': True}
            ),
            ('GET', 'https://users.roblox.com/v1/users/authenticated'): (
                401, {}, {'errors': [{'code': 0, 'message': 'Unauthorized'}]}
            ),
        })
        res = check_roblox_account_health(
            {'username': 'ContaBan', 'cookies': FAKE_COOKIE, 'roblox_user_id': 999},
            http_fn=http_fn,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(res['health_status'], 'banida')
        self.assertTrue(res['is_permanent_ban'])

    def test_temporary_ban_from_not_approved_is_moderada_not_permanent(self) -> None:
        http_fn, _ = _make_router({
            ('GET', 'https://users.roblox.com/v1/users/888'): (
                200, {}, {'id': 888, 'name': 'ContaTemp', 'isBanned': False}
            ),
            ('GET', 'https://users.roblox.com/v1/users/authenticated'): (
                200, {}, {'id': 888, 'name': 'ContaTemp'}
            ),
            ('GET', 'https://usermoderation.roblox.com/v1/not-approved'): (
                200,
                {},
                {
                    'punishmentId': 4242,
                    'punishmentTypeDescription': 'Ban 3 Days',
                    'messageToUser': 'Exploiting',
                    'endDate': '2026-12-20T12:00:00Z',
                },
            ),
        })
        res = check_roblox_account_health(
            {'username': 'ContaTemp', 'cookies': FAKE_COOKIE, 'roblox_user_id': 888},
            http_fn=http_fn,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(res['health_status'], 'moderada')
        self.assertFalse(res['is_permanent_ban'])
        self.assertIn('Ban 3 Days', res['health_detail'])

    def test_delete_punishment_in_not_approved_is_permanent_ban(self) -> None:
        http_fn, _ = _make_router({
            ('GET', 'https://users.roblox.com/v1/users/889'): (
                200, {}, {'id': 889, 'name': 'ContaDel', 'isBanned': False}
            ),
            ('GET', 'https://users.roblox.com/v1/users/authenticated'): (
                200, {}, {'id': 889, 'name': 'ContaDel'}
            ),
            ('GET', 'https://usermoderation.roblox.com/v1/not-approved'): (
                200,
                {},
                {
                    'punishmentId': 9901,
                    'punishmentTypeDescription': 'Delete',
                    'messageToUser': 'Account Deleted',
                    'endDate': None,
                },
            ),
        })
        res = check_roblox_account_health(
            {'username': 'ContaDel', 'cookies': FAKE_COOKIE, 'roblox_user_id': 889},
            http_fn=http_fn,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(res['health_status'], 'banida')
        self.assertTrue(res['is_permanent_ban'])

    def test_expired_cookie_on_active_public_profile_is_cookie_invalido(self) -> None:
        http_fn, _ = _make_router({
            ('GET', 'https://users.roblox.com/v1/users/111'): (
                200, {}, {'id': 111, 'name': 'CookieVelho', 'isBanned': False}
            ),
            ('GET', 'https://users.roblox.com/v1/users/authenticated'): (
                401, {}, {'errors': [{'code': 9002, 'message': 'Unauthorized'}]}
            ),
        })
        res = check_roblox_account_health(
            {'username': 'CookieVelho', 'cookies': FAKE_COOKIE, 'roblox_user_id': 111},
            http_fn=http_fn,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(res['health_status'], 'cookie_invalido')
        self.assertFalse(res['is_permanent_ban'])

    def test_cookie_username_mismatch_is_cookie_invalido(self) -> None:
        http_fn, _ = _make_router({
            ('GET', 'https://users.roblox.com/v1/users/112'): (
                200, {}, {'id': 112, 'name': 'Esperada', 'isBanned': False}
            ),
            ('GET', 'https://users.roblox.com/v1/users/authenticated'): (
                200, {}, {'id': 9999, 'name': 'OutraConta'}
            ),
        })
        res = check_roblox_account_health(
            {'username': 'Esperada', 'cookies': FAKE_COOKIE, 'roblox_user_id': 112},
            http_fn=http_fn,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(res['health_status'], 'cookie_invalido')
        self.assertIn('OutraConta', res['health_detail'])

    def test_429_retry_and_backoff_succeeds(self) -> None:
        sleeps = []
        http_fn, _ = _make_router({
            ('GET', 'https://users.roblox.com/v1/users/333'): [
                (429, {'retry-after': '1'}, {'errors': [{'message': 'Too many requests'}]}),
                (200, {}, {'id': 333, 'name': 'RetryOk', 'isBanned': False}),
            ],
        })
        res = check_roblox_account_health(
            {'username': 'RetryOk', 'cookies': '', 'roblox_user_id': 333},
            http_fn=http_fn,
            sleep_fn=lambda s: sleeps.append(s),
        )
        self.assertEqual(res['health_status'], 'ativa')
        self.assertEqual(sleeps, [1.0])

    def test_worsening_anti_spam_logic(self) -> None:
        self.assertTrue(is_health_worsening('', 'moderada'))
        self.assertTrue(is_health_worsening('ativa', 'banida'))
        self.assertTrue(is_health_worsening('cookie_invalido', 'banida'))
        self.assertFalse(is_health_worsening('moderada', 'moderada', {'moderation': {'punishment_id': '10'}}, {'moderation': {'punishment_id': '10'}}))
        self.assertTrue(is_health_worsening('moderada', 'moderada', {'moderation': {'punishment_id': '10'}}, {'moderation': {'punishment_id': '11'}}))
        self.assertFalse(is_health_worsening('ativa', 'erro'))
        self.assertFalse(is_health_worsening('moderada', 'ativa'))


class HealthCheckStoreAndManagerTests(unittest.TestCase):
    def test_legacy_sqlite_migration_adds_health_columns_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / 'legacy.sqlite3'
            con = sqlite3.connect(str(db_path))
            con.executescript("""
                CREATE TABLE accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    password TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    email_password TEXT NOT NULL DEFAULT '',
                    cookies TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'upando',
                    vm_label TEXT NOT NULL DEFAULT '',
                    watchdog_alias TEXT NOT NULL DEFAULT '',
                    roblox_user_id INTEGER,
                    notes TEXT NOT NULL DEFAULT '',
                    level INTEGER,
                    race TEXT NOT NULL DEFAULT '',
                    fighting_style TEXT NOT NULL DEFAULT '',
                    fighting_style_mastery INTEGER,
                    fighting_styles_json TEXT NOT NULL DEFAULT '{}',
                    devil_fruit TEXT NOT NULL DEFAULT '',
                    sea TEXT NOT NULL DEFAULT '',
                    beli INTEGER,
                    fragments INTEGER,
                    bounty INTEGER,
                    mythical_fruits_json TEXT NOT NULL DEFAULT '{}',
                    mythical_items_json TEXT NOT NULL DEFAULT '{}',
                    legendary_items_json TEXT NOT NULL DEFAULT '{}',
                    watchdog_state TEXT NOT NULL DEFAULT '',
                    inventory_source TEXT NOT NULL DEFAULT '',
                    last_sync_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO accounts (username, status, created_at, updated_at)
                VALUES ('Legada1', 'anunciada', '2026-01-01T00:00:00-03:00', '2026-01-01T00:00:00-03:00');
            """)
            con.commit()
            con.close()

            store = AccountStore(db_path)
            acc = store.get_by_username('Legada1')
            self.assertIsNotNone(acc)
            self.assertEqual(acc['status'], 'anunciada')
            self.assertEqual(acc['health_status'], '')
            self.assertEqual(store.list_health_runs(), [])

    def test_batch_scope_auto_move_anti_spam_and_schedule_logic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = AccountStore(base / 'accounts.sqlite3')
            a_pronta = store.create_account({'username': 'ProntaBan', 'status': 'pronta', 'cookies': FAKE_COOKIE})
            a_anunc = store.create_account({'username': 'AnuncMod', 'status': 'anunciada', 'cookies': FAKE_COOKIE})
            a_anunc_ok = store.create_account({'username': 'AnuncOk', 'status': 'anunciada', 'cookies': FAKE_COOKIE})
            store.create_account({'username': 'UpandoSkip', 'status': 'upando', 'cookies': FAKE_COOKIE})
            store.create_account({'username': 'VendidaSkip', 'status': 'vendida', 'cookies': FAKE_COOKIE})

            checked_names = []

            def fake_check(acc, **_kw):
                checked_names.append(acc['username'])
                if acc['username'] == 'ProntaBan':
                    return {
                        'health_status': 'banida',
                        'health_detail': 'Banimento permanente confirmado: isBanned=true',
                        'is_permanent_ban': True,
                        'roblox_user_id': 1001,
                        'meta': {'public_is_banned': True},
                    }
                if acc['username'] == 'AnuncMod':
                    return {
                        'health_status': 'moderada',
                        'health_detail': 'Ban 3 Days',
                        'is_permanent_ban': False,
                        'roblox_user_id': 1002,
                        'meta': {'moderation': {'punishment_id': '55'}},
                    }
                return {
                    'health_status': 'ativa',
                    'health_detail': 'Ativa',
                    'is_permanent_ban': False,
                    'roblox_user_id': 1003,
                    'meta': {},
                }

            discord_sent = []
            macos_sent = []
            fake_clock = [dt.datetime(2026, 12, 16, 9, 5, 0, tzinfo=TZ)]

            mgr = HealthCheckManager(
                store,
                config_path=base / 'hc.json',
                check_fn=fake_check,
                discord_fn=lambda u, p: (discord_sent.append((u, p)), 204)[1],
                macos_notify_fn=lambda t, m: macos_sent.append((t, m)),
                sleep_fn=lambda _s: None,
                now_fn=lambda: fake_clock[0],
                rng_fn=lambda _a, _b: 0.0,
            )
            mgr.update_config({
                'discord_webhook_url': 'https://discord.com/api/webhooks/12345/abcde',
                'discord_notify_daily_summary': True,
                'macos_notifications': True,
                'schedule_time': '09:00',
            })

            # Antes do primeiro run: precisa de catch-up e de run agendado (09:05 >= 09:00)
            self.assertTrue(mgr.should_run_catchup())
            self.assertTrue(mgr.should_run_scheduled())

            # Execução 1: checa apenas pronta + anunciada (3 contas)
            out1 = mgr.run_batch(trigger='scheduled')
            self.assertTrue(out1['ok'])
            self.assertEqual(set(checked_names), {'ProntaBan', 'AnuncMod', 'AnuncOk'})
            self.assertEqual(out1['run']['auto_moved_banned'], 1)
            self.assertEqual(len(out1['worsened']), 2)
            # Enviou 1 alerta imediato + 1 resumo diário no Discord, e 1 notificação macOS
            self.assertEqual(len(discord_sent), 2)
            self.assertEqual(len(macos_sent), 1)

            # ProntaBan foi movida para 'banida'; AnuncMod manteve 'anunciada'
            self.assertEqual(store.get_account(a_pronta['id'])['status'], 'banida')
            self.assertEqual(store.get_account(a_anunc['id'])['status'], 'anunciada')
            self.assertEqual(store.get_account(a_anunc['id'])['health_status'], 'moderada')
            self.assertEqual(store.get_account(a_anunc_ok['id'])['health_status'], 'ativa')

            # No mesmo dia (10:00), não dispara novamente
            fake_clock[0] = dt.datetime(2026, 12, 16, 10, 0, 0, tzinfo=TZ)
            self.assertFalse(mgr.should_run_scheduled())
            self.assertFalse(mgr.should_run_catchup())

            # Dia seguinte (09:05): dispara de novo; AnuncMod continua moderada (mesmo punishment_id)
            # -> NÃO dispara alerta imediato nem macOS, só aparece em persistent_problems do resumo diário!
            fake_clock[0] = dt.datetime(2026, 12, 17, 9, 5, 0, tzinfo=TZ)
            self.assertTrue(mgr.should_run_scheduled())
            self.assertTrue(mgr.should_run_catchup())
            checked_names.clear()
            discord_sent.clear()
            macos_sent.clear()

            out2 = mgr.run_batch(trigger='scheduled')
            # ProntaBan saiu do escopo porque já virou 'banida'
            self.assertEqual(set(checked_names), {'AnuncMod', 'AnuncOk'})
            self.assertEqual(len(out2['worsened']), 0)
            self.assertEqual(len(out2['persistent_problems']), 1)
            self.assertEqual(out2['persistent_problems'][0]['username'], 'AnuncMod')
            self.assertEqual(len(macos_sent), 0)
            self.assertEqual(len(discord_sent), 1)  # somente resumo diário
            summary_embed = discord_sent[0][1]['embeds'][0]
            self.assertIn('Resumo Diário', summary_embed['title'])

    def test_launchd_plist_builder(self) -> None:
        cfg = HealthCheckConfig(schedule_time='08:30')
        pl = build_launchd_plist(cfg)
        self.assertEqual(pl['Label'], 'com.vsphone.panel.healthcheck')
        self.assertEqual(pl['StartCalendarInterval'], {'Hour': 8, 'Minute': 30})
        self.assertIn('--run-once', pl['ProgramArguments'])


class HealthCheckHttpIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        base = Path(self._td.name)
        self.store = AccountStore(base / 'accounts.sqlite3')
        self.webhook_calls = []

        def fake_check(acc, **_kw):
            if acc['username'] == 'ContaMod':
                return {
                    'health_status': 'moderada',
                    'health_detail': 'Warn pendente',
                    'is_permanent_ban': False,
                    'roblox_user_id': 2001,
                    'meta': {},
                }
            return {
                'health_status': 'ativa',
                'health_detail': 'Ativa',
                'is_permanent_ban': False,
                'roblox_user_id': 2002,
                'meta': {},
            }

        self.hc = HealthCheckManager(
            self.store,
            config_path=base / 'healthcheck_config.json',
            check_fn=fake_check,
            discord_fn=lambda u, p: (self.webhook_calls.append((u, p)), 204)[1],
            macos_notify_fn=lambda _t, _m: None,
            sleep_fn=lambda _s: None,
            rng_fn=lambda _a, _b: 0.0,
        )
        self.srv = VSPhonePanelServer(
            ('127.0.0.1', 0),
            store=self.store,
            sync_token='token-test-health-123456',
            static_dir=ROOT / 'panel/static',
            healthcheck=self.hc,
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

    def test_healthcheck_endpoints_and_tunnel_block(self) -> None:
        acc_mod = self.store.create_account({'username': 'ContaMod', 'status': 'anunciada', 'cookies': FAKE_COOKIE})
        self.store.create_account({'username': 'ContaOk', 'status': 'pronta', 'cookies': FAKE_COOKIE})

        # PUT config
        req_cfg = urllib.request.Request(
            f'{self.base_url}/api/healthcheck/config',
            data=json.dumps({
                'schedule_time': '10:15',
                'discord_webhook_url': 'https://discord.com/api/webhooks/111/222',
                'discord_notify_daily_summary': True,
            }).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='PUT',
        )
        with urllib.request.urlopen(req_cfg, timeout=5) as resp:
            cfg_res = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(cfg_res['ok'])
        self.assertEqual(cfg_res['config']['schedule_time'], '10:15')

        # Test webhook
        req_tw = urllib.request.Request(
            f'{self.base_url}/api/healthcheck/test-webhook',
            data=b'{}',
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req_tw, timeout=5) as resp:
            tw_res = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(tw_res['ok'])
        self.assertEqual(len(self.webhook_calls), 1)

        # Run single check
        req_single = urllib.request.Request(
            f'{self.base_url}/api/healthcheck/run',
            data=json.dumps({'account_id': acc_mod['id']}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req_single, timeout=5) as resp:
            single_res = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(single_res['ok'])
        self.assertEqual(single_res['result']['health_status'], 'moderada')

        # Filter accounts by ?health=alerts
        with urllib.request.urlopen(f'{self.base_url}/api/accounts?health=alerts', timeout=5) as resp:
            filtered = json.loads(resp.read().decode('utf-8'))
        self.assertEqual([a['username'] for a in filtered['accounts']], ['ContaMod'])

        # Run sync batch
        req_batch = urllib.request.Request(
            f'{self.base_url}/api/healthcheck/run',
            data=json.dumps({'sync': True}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req_batch, timeout=5) as resp:
            batch_res = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(batch_res['ok'])
        self.assertEqual(batch_res['run']['total_checked'], 2)
        self.assertEqual(batch_res['run']['active_count'], 1)
        self.assertEqual(batch_res['run']['moderated_count'], 1)

        # Rotas de healthcheck são bloqueadas via túnel/proxy
        for path in ('/api/healthcheck/status', '/api/healthcheck/config'):
            req_blk = urllib.request.Request(
                f'{self.base_url}{path}',
                headers={'CF-Connecting-IP': '203.0.113.10'},
                method='GET',
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_blk, timeout=5)
            self.assertEqual(ctx.exception.code, 403)

        # POST em rota desconhecida fecha keep-alive sem vazar corpo para o GET seguinte (evita HTTP 501)
        import http.client
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/api/nao-existe', body=b'{}', headers={'Content-Type': 'application/json'})
            r1 = conn.getresponse()
            r1.read()
            self.assertEqual(r1.status, 404)
            self.assertEqual((r1.getheader('Connection') or '').lower(), 'close')
        finally:
            conn.close()


if __name__ == '__main__':
    unittest.main()

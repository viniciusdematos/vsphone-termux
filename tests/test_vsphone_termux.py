import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import android_local
import banana_config
import discord_webhook
import install_arceus
import login_cookie
import optimize_local
import panel_sync
import vsphone_cli
import watchdog_termux


class BananaConfigTests(unittest.TestCase):
    def test_render_exact_default_script(self) -> None:
        rendered = banana_config.render_banana_script('KEY-123-ABC')
        self.assertIn('repeat wait() until game:IsLoaded() and game.Players.LocalPlayer', rendered)
        self.assertIn('getgenv().Key = "KEY-123-ABC"', rendered)
        self.assertIn('getgenv().__BANANA_SCRIPT_ROUTE = "kaigod"', rendered)
        self.assertIn('Team = "Pirates"', rendered)
        self.assertIn('FpsCap = 25,', rendered)
        self.assertIn('BlackScreen = false,', rendered)
        self.assertIn('return loadstring(game:HttpGet("https://banana-hub.xyz/loader/banana.lua"))()', rendered)
        self.assertEqual(banana_config.extract_key_from_script(rendered), 'KEY-123-ABC')

    def test_rejects_empty_and_multiline_keys(self) -> None:
        with self.assertRaises(ValueError):
            banana_config.render_banana_script('   ')
        with self.assertRaises(ValueError):
            banana_config.render_banana_script('line1\nline2')

    def test_escapes_lua_quotes_and_masks_key(self) -> None:
        rendered = banana_config.render_banana_script('abc"def\\ghi')
        self.assertIn('getgenv().Key = "abc\\"def\\\\ghi"', rendered)
        self.assertEqual(banana_config.mask_key('ABCDEF123456'), 'ABC...456 (len=12)')

    def test_install_banana_script_writes_via_runner(self) -> None:
        written = {}

        def fake_runner(cmd: str, **_kw) -> bytes:
            # Extrai o arquivo temporário criado antes que o finally apague
            for tok in cmd.split():
                clean = tok.strip("'\"")
                if clean.endswith('.txt') and Path(clean).is_file():
                    written['content'] = Path(clean).read_text(encoding='utf-8')
            written['cmd'] = cmd
            return b''

        dst = banana_config.install_banana_script('MY-KEY-99', shell_fn=fake_runner)
        self.assertEqual(dst, banana_config.DEFAULT_SCRIPT_PATH)
        self.assertIn('getgenv().Key = "MY-KEY-99"', written['content'])
        self.assertIn('/sdcard/Arceus X/Autoexec/text.txt', written['cmd'])
        self.assertIn('/data/media/0/Arceus X/Autoexec/text.txt', written['cmd'])
        self.assertEqual(
            android_local.to_root_storage_path('/sdcard/Arceus X/Autoexec/text.txt'),
            '/data/media/0/Arceus X/Autoexec/text.txt',
        )
        self.assertEqual(
            android_local.to_root_storage_path('/storage/emulated/0/Download/a.apk'),
            '/data/media/0/Download/a.apk',
        )


class InstallArceusTests(unittest.TestCase):
    def test_extract_gofile_id(self) -> None:
        self.assertEqual(install_arceus.extract_gofile_content_id('https://gofile.io/d/G4ADIkEC'), 'G4ADIkEC')
        self.assertIsNone(install_arceus.extract_gofile_content_id('https://example.com/app.apk'))

    def test_resolve_gofile_apk_picks_best_apk(self) -> None:
        def fake_req(url: str, *, method: str = 'GET', headers=None, timeout: float = 20.0):
            if url == install_arceus.GOFILE_ACCOUNTS_API and method == 'POST':
                return {'status': 'ok', 'data': {'token': 'guest-tok-1'}}
            self.assertIn('G4ADIkEC', url)
            self.assertEqual(headers['Authorization'], 'Bearer guest-tok-1')
            return {
                'status': 'ok',
                'data': {
                    'children': {
                        '1': {'type': 'file', 'name': 'readme.txt', 'link': 'https://dl/readme.txt', 'size': 100},
                        '2': {'type': 'file', 'name': 'ArceusX_NEO.apk', 'link': 'https://dl/ArceusX_NEO.apk', 'size': 90_000_000},
                    }
                },
            }

        dl_url, fname, tok = install_arceus.resolve_gofile_apk('https://gofile.io/d/G4ADIkEC', request_fn=fake_req)
        self.assertEqual(dl_url, 'https://dl/ArceusX_NEO.apk')
        self.assertEqual(fname, 'ArceusX_NEO.apk')
        self.assertEqual(tok, 'guest-tok-1')

    def test_apk_validation_and_root_install(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / 'bad.apk'
            bad.write_bytes(b'HTML NOT A ZIP' * 20)
            ok_bad, _ = install_arceus.is_valid_apk_file(bad, min_bytes=10)
            self.assertFalse(ok_bad)

            good = Path(td) / 'arceus.apk'
            good.write_bytes(b'PK\x03\x04' + b'\x00' * 128)
            ok_good, _ = install_arceus.is_valid_apk_file(good, min_bytes=64)
            self.assertTrue(ok_good)

            calls = []
            pm_list_calls = [0]

            def fake_runner(cmd: str, **_kw) -> bytes:
                calls.append(cmd)
                if cmd.startswith('pm list packages'):
                    pm_list_calls[0] += 1
                    if pm_list_calls[0] == 1:
                        return b'package:com.termux\n'
                    return b'package:com.termux\npackage:free.noka9\n'
                if 'pm install' in cmd:
                    return b'Success\n'
                return b''

            res = install_arceus.install_apk_via_root(good, shell_fn=fake_runner, min_bytes=64)
            self.assertTrue(res['ok'])
            self.assertEqual(res['package'], 'free.noka9')

            cfg_file = Path(td) / 'monitor_termux.json'
            cfg_file.write_text((ROOT / 'monitor_termux.example.json').read_text(encoding='utf-8'), encoding='utf-8')
            install_arceus.update_config_package(cfg_file, 'com.roblox.client')
            updated = json.loads(cfg_file.read_text(encoding='utf-8'))
            self.assertEqual(updated['accounts']['main']['roblox_package'], 'com.roblox.client')

    def test_root_install_detects_custom_new_package_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / 'Noka Arceus Lite [FREE, A12+, Non-Floating] 1.apk'
            good.write_bytes(b'PK\x03\x04' + b'\x00' * 128)
            pm_list_calls = [0]

            def fake_runner(cmd: str, **_kw) -> bytes:
                if cmd.startswith('pm list packages'):
                    pm_list_calls[0] += 1
                    if pm_list_calls[0] == 1:
                        return b'package:com.termux\n'
                    return b'package:com.termux\npackage:com.custom.executor1\n'
                if 'pm install' in cmd:
                    return b'Success\n'
                return b''

            res = install_arceus.install_apk_via_root(good, shell_fn=fake_runner, min_bytes=64)
            self.assertTrue(res['ok'])
            self.assertEqual(res['package'], 'com.custom.executor1')

    def test_gofile_not_premium_returns_actionable_error(self) -> None:
        import io
        import urllib.error

        def fake_req(url: str, *, method: str = 'GET', headers=None, timeout: float = 20.0):
            if url == install_arceus.GOFILE_ACCOUNTS_API:
                return {'status': 'ok', 'data': {'token': 'guest-tok'}}
            raise urllib.error.HTTPError(
                url,
                401,
                'Unauthorized',
                hdrs=None,
                fp=io.BytesIO(b'{"status":"error-notPremium","data":{}}'),
            )

        with self.assertRaises(RuntimeError) as ctx:
            install_arceus.resolve_gofile_apk('https://gofile.io/d/G4ADIkEC', request_fn=fake_req)
        self.assertIn('error-notPremium', str(ctx.exception))
        self.assertIn('--scan-downloads', str(ctx.exception))


class LoginCookieTests(unittest.TestCase):
    def test_normalize_cookie(self) -> None:
        self.assertEqual(login_cookie.normalize_cookie(' .ROBLOSECURITY=_|WARNING:abc '), '_|WARNING:abc')
        self.assertEqual(login_cookie.normalize_cookie('"_|WARNING:xyz"'), '_|WARNING:xyz')

    def test_inject_cookie_creates_db_and_updates_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / 'monitor_termux.json'
            cfg_path.write_text((ROOT / 'monitor_termux.example.json').read_text(encoding='utf-8'), encoding='utf-8')
            copied_dbs = []

            def fake_runner(cmd: str, **_kw) -> bytes:
                if 'echo yes || echo no' in cmd:
                    return b'no\n'
                if cmd.startswith('stat -c %u:%g'):
                    return b'10055:10055\n'
                if 'cookies_tmp.db' in cmd and 'cp ' in cmd:
                    for tok in cmd.split():
                        clean = tok.strip("'\"")
                        if clean.endswith('cookies_tmp.db') and Path(clean).is_file():
                            con = sqlite3.connect(clean)
                            row = con.execute("SELECT host_key, name, value FROM cookies").fetchone()
                            con.close()
                            copied_dbs.append(row)
                return b''

            with mock.patch.object(login_cookie, '_bootstrap_webview_cookies_db', return_value=False):
                user = login_cookie.inject_cookie_into_package(
                    'free.noka9',
                    '_|WARNING:-DO-NOT-SHARE-THIS.--TESTCOOKIE1234567890',
                    user_info={'id': '999001', 'name': 'TestPirate', 'displayName': 'TestPirate'},
                    cfg_path=cfg_path,
                    shell_fn=fake_runner,
                )

            self.assertEqual(user['name'], 'TestPirate')
            self.assertEqual(len(copied_dbs), 1)
            self.assertEqual(copied_dbs[0], ('.roblox.com', '.ROBLOSECURITY', '_|WARNING:-DO-NOT-SHARE-THIS.--TESTCOOKIE1234567890'))
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            self.assertEqual(cfg['accounts']['main']['username'], 'TestPirate')
            self.assertEqual(cfg['accounts']['main']['roblox_package'], 'free.noka9')

    def test_inject_cookie_cleans_previous_account_session_and_formats_compact_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            src_db = td_path / 'existing_cookies.db'
            login_cookie._ensure_cookies_table(src_db)
            con = sqlite3.connect(str(src_db))
            try:
                cols = [r[1] for r in con.execute('PRAGMA table_info(cookies)').fetchall()]
                for host, name, val in (
                    ('.roblox.com', '.ROBLOSECURITY', '_|WARNING:OLD_COOKIE'),
                    ('.roblox.com', 'RBXEventTrackerV2', 'UserId=1111'),
                    ('assetgame.roblox.com', 'RBXSessionTracker', 'old-sess'),
                    ('.rbxcdn.com', 'cdn_old', 'x'),
                    ('.example.com', 'keep_me', 'ok'),
                ):
                    row = {
                        'creation_utc': 1, 'host_key': host, 'top_frame_site_key': '',
                        'name': name, 'value': val, 'encrypted_value': b'', 'path': '/',
                        'expires_utc': 2, 'is_secure': 1, 'is_httponly': 1,
                        'last_access_utc': 1, 'has_expires': 1, 'is_persistent': 1,
                        'priority': 1, 'samesite': -1, 'source_scheme': 2,
                        'source_port': 443, 'is_same_party': 0, 'last_update_utc': 1,
                    }
                    con.execute(
                        f"INSERT INTO cookies ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [row[c] for c in cols],
                    )
                con.commit()
            finally:
                con.close()

            src_st = td_path / 'existing_appstorage.json'
            src_st.write_text(
                json.dumps({
                    'UserId': '1111',
                    'Username': 'OldPirate',
                    'DisplayName': 'OldPirate',
                    'AccountBlob': 'stale-blob',
                    'AccountSwitcherMetadataMap': '{"1111":{}}',
                    'PreviousAccountsList': '["1111"]',
                    'WebLogin': '1',
                    'BrowserTrackerId': '999',
                    'GraphicsQualityLevel': '1',
                }),
                encoding='utf-8',
            )
            src_pf = td_path / 'existing_prefs.xml'
            src_pf.write_text(
                '<?xml version="1.0" encoding="utf-8" standalone="yes" ?>\n'
                '<map>'
                '<long name="userid_long" value="1111" />'
                '<string name="username">OldPirate</string>'
                '<string name="account_blob">stale</string>'
                '<string name="auth_token">tok</string>'
                '<string name="theme">dark</string>'
                '</map>\n',
                encoding='utf-8',
            )

            captured = {'cmds': [], 'cookies': [], 'appstorage_raw': '', 'prefs_raw': ''}

            def fake_runner(cmd: str, **_kw) -> bytes:
                captured['cmds'].append(cmd)
                if cmd.startswith('stat -c %u:%g'):
                    return b'10055:10055\n'
                if 'appStorage.json' in cmd and 'echo yes || echo no' in cmd:
                    for tok in cmd.split():
                        clean = tok.strip("'\"")
                        if clean.endswith('appstorage_tmp.json'):
                            Path(clean).write_text(src_st.read_text(encoding='utf-8'), encoding='utf-8')
                    return b'yes\n'
                if 'prefs.xml' in cmd and 'echo yes || echo no' in cmd:
                    for tok in cmd.split():
                        clean = tok.strip("'\"")
                        if clean.endswith('prefs_tmp.xml'):
                            Path(clean).write_text(src_pf.read_text(encoding='utf-8'), encoding='utf-8')
                    return b'yes\n'
                if cmd.startswith('cp ') and 'cookies_tmp.db' in cmd and '/app_webview/Default/Cookies' in cmd:
                    for tok in cmd.split():
                        clean = tok.strip("'\"")
                        if clean.endswith('cookies_tmp.db'):
                            Path(clean).write_bytes(src_db.read_bytes())
                    return b''
                if 'cookies_tmp.db' in cmd and 'rm -rf' in cmd:
                    for tok in cmd.split():
                        clean = tok.strip("'\"")
                        if clean.endswith('cookies_tmp.db') and Path(clean).is_file():
                            c2 = sqlite3.connect(clean)
                            captured['cookies'] = c2.execute(
                                'SELECT host_key, name, value FROM cookies ORDER BY host_key, name'
                            ).fetchall()
                            c2.close()
                if 'appstorage_tmp.json' in cmd and 'chown ' in cmd:
                    for tok in cmd.split():
                        clean = tok.strip("'\"")
                        if clean.endswith('appstorage_tmp.json') and Path(clean).is_file():
                            captured['appstorage_raw'] = Path(clean).read_text(encoding='utf-8')
                if 'prefs_tmp.xml' in cmd and 'chown ' in cmd:
                    for tok in cmd.split():
                        clean = tok.strip("'\"")
                        if clean.endswith('prefs_tmp.xml') and Path(clean).is_file():
                            captured['prefs_raw'] = Path(clean).read_text(encoding='utf-8')
                return b''

            with mock.patch.object(login_cookie, '_bootstrap_webview_cookies_db', return_value=True):
                login_cookie.inject_cookie_into_package(
                    'free.noka9',
                    '_|WARNING:-NEW_COOKIE_99999999999999999999',
                    user_info={'id': '2222', 'name': 'NewPirate', 'displayName': 'NewPirate'},
                    cfg_path=None,
                    shell_fn=fake_runner,
                )

            self.assertEqual(
                captured['cookies'],
                [
                    ('.example.com', 'keep_me', 'ok'),
                    ('.roblox.com', '.ROBLOSECURITY', '_|WARNING:-NEW_COOKIE_99999999999999999999'),
                ],
            )
            self.assertIn('"Username":"NewPirate"', captured['appstorage_raw'])
            st_out = json.loads(captured['appstorage_raw'])
            self.assertEqual(st_out['UserId'], '2222')
            self.assertEqual(st_out['GraphicsQualityLevel'], '1')
            for stale in ('AccountBlob', 'AccountSwitcherMetadataMap', 'PreviousAccountsList', 'WebLogin', 'BrowserTrackerId'):
                self.assertNotIn(stale, st_out)

            self.assertIn('<string name="username">NewPirate</string>', captured['prefs_raw'])
            self.assertIn('<string name="theme">dark</string>', captured['prefs_raw'])
            self.assertNotIn('account_blob', captured['prefs_raw'])
            self.assertNotIn('auth_token', captured['prefs_raw'])
            self.assertGreaterEqual(len(captured['prefs_raw'].splitlines()), 5)

            joined_cmds = '\n'.join(captured['cmds'])
            self.assertIn('Local Storage', joined_cmds)
            self.assertIn('Session Storage', joined_cmds)
            self.assertIn('ContentProvider_*', joined_cmds)


class OptimizeAndAndroidLocalTests(unittest.TestCase):
    def test_detect_installed_roblox_packages_priority(self) -> None:
        out = b'package:com.termux\npackage:free.noka11\npackage:com.roblox.client\npackage:free.noka9\n'
        pkgs = android_local.detect_installed_roblox_packages(shell_fn=lambda cmd, **_kw: out)
        self.assertEqual(pkgs, ['free.noka9', 'com.roblox.client', 'free.noka11'])

    def test_probe_shell_includes_dumpsys_meminfo_fallback_and_root_storage(self) -> None:
        script = android_local._build_probe_shell(
            'free.noka9',
            '/sdcard/Arceus X/Autoexec',
            '/sdcard/Arceus X/Workspace',
            username='Shodank7752',
        )
        self.assertIn('dumpsys meminfo -s', script)
        self.assertIn('/data/media/0/Arceus X/Autoexec', script)
        self.assertIn('/data/media/0/Arceus X/Workspace', script)
        self.assertIn('watchdog_telemetry_shodank7752.json', script)
        self.assertIn('watchdog_telemetry.json', script)

    def test_relaunch_does_not_unlink_workspace_telemetry_under_fuse(self) -> None:
        cmds = []

        def fake_runner(cmd: str, **_kw) -> bytes:
            cmds.append(cmd)
            return b''

        android_local.relaunch_blox_fruits(
            {
                'roblox_package': 'free.noka9',
                'username': 'Shodank7752',
                'blox_fruits_url': android_local.DEFAULT_BLOX_FRUITS_URL,
                'window_mode': 'fullscreen',
            },
            stop_wait_seconds=0.0,
            splash_wait_seconds=0.0,
            shell_fn=fake_runner,
            sleep_fn=lambda _s: None,
        )
        joined = '\n'.join(cmds)
        self.assertNotIn('watchdog_telemetry_', joined)
        self.assertIn('ContentProvider_*', joined)

    def test_apply_optimizations_deploys_lua_and_debloats(self) -> None:
        cmds = []

        def fake_runner(cmd: str, **_kw) -> bytes:
            cmds.append(cmd)
            if 'ro.build.version.sdk' in cmd:
                return b'31\n'
            if 'dumpsys package' in cmd:
                return b''
            if 'pm disable-user' in cmd:
                return b'OK:com.android.vending\nOK:com.google.android.gms\n'
            if 'memory.limit_in_bytes' in cmd:
                return b'LIMIT=3435134976 RSS=500000000 SWAP=100000000\n'
            return b''

        res = optimize_local.apply_optimizations(
            roblox_package='free.noka9',
            lua_dir=ROOT / 'lua',
            shell_fn=fake_runner,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['sdk_int'], 31)
        self.assertEqual(res['debloated_packages'], 2)
        self.assertIn('watchdog_telemetry.lua', res['deployed'])
        self.assertIn('00_lite_optimizer.lua', res['deployed'])
        self.assertIn('/data/local/tmp/ClientAppSettings.json', res['deployed'])
        self.assertIn('ClientAppSettings.json->free.noka9', res['deployed'])
        self.assertEqual(len(res['disabled_components']), len(optimize_local.ROBLOX_ISOLATE_COMPONENTS))
        joined = '\n'.join(cmds)
        self.assertIn('com.google.android.gms', joined)
        self.assertIn('com.android.providers.contacts', joined)
        self.assertIn('max_cached_processes 4', joined)


class WatchdogAndPanelSyncTests(unittest.TestCase):
    def test_panel_sync_request_mac_handoff_requests_automatic_challenge(self) -> None:
        captured = []

        def fake_http_json(url: str, *, token: str, method: str = 'GET', payload=None, timeout: float = 15.0):
            captured.append((method, url, payload))
            if method == 'POST':
                return 202, {'ok': True, 'job': {'job_id': 'job123', 'status': 'queued'}}
            return 200, {'ok': True, 'job': {'job_id': 'job123', 'status': 'completed'}}

        with mock.patch.object(panel_sync, '_http_json', side_effect=fake_http_json):
            res = panel_sync.request_mac_handoff(
                'http://100.124.105.40:8787',
                'tok-secret',
                username='TestPirate',
                alias='main',
                vm_label='VSPHONE_01',
                blox_fruits_url=android_local.DEFAULT_BLOX_FRUITS_URL,
                reason='challenge_detected',
                sleep_fn=lambda _s: None,
            )

        self.assertEqual(res['status'], 'completed')
        self.assertEqual(captured[0][0], 'POST')
        self.assertFalse(captured[0][2]['manual_challenge'])

    def test_watchdog_challenge_without_mac_reports_manual_required(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / 'monitor_termux.json'
            cfg = json.loads((ROOT / 'monitor_termux.example.json').read_text(encoding='utf-8'))
            cfg['panel_sync']['enabled'] = False
            cfg['challenge']['use_mac'] = False
            cfg['accounts']['main']['username'] = 'TestPirate'
            cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

            runner = watchdog_termux.TermuxWatchdogRunner(cfg_path, dry_run=False, verbose=False)
            try:
                watcher = runner.watchers['main']
                probe = android_local.AndroidProbeResult(
                    device_epoch=1700000100,
                    pid=4242,
                    rss_kb=400000,
                    process_start_epoch=1700000000,
                    in_foreground=True,
                    autoexec_present=True,
                    telemetry_mtime=None,
                    telemetry=None,
                    log_name='test_20261211T100000Z_Player_1_last.log',
                    log_mtime=1700000100,
                    log_state=android_local.AndroidLogState(
                        challenge_active=True,
                        challenge_displayed=True,
                        challenge_first_epoch=1700000090.0,
                        challenge_last_epoch=1700000095.0,
                    ),
                )
                out = runner._handle_local_challenge('main', runner.accounts['main'], watcher, probe, 'challenge_detected')
                self.assertEqual(out['mode'], 'manual_required')
            finally:
                runner.notifier.stop()
                runner.panel_sync.stop()

    def test_watchdog_log_parser_fast_kick_and_min_epoch(self) -> None:
        lines = [
            '2026-12-11T02:00:00.000Z,0.0 [FLog::WebView] Sending command: {"params":{"feature":"challengeDisplayed"}} to WebViewService',
            '2026-12-11T02:05:00.000Z,0.0 [FLog::Output] ! Joining game \'aaaa-bbbb\' place 2753915549 at 1.2.3.4',
            '2026-12-11T02:06:00.000Z,0.0 Warning: [Chuoi Hub] Script updated. Please execute the latest version.',
        ]
        min_ep = android_local.parse_log_epoch(lines[1])
        st = android_local.parse_android_player_log(lines, min_epoch=min_ep)
        self.assertFalse(st.challenge_active)
        self.assertTrue(st.disconnected)
        self.assertEqual(st.disconnect_reason, 'chuoi_hub_script_updated')

    def test_no_android_press_hold_dependency(self) -> None:
        self.assertFalse((ROOT / 'android_press_hold.py').exists())
        src = (ROOT / 'watchdog_termux.py').read_text(encoding='utf-8')
        self.assertNotIn('android_press_hold', src)

    def test_example_json_and_client_app_settings_valid(self) -> None:
        cfg = json.loads((ROOT / 'monitor_termux.example.json').read_text(encoding='utf-8'))
        self.assertEqual(cfg['default_account'], 'main')
        self.assertEqual(cfg['arceus']['gofile_url'], 'https://gofile.io/d/G4ADIkEC')
        cas = json.loads((ROOT / 'lua/ClientAppSettings.json').read_text(encoding='utf-8'))
        self.assertNotIn('FLogGraphics', cas)
        self.assertNotIn('DFLogMimalloc', cas)
        self.assertEqual(cas['FFlagDebugGraphicsPreferNoGraphics'], 'True')

    def test_vsphone_cli_ensure_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / 'monitor_termux.json'
            cfg = vsphone_cli.ensure_config_exists(target)
            self.assertTrue(target.is_file())
            self.assertIn('main', cfg['accounts'])

    def test_vsphone_cli_normalize_and_set_panel_url(self) -> None:
        self.assertEqual(
            vsphone_cli.normalize_panel_sync_url('https://abc-123.trycloudflare.com'),
            'https://abc-123.trycloudflare.com/api/telemetry/sync',
        )
        self.assertEqual(
            vsphone_cli.normalize_panel_sync_url('https://abc-123.trycloudflare.com/'),
            'https://abc-123.trycloudflare.com/api/telemetry/sync',
        )
        self.assertEqual(
            vsphone_cli.normalize_panel_sync_url('https://abc-123.trycloudflare.com/api/telemetry/sync'),
            'https://abc-123.trycloudflare.com/api/telemetry/sync',
        )
        self.assertEqual(
            vsphone_cli.normalize_panel_sync_url('abc-123.trycloudflare.com'),
            'https://abc-123.trycloudflare.com/api/telemetry/sync',
        )

        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / 'monitor_termux.json'
            rc = vsphone_cli.main(['--config', str(target), 'set-panel-url', 'https://meu-tunel.trycloudflare.com'])
            self.assertEqual(rc, 0)
            cfg = json.loads(target.read_text(encoding='utf-8'))
            self.assertTrue(cfg['panel_sync']['enabled'])
            self.assertEqual(cfg['panel_sync']['url'], 'https://meu-tunel.trycloudflare.com/api/telemetry/sync')
            self.assertTrue(cfg['challenge']['use_mac'])

    def test_vsphone_cli_passthrough_subcommand_flags(self) -> None:
        with mock.patch.object(vsphone_cli.login_cookie, 'main', return_value=0) as m_login:
            rc = vsphone_cli.main(['--config', '/tmp/c.json', 'login', '--from-panel', '--username', 'Shodank7752'])
            self.assertEqual(rc, 0)
            m_login.assert_called_once_with(['--config', '/tmp/c.json', '--from-panel', '--username', 'Shodank7752'])
        with mock.patch.object(vsphone_cli.banana_config, 'main', return_value=0) as m_key:
            rc = vsphone_cli.main(['set-key', '--show'])
            self.assertEqual(rc, 0)
            m_key.assert_called_once_with(['--show'])

    def test_setup_zero_prompts_with_flags_and_auto_apk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / 'monitor_termux.json'
            fake_apk = Path(td) / 'ArceusX.apk'
            fake_apk.write_bytes(b'PK\x03\x04' + b'\x00' * 128)

            def fake_pull(path: Path, username: str = ''):
                data = json.loads(path.read_text(encoding='utf-8'))
                data['panel_sync']['vm_label'] = 'VSPHONE_03'
                path.write_text(json.dumps(data), encoding='utf-8')
                return {'username': 'PirataAuto', 'cookies': '_|WARNING:abc', 'vm_label': 'VSPHONE_03'}

            def fake_inject(pkg: str, cookie: str, cfg_path: Path = None):
                data = json.loads(cfg_path.read_text(encoding='utf-8'))
                data['accounts']['main']['username'] = 'PirataAuto'
                data['accounts']['main']['roblox_package'] = pkg
                cfg_path.write_text(json.dumps(data), encoding='utf-8')
                return {'id': '123', 'name': 'PirataAuto'}

            def fail_prompt(*_a, **_kw):
                raise AssertionError('setup não deveria pedir nenhum input interativo neste cenário')

            with mock.patch.object(vsphone_cli.android_local, 'check_root_access', return_value=True), \
                 mock.patch.object(vsphone_cli.android_local, 'detect_installed_roblox_packages', return_value=[]), \
                 mock.patch.object(vsphone_cli.install_arceus, 'find_local_download_apk', return_value=fake_apk), \
                 mock.patch.object(vsphone_cli.install_arceus, 'install_arceus', return_value={'ok': True, 'package': 'free.noka9'}) as m_inst, \
                 mock.patch.object(vsphone_cli.login_cookie, 'pull_cookie_using_config', side_effect=fake_pull), \
                 mock.patch.object(vsphone_cli.login_cookie, 'inject_cookie_into_package', side_effect=fake_inject), \
                 mock.patch.object(vsphone_cli.banana_config, 'read_installed_key', return_value=None), \
                 mock.patch.object(vsphone_cli.banana_config, 'install_banana_script', return_value='/sdcard/Arceus X/Autoexec/text.txt') as m_bkey, \
                 mock.patch.object(vsphone_cli.optimize_local, 'apply_optimizations', return_value={'deployed': ['a'], 'disabled_components': ['b'], 'debloated_packages': 1, 'memcg': 'ok'}) as m_opt, \
                 mock.patch.object(vsphone_cli, 'cmd_start', return_value=0) as m_start, \
                 mock.patch('builtins.input', side_effect=fail_prompt), \
                 mock.patch.object(vsphone_cli.getpass, 'getpass', side_effect=fail_prompt):
                rc = vsphone_cli.main([
                    '--config', str(cfg_path),
                    'setup',
                    '--panel-url', 'https://demo-tunel.trycloudflare.com',
                    '--token', 'tok-super-secret',
                    '--key', 'BANANA-KEY-03',
                ])

            self.assertEqual(rc, 0)
            m_inst.assert_called_once()
            m_bkey.assert_called_once_with('BANANA-KEY-03')
            m_opt.assert_called_once()
            m_start.assert_called_once()
            saved = json.loads(cfg_path.read_text(encoding='utf-8'))
            self.assertEqual(saved['panel_sync']['vm_label'], 'VSPHONE_03')
            self.assertEqual(saved['panel_sync']['url'], 'https://demo-tunel.trycloudflare.com/api/telemetry/sync')
            self.assertEqual(saved['accounts']['main']['username'], 'PirataAuto')
            self.assertEqual((Path(td) / 'data/sync_token.txt').read_text(encoding='utf-8').strip(), 'tok-super-secret')

    def test_setup_asks_only_banana_key_when_panel_auto_detected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / 'monitor_termux.json'
            tok_path = Path(td) / 'data/sync_token.txt'
            tok_path.parent.mkdir(parents=True, exist_ok=True)
            tok_path.write_text('saved-tok\n', encoding='utf-8')

            def fake_pull(path: Path, username: str = ''):
                data = json.loads(path.read_text(encoding='utf-8'))
                data['panel_sync']['vm_label'] = 'VSPHONE_01'
                path.write_text(json.dumps(data), encoding='utf-8')
                return {'username': 'PirataUm', 'cookies': '_|WARNING:xyz', 'vm_label': 'VSPHONE_01'}

            def fake_inject(pkg: str, cookie: str, cfg_path: Path = None):
                data = json.loads(cfg_path.read_text(encoding='utf-8'))
                data['accounts']['main']['username'] = 'PirataUm'
                cfg_path.write_text(json.dumps(data), encoding='utf-8')
                return {'id': '1', 'name': 'PirataUm'}

            with mock.patch.object(vsphone_cli.android_local, 'check_root_access', return_value=True), \
                 mock.patch.object(vsphone_cli, '_probe_panel_connection', return_value=(True, True, 'HTTP 200')), \
                 mock.patch.object(vsphone_cli.android_local, 'detect_installed_roblox_packages', return_value=['free.noka9']), \
                 mock.patch.object(vsphone_cli.install_arceus, 'find_local_download_apk', return_value=None), \
                 mock.patch.object(vsphone_cli.login_cookie, 'pull_cookie_using_config', side_effect=fake_pull), \
                 mock.patch.object(vsphone_cli.login_cookie, 'inject_cookie_into_package', side_effect=fake_inject), \
                 mock.patch.object(vsphone_cli.banana_config, 'read_installed_key', return_value=None), \
                 mock.patch.object(vsphone_cli.banana_config, 'install_banana_script', return_value='/sdcard/Arceus X/Autoexec/text.txt') as m_bkey, \
                 mock.patch.object(vsphone_cli.optimize_local, 'apply_optimizations', return_value={'deployed': [], 'disabled_components': [], 'debloated_packages': 0, 'memcg': 'ok'}), \
                 mock.patch.object(vsphone_cli, 'cmd_start', return_value=0), \
                 mock.patch('builtins.input', side_effect=AssertionError('input() não deveria ser chamado')), \
                 mock.patch.object(vsphone_cli.getpass, 'getpass', return_value='ONLY-PROMPT-KEY') as m_getpass:
                rc = vsphone_cli.main(['--config', str(cfg_path), 'setup'])

            self.assertEqual(rc, 0)
            self.assertEqual(m_getpass.call_count, 1)
            m_bkey.assert_called_once_with('ONLY-PROMPT-KEY')

    def test_setup_local_vm_label_fallback_and_set_webhook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / 'monitor_termux.json'

            with mock.patch.object(vsphone_cli.android_local, 'check_root_access', return_value=True), \
                 mock.patch.object(vsphone_cli.android_local, 'detect_installed_roblox_packages', return_value=['free.noka9']), \
                 mock.patch.object(vsphone_cli.install_arceus, 'find_local_download_apk', return_value=None), \
                 mock.patch.object(vsphone_cli.login_cookie, 'inject_cookie_into_package', return_value={'id': '2', 'name': 'OfflineAcc'}), \
                 mock.patch.object(vsphone_cli, 'detect_local_vm_label', return_value='VSPHONE_A1B2C3'), \
                 mock.patch.object(vsphone_cli.banana_config, 'read_installed_key', return_value='EXISTING-KEY'), \
                 mock.patch.object(vsphone_cli.optimize_local, 'apply_optimizations', return_value={'deployed': [], 'disabled_components': [], 'debloated_packages': 0, 'memcg': 'ok'}), \
                 mock.patch('builtins.input', side_effect=AssertionError('input() não deveria ser chamado')), \
                 mock.patch.object(vsphone_cli.getpass, 'getpass', side_effect=AssertionError('getpass() não deveria ser chamado')):
                rc = vsphone_cli.main([
                    '--config', str(cfg_path),
                    'setup',
                    '--panel-url', 'off',
                    '--cookie', '_|WARNING:localcookie',
                    '--no-start',
                ])
            self.assertEqual(rc, 0)
            saved = json.loads(cfg_path.read_text(encoding='utf-8'))
            self.assertEqual(saved['panel_sync']['vm_label'], 'VSPHONE_A1B2C3')
            self.assertFalse(saved['panel_sync']['enabled'])

            # Testa vsphone set-webhook ativando e desativando
            rc_wh = vsphone_cli.main(['--config', str(cfg_path), 'set-webhook', 'https://discord.com/api/webhooks/1/abc'])
            self.assertEqual(rc_wh, 0)
            saved = json.loads(cfg_path.read_text(encoding='utf-8'))
            self.assertTrue(saved['webhook']['enabled'])
            self.assertEqual((Path(td) / 'data/webhook_url.txt').read_text(encoding='utf-8').strip(), 'https://discord.com/api/webhooks/1/abc')

            rc_off = vsphone_cli.main(['--config', str(cfg_path), 'set-webhook', 'off'])
            self.assertEqual(rc_off, 0)
            saved = json.loads(cfg_path.read_text(encoding='utf-8'))
            self.assertFalse(saved['webhook']['enabled'])

    def test_gc_cache_magnet_is_mythical_and_does_not_drop_fruits(self) -> None:
        raw_snap = {
            'ts': 1797173215,
            'username': 'Shodank7752',
            'user_id': 10369574836,
            'place_id': '7449423635',
            'data': {'Level': 2603, 'Race': 'Human', 'Beli': 11143954, 'Fragments': 8529},
            'inventory_ok': True,
            'inventory_source': 'gc_cache',
            'inventory': {
                'fruits': {
                    'Magnet Fruit': {'count': 1, 'value': 6000000},
                    'Magnet-Magnet': {'count': 1, 'value': 6000000},
                    'Spirit Fruit': {'count': 1, 'value': 3400000},
                    'Spirit-Spirit': {'count': 1, 'value': 3400000},
                    'Dough Fruit': {'count': 1, 'value': 2800000},
                    'Dough-Dough': {'count': 1, 'value': 2800000},
                    'Arcsteel Magnet': {'count': 1, 'value': 6000000},
                    'Phoenix Fruit': {'count': 1, 'value': 1800000},
                },
                'swords': {},
                'guns': {},
                'wear': {},
                'materials': {},
                'other': {},
            },
            'tools': {},
        }
        snap = watchdog_termux.extract_progress_snapshot(raw_snap)
        self.assertIsNotNone(snap)
        assert snap is not None

        payload = panel_sync.extract_account_telemetry(snap, alias='main', vm_label='1', watchdog_state='farming')
        self.assertEqual(sorted(payload['mythical_fruits'].keys()), ['Dough', 'Magnet', 'Spirit'])
        self.assertNotIn('Arcsteel Magnet', payload['mythical_fruits'])
        self.assertIn('Phoenix', payload['legendary_items'])

        # Snapshot repetido com Magnet não pode zerar frutas nem gerar delta falso a cada tick
        adv = watchdog_termux._advance_snapshot(snap, snap)
        self.assertIn('Magnet Fruit', adv.inventory['fruits'])
        self.assertEqual(watchdog_termux.diff_progress(adv, snap), [])

        # Dump de catálogo estático com Meme-Meme continua sendo descartado sem gerar delta falso
        polluted_raw = dict(raw_snap)
        polluted_raw['inventory'] = dict(raw_snap['inventory'])
        polluted_raw['inventory']['fruits'] = dict(raw_snap['inventory']['fruits'])
        polluted_raw['inventory']['fruits']['Meme-Meme'] = {'count': 1, 'value': 9999999}
        polluted_snap = watchdog_termux.extract_progress_snapshot(polluted_raw)
        assert polluted_snap is not None
        polluted_payload = panel_sync.extract_account_telemetry(polluted_snap, alias='main', vm_label='1')
        self.assertEqual(polluted_payload['mythical_fruits'], {})
        empty_prev = watchdog_termux._advance_snapshot(polluted_snap, polluted_snap)
        self.assertEqual(empty_prev.inventory['fruits'], {})
        self.assertEqual(watchdog_termux.diff_progress(empty_prev, polluted_snap), [])

    def test_watchdog_pauses_on_mac_cookie_expired_and_recovers_on_new_cookie(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / 'monitor_termux.json'
            cfg = json.loads((ROOT / 'monitor_termux.example.json').read_text(encoding='utf-8'))
            cfg['panel_sync']['enabled'] = True
            cfg['panel_sync']['url'] = 'http://127.0.0.1:8788/api/telemetry/sync'
            cfg['panel_sync']['token'] = 'tok-secret'
            cfg['challenge']['use_mac'] = True
            cfg['accounts']['main']['username'] = 'Kaieiras204'
            cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

            def fake_mac_solve(*_args, **_kwargs):
                return {
                    'status': 'failed',
                    'job_id': 'job-expired',
                    'error_code': 'cookie_invalid_or_expired',
                    'error': 'Cookie inválido para "Kaieiras204" (cookie_invalid_or_expired)',
                }

            runner = watchdog_termux.TermuxWatchdogRunner(
                cfg_path,
                dry_run=False,
                verbose=False,
                root=Path(td),
                mac_solve_fn=fake_mac_solve,
                cookie_verify_fn=lambda ck: ('valid', 'Kaieiras204') if ck and 'FRESH' in ck else ('invalid', 'HTTP 401'),
            )
            try:
                watcher = runner.watchers['main']
                probe = android_local.AndroidProbeResult(
                    device_epoch=1700000100,
                    pid=4242,
                    rss_kb=400000,
                    process_start_epoch=1700000000,
                    in_foreground=True,
                    autoexec_present=True,
                    telemetry_mtime=None,
                    telemetry=None,
                    log_name='test_20261214T160000Z_Player_1_last.log',
                    log_mtime=1700000100,
                    log_state=android_local.AndroidLogState(
                        challenge_active=True,
                        challenge_displayed=True,
                        challenge_first_epoch=1700000090.0,
                        challenge_last_epoch=1700000095.0,
                    ),
                )
                with mock.patch.object(android_local, 'extract_roblox_cookie', return_value='_|WARNING:DEAD_COOKIE_1234567890'), \
                     mock.patch.object(android_local, 'relaunch_blox_fruits') as m_relaunch:
                    out = runner._handle_local_challenge('main', runner.accounts['main'], watcher, probe, 'challenge_detected')
                    self.assertEqual(out['mode'], 'auth_expired')
                    self.assertEqual(out['action'], watchdog_termux.ACTION_NONE)
                    m_relaunch.assert_not_called()
                    self.assertTrue(watcher.auth_invalid)

                    # Mesmo com processo fechado (usuário fazendo login manual), não dispara restart
                    missing_probe = android_local.AndroidProbeResult(
                        device_epoch=1700000120,
                        pid=None,
                        rss_kb=None,
                        process_start_epoch=None,
                        in_foreground=False,
                        autoexec_present=True,
                        telemetry_mtime=None,
                        telemetry=None,
                        log_name=None,
                        log_mtime=None,
                        log_state=android_local.AndroidLogState(),
                    )
                    dec = watcher.evaluate(missing_probe, 200.0)
                    self.assertEqual(dec.action, watchdog_termux.ACTION_NONE)
                    self.assertEqual(dec.state, 'auth_expired')

                # Quando um novo cookie válido aparece no WebView, o watchdog sai da pausa automaticamente
                runner._last_auth_recheck_mono['main'] = 0.0
                with mock.patch.object(android_local, 'extract_roblox_cookie', return_value='_|WARNING:FRESH_COOKIE_9999999999'):
                    runner._maybe_recover_auth_from_cookie('main', runner.accounts['main'], watcher, 300.0)
                self.assertFalse(watcher.auth_invalid)
            finally:
                runner.notifier.stop()
                runner.panel_sync.stop()

    def test_watchdog_pauses_on_error_524_with_dead_cookie_without_relaunch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / 'monitor_termux.json'
            cfg = json.loads((ROOT / 'monitor_termux.example.json').read_text(encoding='utf-8'))
            cfg['panel_sync']['enabled'] = False
            cfg['challenge']['use_mac'] = False
            cfg['accounts']['main']['username'] = 'Kaieiras204'
            cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

            probe_524 = android_local.AndroidProbeResult(
                device_epoch=1700000100,
                pid=5151,
                rss_kb=350000,
                process_start_epoch=1700000000,
                in_foreground=True,
                autoexec_present=True,
                telemetry_mtime=None,
                telemetry=None,
                log_name='test_20261214T160000Z_Player_1_last.log',
                log_mtime=1700000100,
                log_state=android_local.AndroidLogState(
                    in_game=False,
                    disconnected=True,
                    disconnect_reason='join_error_524',
                    disconnect_epoch=1700000098.0,
                    error_prompt_seen=True,
                ),
            )

            runner = watchdog_termux.TermuxWatchdogRunner(
                cfg_path,
                dry_run=False,
                verbose=False,
                root=Path(td),
                cookie_verify_fn=lambda _ck: ('invalid', 'HTTP 401 (code=9002: User is not authenticated)'),
            )
            try:
                with mock.patch.object(android_local, 'probe_local_instance', return_value=probe_524), \
                     mock.patch.object(android_local, 'extract_roblox_cookie', return_value='_|WARNING:DEAD_524_COOKIE'), \
                     mock.patch.object(android_local, 'relaunch_blox_fruits') as m_relaunch:
                    summary = runner.run_once()
                    m_relaunch.assert_not_called()
                    self.assertEqual(summary['main']['state'], 'auth_expired')
                    self.assertTrue(runner.watchers['main'].auth_invalid)
            finally:
                runner.notifier.stop()
                runner.panel_sync.stop()

            # Se o cookie estiver válido (erro 524 transitório), o restart normal continua acontecendo
            runner_ok = watchdog_termux.TermuxWatchdogRunner(
                cfg_path,
                dry_run=False,
                verbose=False,
                root=Path(td),
                cookie_verify_fn=lambda _ck: ('valid', 'Kaieiras204'),
            )
            try:
                with mock.patch.object(android_local, 'probe_local_instance', return_value=probe_524), \
                     mock.patch.object(android_local, 'extract_roblox_cookie', return_value='_|WARNING:VALID_COOKIE'), \
                     mock.patch.object(android_local, 'relaunch_blox_fruits', return_value={'launch_epoch': 1700000105}) as m_relaunch:
                    summary = runner_ok.run_once()
                    m_relaunch.assert_called_once()
                    self.assertEqual(summary['main']['action'], watchdog_termux.ACTION_RESTART_ANDROID)
                    self.assertFalse(runner_ok.watchers['main'].auth_invalid)
            finally:
                runner_ok.notifier.stop()
                runner_ok.panel_sync.stop()

    def test_watchdog_syncs_username_on_mac_cookie_mismatch_without_relaunch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / 'monitor_termux.json'
            cfg = json.loads((ROOT / 'monitor_termux.example.json').read_text(encoding='utf-8'))
            cfg['panel_sync']['enabled'] = True
            cfg['panel_sync']['url'] = 'http://127.0.0.1:8788/api/telemetry/sync'
            cfg['panel_sync']['token'] = 'tok-secret'
            cfg['challenge']['use_mac'] = True
            cfg['accounts']['main']['username'] = 'Shodank7752'
            cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

            def fake_mac_mismatch(*_args, **_kwargs):
                return {
                    'status': 'failed',
                    'job_id': 'job-mm',
                    'error_code': 'cookie_username_mismatch',
                    'error': 'Cookie pertence a "Kaieiras204", mas a conta espera "Shodank7752"',
                }

            runner = watchdog_termux.TermuxWatchdogRunner(
                cfg_path,
                dry_run=False,
                verbose=False,
                root=Path(td),
                mac_solve_fn=fake_mac_mismatch,
            )
            try:
                watcher = runner.watchers['main']
                probe = android_local.AndroidProbeResult(
                    device_epoch=1700000100,
                    pid=4242,
                    rss_kb=400000,
                    process_start_epoch=1700000000,
                    in_foreground=True,
                    autoexec_present=True,
                    telemetry_mtime=None,
                    telemetry=None,
                    log_name='test_20261214T160000Z_Player_1_last.log',
                    log_mtime=1700000100,
                    log_state=android_local.AndroidLogState(challenge_active=True),
                )
                with mock.patch.object(android_local, 'extract_roblox_cookie', return_value='_|WARNING:KAIEIRAS_COOKIE'), \
                     mock.patch.object(android_local, 'relaunch_blox_fruits') as m_relaunch:
                    out = runner._handle_local_challenge('main', runner.accounts['main'], watcher, probe, 'challenge_detected')
                    self.assertEqual(out['mode'], 'username_synced')
                    m_relaunch.assert_not_called()
                    self.assertEqual(runner.accounts['main']['username'], 'Kaieiras204')
                    self.assertFalse(watcher.auth_invalid)
            finally:
                runner.notifier.stop()
                runner.panel_sync.stop()

    def test_watchdog_auto_rotates_to_estoque_on_2800_and_godhuman(self) -> None:
        from panel.server import VSPhonePanelServer
        from panel.store import AccountStore

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = AccountStore(base / 'accounts.sqlite3')
            token = 'tok-rotate-e2e'
            store.create_account({
                'username': 'DoneClone',
                'status': 'upando',
                'vm_label': 'VSPHONE_01',
                'cookies': '_|WARNING:DONE_COOKIE',
                'level': 2795,
            })
            store.create_account({
                'username': 'NextClone',
                'status': 'estoque',
                'cookies': '_|WARNING:NEXT_COOKIE',
            })

            srv = VSPhonePanelServer(('127.0.0.1', 0), store=store, sync_token=token, static_dir=ROOT / 'panel/static', quiet=True)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                cfg_path = base / 'monitor_termux.json'
                cfg = json.loads((ROOT / 'monitor_termux.example.json').read_text(encoding='utf-8'))
                cfg['panel_sync']['enabled'] = True
                cfg['panel_sync']['url'] = f'http://127.0.0.1:{port}/api/telemetry/sync'
                cfg['panel_sync']['token'] = token
                cfg['panel_sync']['vm_label'] = 'VSPHONE_01'
                cfg['accounts']['main']['username'] = 'DoneClone'
                cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

                injected_calls = []
                relaunch_calls = []

                def fake_inject(pkg, cookie, **kw):
                    injected_calls.append((pkg, cookie, kw))
                    return {'id': '999', 'name': 'NextClone', 'displayName': 'NextClone'}

                def fake_relaunch(acfg, **_kw):
                    relaunch_calls.append(dict(acfg))
                    return {'launch_epoch': 1700000200, 'package': acfg['roblox_package']}

                probe_2800 = android_local.AndroidProbeResult(
                    device_epoch=1700000100,
                    pid=7777,
                    rss_kb=350000,
                    process_start_epoch=1700000000,
                    in_foreground=True,
                    autoexec_present=True,
                    telemetry_mtime=1700000099,
                    telemetry={
                        'username': 'DoneClone',
                        'ts': 1700000099,
                        'place_id': '7449423635',
                        'job_id': 'job-done',
                        'data': {'Level': 2800, 'Exp': 0, 'Beli': 5000000, 'Fragments': 12000, 'Race': 'Human'},
                        'tools': {
                            'Godhuman': {'tooltip': 'Melee', 'values': {'Level': 600}},
                        },
                    },
                    log_name='test_20261214T160000Z_Player_1_last.log',
                    log_mtime=1700000099,
                    log_state=android_local.AndroidLogState(in_game=True, active_place_id='7449423635', active_job_id='job-done'),
                )

                runner = watchdog_termux.TermuxWatchdogRunner(
                    cfg_path,
                    dry_run=False,
                    verbose=False,
                    root=base,
                    inject_cookie_fn=fake_inject,
                    relaunch_fn=fake_relaunch,
                    stop_pkg_fn=lambda _p: None,
                )
                try:
                    with mock.patch.object(android_local, 'probe_local_instance', return_value=probe_2800):
                        summary = runner.run_once()
                    self.assertEqual(summary['main']['state'], 'rotated')
                    self.assertEqual(summary['main']['old_username'], 'DoneClone')
                    self.assertEqual(summary['main']['new_username'], 'NextClone')
                    self.assertEqual(len(injected_calls), 1)
                    self.assertEqual(injected_calls[0][1], '_|WARNING:NEXT_COOKIE')
                    self.assertEqual(len(relaunch_calls), 1)
                    self.assertEqual(relaunch_calls[0]['username'], 'NextClone')
                    self.assertEqual(runner.accounts['main']['username'], 'NextClone')

                    saved_cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
                    self.assertEqual(saved_cfg['accounts']['main']['username'], 'NextClone')
                    self.assertEqual(store.get_by_username('DoneClone')['status'], 'pronta')
                    next_db = store.get_by_username('NextClone')
                    self.assertEqual(next_db['status'], 'upando')
                    self.assertEqual(next_db['vm_label'], 'VSPHONE_01')
                finally:
                    runner.notifier.stop()
                    runner.panel_sync.stop()
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2.0)

    def test_watchdog_waits_when_stock_empty_and_resumes_when_account_added(self) -> None:
        from panel.server import VSPhonePanelServer
        from panel.store import AccountStore

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = AccountStore(base / 'accounts.sqlite3')
            token = 'tok-wait-stock'
            store.create_account({
                'username': 'DoneOnly',
                'status': 'upando',
                'vm_label': 'VSPHONE_01',
                'cookies': '_|WARNING:DONE_ONLY',
            })

            srv = VSPhonePanelServer(('127.0.0.1', 0), store=store, sync_token=token, static_dir=ROOT / 'panel/static', quiet=True)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                cfg_path = base / 'monitor_termux.json'
                cfg = json.loads((ROOT / 'monitor_termux.example.json').read_text(encoding='utf-8'))
                cfg['panel_sync']['enabled'] = True
                cfg['panel_sync']['url'] = f'http://127.0.0.1:{port}/api/telemetry/sync'
                cfg['panel_sync']['token'] = token
                cfg['panel_sync']['vm_label'] = 'VSPHONE_01'
                cfg['accounts']['main']['username'] = 'DoneOnly'
                cfg['auto_rotate'] = {'enabled': True, 'target_level': 2800, 'require_godhuman': True, 'stock_poll_interval_seconds': 5.0}
                cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

                stopped = []
                relaunched = []

                probe_done = android_local.AndroidProbeResult(
                    device_epoch=1700000100,
                    pid=8888,
                    rss_kb=350000,
                    process_start_epoch=1700000000,
                    in_foreground=True,
                    autoexec_present=True,
                    telemetry_mtime=1700000099,
                    telemetry={
                        'username': 'DoneOnly',
                        'ts': 1700000099,
                        'place_id': '7449423635',
                        'job_id': 'job-done',
                        'data': {'Level': 2800},
                        'tools': {'Godhuman': {'tooltip': 'Melee', 'values': {'Level': 600}}},
                    },
                    log_name='test_20261214T160000Z_Player_1_last.log',
                    log_mtime=1700000099,
                    log_state=android_local.AndroidLogState(in_game=True, active_place_id='7449423635', active_job_id='job-done'),
                )
                probe_stopped = android_local.AndroidProbeResult(
                    device_epoch=1700000110,
                    pid=None,
                    rss_kb=None,
                    process_start_epoch=None,
                    in_foreground=False,
                    autoexec_present=True,
                    telemetry_mtime=None,
                    telemetry=None,
                    log_name=None,
                    log_mtime=None,
                    log_state=android_local.AndroidLogState(),
                )

                runner = watchdog_termux.TermuxWatchdogRunner(
                    cfg_path,
                    dry_run=False,
                    verbose=False,
                    root=base,
                    inject_cookie_fn=lambda _p, _c, **_kw: {'id': '77', 'name': 'NewArrival', 'displayName': 'NewArrival'},
                    relaunch_fn=lambda acfg, **_kw: relaunched.append(acfg['username']) or {'launch_epoch': 1700000300},
                    stop_pkg_fn=lambda pkg: stopped.append(pkg),
                )
                try:
                    # 1. Estoque vazio -> move DoneOnly para pronta, para pacote e entra em waiting_stock
                    with mock.patch.object(android_local, 'probe_local_instance', return_value=probe_done):
                        s1 = runner.run_once()
                    self.assertEqual(s1['main']['state'], 'waiting_stock')
                    self.assertEqual(stopped, ['free.noka9'])
                    self.assertEqual(relaunched, [])
                    self.assertEqual(store.get_by_username('DoneOnly')['status'], 'pronta')
                    self.assertTrue(runner.watchers['main'].waiting_for_stock)

                    # 2. Com PID morto enquanto waiting_stock, NÃO relança a conta antiga!
                    with mock.patch.object(android_local, 'probe_local_instance', return_value=probe_stopped):
                        s2 = runner.run_once()
                    self.assertEqual(s2['main']['state'], 'waiting_stock')
                    self.assertEqual(relaunched, [])

                    # 3. Nova conta entra no estoque e passa o intervalo -> puxa e inicia automaticamente
                    store.create_account({
                        'username': 'NewArrival',
                        'status': 'estoque',
                        'cookies': '_|WARNING:NEW_ARRIVAL',
                    })
                    runner.watchers['main'].last_stock_poll_mono -= 10.0
                    with mock.patch.object(android_local, 'probe_local_instance', return_value=probe_stopped):
                        s3 = runner.run_once()
                    self.assertEqual(s3['main']['state'], 'rotated')
                    self.assertEqual(s3['main']['new_username'], 'NewArrival')
                    self.assertEqual(relaunched, ['NewArrival'])
                    self.assertFalse(runner.watchers['main'].waiting_for_stock)
                    self.assertEqual(store.get_by_username('NewArrival')['status'], 'upando')
                finally:
                    runner.notifier.stop()
                    runner.panel_sync.stop()
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2.0)

    def test_watchdog_skips_rejected_cookie_from_stock_and_pulls_next(self) -> None:
        from panel.server import VSPhonePanelServer
        from panel.store import AccountStore

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = AccountStore(base / 'accounts.sqlite3')
            token = 'tok-skip-bad'
            store.create_account({
                'username': 'MaxedAcc',
                'status': 'upando',
                'vm_label': 'VSPHONE_05',
                'cookies': '_|WARNING:MAXED',
            })
            store.create_account({
                'username': 'BadCookieClone',
                'status': 'estoque',
                'cookies': '_|WARNING:BAD_COOKIE',
            })
            store.create_account({
                'username': 'GoodCookieClone',
                'status': 'estoque',
                'cookies': '_|WARNING:GOOD_COOKIE',
            })

            srv = VSPhonePanelServer(('127.0.0.1', 0), store=store, sync_token=token, static_dir=ROOT / 'panel/static', quiet=True)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                cfg_path = base / 'monitor_termux.json'
                cfg = json.loads((ROOT / 'monitor_termux.example.json').read_text(encoding='utf-8'))
                cfg['panel_sync']['enabled'] = True
                cfg['panel_sync']['url'] = f'http://127.0.0.1:{port}/api/telemetry/sync'
                cfg['panel_sync']['token'] = token
                cfg['panel_sync']['vm_label'] = 'VSPHONE_05'
                cfg['accounts']['main']['username'] = 'MaxedAcc'
                cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

                def fake_inject(_pkg, cookie, **_kw):
                    if cookie == '_|WARNING:BAD_COOKIE':
                        raise login_cookie.CookieRejectedError('Cookie rejeitado pela API Roblox (HTTP 401).', http_status=401)
                    return {'id': '555', 'name': 'GoodCookieClone', 'displayName': 'GoodCookieClone'}

                probe_maxed = android_local.AndroidProbeResult(
                    device_epoch=1700000100,
                    pid=9999,
                    rss_kb=300000,
                    process_start_epoch=1700000000,
                    in_foreground=True,
                    autoexec_present=True,
                    telemetry_mtime=1700000099,
                    telemetry={
                        'username': 'MaxedAcc',
                        'ts': 1700000099,
                        'place_id': '7449423635',
                        'job_id': 'job-m',
                        'data': {'Level': 2800},
                        'tools': {'Godhuman': {'tooltip': 'Melee', 'values': {'Level': 600}}},
                    },
                    log_name='test_20261214T160000Z_Player_1_last.log',
                    log_mtime=1700000099,
                    log_state=android_local.AndroidLogState(in_game=True, active_place_id='7449423635', active_job_id='job-m'),
                )

                runner = watchdog_termux.TermuxWatchdogRunner(
                    cfg_path,
                    dry_run=False,
                    verbose=False,
                    root=base,
                    inject_cookie_fn=fake_inject,
                    relaunch_fn=lambda acfg, **_kw: {'launch_epoch': 1700000400, 'username': acfg['username']},
                    stop_pkg_fn=lambda _p: None,
                )
                try:
                    with mock.patch.object(android_local, 'probe_local_instance', return_value=probe_maxed):
                        summary = runner.run_once()
                    self.assertEqual(summary['main']['state'], 'rotated')
                    self.assertEqual(summary['main']['new_username'], 'GoodCookieClone')
                    bad_db = store.get_by_username('BadCookieClone')
                    self.assertEqual(bad_db['health_status'], 'cookie_invalido')
                    self.assertEqual(bad_db['vm_label'], '')
                    good_db = store.get_by_username('GoodCookieClone')
                    self.assertEqual(good_db['status'], 'upando')
                    self.assertEqual(good_db['vm_label'], 'VSPHONE_05')
                finally:
                    runner.notifier.stop()
                    runner.panel_sync.stop()
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2.0)


if __name__ == '__main__':
    unittest.main()

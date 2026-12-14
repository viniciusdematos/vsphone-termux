import json
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from panel import challenge, roblox_mac


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ChallengeTests(unittest.TestCase):
    def controller(self, **options):
        self.clock = Clock()
        self.invoke = Mock(return_value={'status': 'not_found'})
        return challenge.ChallengeController(
            Path('/unused/helper'), challenge.ChallengeConfig(**options),
            invoke_fn=self.invoke, clock_fn=self.clock, notify_fn=lambda text: None,
        )

    def test_invalid_config_rejected(self):
        for values in (
            {'hold_seconds': float('nan')}, {'hold_seconds': 0}, {'hold_seconds': True},
            {'max_attempts': 2.5}, {'enabled': 'true'}, {'scan_interval_seconds': 0},
            {'hold_second': 10},
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                challenge.ChallengeConfig.from_config({'challenge': values})

    def test_missing_permissions_stop_before_input(self):
        controller = self.controller()
        self.invoke.return_value = {'accessibility': True, 'screen_recording': False}
        with self.assertRaisesRegex(ValueError, 'screen_recording'):
            controller.prepare()
        self.assertEqual(self.invoke.call_args.args[1:], ('check',))

    def test_no_button_does_not_consume_attempt(self):
        controller = self.controller()
        controller.poll([42], 100)
        controller.poll([42], 100)
        self.assertEqual(controller.attempts, 0)
        self.assertEqual(self.invoke.call_count, 1)
        self.clock.sleep(2)
        controller.poll([42], 100)
        self.assertEqual(self.invoke.call_count, 2)

    def test_input_has_cooldown_and_attempt_limit(self):
        controller = self.controller(max_attempts=1)
        self.invoke.return_value = {'status': 'held'}
        controller.poll([42], 100)
        controller.poll([42], 100)
        self.assertEqual(controller.attempts, 1)
        self.assertEqual(self.invoke.call_count, 1)
        self.clock.sleep(8)
        self.invoke.return_value = {'status': 'found'}
        with self.assertRaisesRegex(ValueError, 'Limite de tentativas'):
            controller.poll([42], 100)
        self.assertEqual(self.invoke.call_args.args[1:], ('scan', '42'))

    def test_disappeared_button_after_last_attempt_can_wait_for_logs(self):
        controller = self.controller(max_attempts=1)
        self.invoke.return_value = {'status': 'held'}
        controller.poll([42], 100)
        self.clock.sleep(8)
        self.invoke.return_value = {'status': 'not_found'}
        controller.poll([42], 100)
        self.assertEqual(controller.attempts, 1)

    def test_no_input_with_insufficient_deadline_or_multiple_processes(self):
        controller = self.controller()
        controller.poll([42], 1)
        self.invoke.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'ambíguo'):
            controller.poll([42, 43], 100)
        self.invoke.assert_not_called()

    def test_error_dialog_raises_recoverable_and_dismisses_cancel(self):
        controller = self.controller()
        self.invoke.return_value = {'status': 'error_dialog', 'error_text': 'Join Error | Error Code: 529'}
        with self.assertRaises(challenge.ChallengeRecoverableError):
            controller.poll([42], 100)
        self.invoke.return_value = {'status': 'dismissed', 'button': 'Cancel', 'error_text': 'Join Error'}
        rep = controller.dismiss_error([42])
        self.assertEqual(rep['button'], 'Cancel')
        self.assertEqual(self.invoke.call_args.args[1:], ('dismiss-error', '42'))


CHALLENGE = '[DFLog::MacEmbeddedWebView] challenge\n'
JOIN = "[FLog::Output] ! Joining game 'job-a' place 2753915549 at server\n"
READY = (
    '[DFLog::NetworkClient] Connection accepted from server\n'
    '[FLog::Network] Replicator created for player 1\n'
    '[FLog::Network] Join snapshot timer: 1\n'
    '[FLog::Output] Server Prefix: test\n'
)


class WatcherTests(unittest.TestCase):
    def test_held_button_alone_never_triggers_handoff(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / 'player.log'
            log.write_text(CHALLENGE)
            controller = Mock(attempts=1)
            with self.assertRaises(TimeoutError):
                roblox_mac.wait_for_game_entry(
                    '2753915549', timeout_seconds=5, discover_fn=lambda **kw: log,
                    pids_fn=lambda: [42], clock_fn=clock, sleep_fn=clock.sleep,
                    notify_fn=lambda text: None, challenge_controller=controller,
                )
            self.assertGreater(controller.poll.call_count, 0)

    def test_game_entry_after_challenge_stops_input_and_keeps_teleport_tracking(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / 'player.log'
            log.write_text(CHALLENGE)
            controller = Mock(attempts=1)

            def poll(*args):
                log.write_text(
                    CHALLENGE + JOIN + READY +
                    'GameJoinUtil::initiateTeleportToPlace: {"placeId":100117331123089}\n' +
                    "[FLog::Output] ! Joining game 'job-b' place 100117331123089 at server\n" + READY
                )

            controller.poll.side_effect = poll
            report = roblox_mac.wait_for_game_entry(
                '2753915549', timeout_seconds=10, discover_fn=lambda **kw: log,
                pids_fn=lambda: [42], clock_fn=clock, sleep_fn=clock.sleep,
                notify_fn=lambda text: None, challenge_controller=controller,
            )
            self.assertTrue(report['entered'])
            self.assertEqual(report['final_place_id'], '100117331123089')
            self.assertEqual(report['teleport_count'], 1)
            self.assertEqual(report['challenge_attempts'], 1)
            self.assertEqual(controller.poll.call_count, 1)

    def test_without_logs_visual_detection_still_runs(self):
        clock = Clock()
        controller = Mock(attempts=0)
        with self.assertRaises(TimeoutError):
            roblox_mac.wait_for_game_entry(
                '2753915549', timeout_seconds=5, discover_fn=lambda **kw: None,
                pids_fn=lambda: [42], clock_fn=clock, sleep_fn=clock.sleep,
                notify_fn=lambda text: None, challenge_controller=controller,
            )
        self.assertGreater(controller.poll.call_count, 0)


class HandoffPermissionTests(unittest.TestCase):
    def test_missing_permissions_preserve_session(self):
        from unittest import mock
        from panel import mac_handoff

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(roblox_mac, 'verify_cookie', return_value={'valid': True, 'name': 'Example'}), \
                mock.patch.object(challenge, 'build_helper', return_value=Path('/unused/helper')), \
                mock.patch.object(challenge, 'ChallengeController') as factory, \
                mock.patch.object(roblox_mac, 'cleanup_roblox_mac') as cleanup, \
                mock.patch.object(roblox_mac, 'launch_mac_with_cookie') as launch:
            factory.return_value.prepare.side_effect = ValueError('screen_recording')
            with self.assertRaisesRegex(ValueError, 'screen_recording'):
                mac_handoff.run_manual_mac_handoff(
                    username='Example', cookie='fake-cookie', vm_label='VSPHONE_01',
                    lock_path=Path(folder) / '.lock', notify_fn=lambda message: None,
                )
            cleanup.assert_not_called()
            launch.assert_not_called()

    def test_handoff_auth_errors_expose_structured_error_codes(self):
        from unittest import mock
        from panel import mac_handoff
        from panel.store import AccountStore

        cases = [
            ({'valid': False, 'http_status': 401, 'reason': 'cookie_invalid_or_expired'}, 'cookie_invalid_or_expired'),
            ({'valid': False, 'http_status': 403, 'reason': 'account_moderated_or_locked'}, 'account_moderated_or_locked'),
            ({'valid': True, 'name': 'OtherUser', 'matches_expected_username': False}, 'cookie_username_mismatch'),
        ]
        for verify_payload, expected_code in cases:
            with self.subTest(expected_code=expected_code), tempfile.TemporaryDirectory() as folder:
                store = AccountStore(Path(folder) / 'accounts.sqlite3')
                mgr = mac_handoff.MacHandoffManager(store, data_dir=Path(folder))
                with mock.patch.object(roblox_mac, 'verify_cookie', return_value=verify_payload):
                    sub = mgr.submit(
                        username='ExpectedUser',
                        cookie='_|WARNING:-' + ('A' * 60),
                        vm_label='1',
                    )
                    self.assertTrue(sub['ok'])
                    jid = sub['job']['job_id']
                    mgr._executor.shutdown(wait=True)
                    st = mgr.get_status(jid)
                    self.assertIsNotNone(st)
                    self.assertEqual(st['status'], 'failed')
                    self.assertEqual(st['error_code'], expected_code)

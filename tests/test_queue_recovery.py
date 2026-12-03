from contextlib import redirect_stdout
import errno
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from runner import backends, cli, dispatch
from runner.store import initial_result, read_json, write_json

THREAD = '22222222-2222-4222-8222-222222222222'
TURN = '33333333-3333-4333-8333-333333333333'
OTHER = '44444444-4444-4444-8444-444444444444'


class QueueRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name).resolve()

    def request(self, run_id, **fields):
        return {'run_dir': str(self.state / 'runs' / run_id),
                'run_id': run_id, 'state_dir': str(self.state), 'workdir': str(ROOT),
                'created_at': 0, 'queue_timeout_s': 30, 'structured_output': False,
                'codex_path': sys.executable, 'backend': 'sdk', 'lane': 'review', **fields}

    def ticket_in_db(self, run_id):
        with dispatch.read_state(self.state) as db:
            return db.execute('SELECT * FROM tickets WHERE run=?', (run_id,)).fetchone()

    def test_popen_failure_gets_terminal_receipt_and_same_task_id_can_retry(self):
        first = self.request('first', task_id='stable')
        second = self.request('second', task_id='stable')
        unrelated = self.request('unrelated', task_id='unrelated')
        self.assertIsNone(dispatch.reserve_task(unrelated, 'other-fingerprint'))

        with patch.object(cli, 'probe_codex'), \
             patch.object(cli, 'link_submitted_run'), \
             patch.object(cli.subprocess, 'Popen', side_effect=OSError(errno.EAGAIN, 'cannot create worker')):
            run, accepted = cli.submit(first, 'review code', None)
        self.assertFalse(accepted)
        terminal = cli.read_result(run)
        self.assertEqual(terminal['status'], 'internal_error')
        self.assertEqual(terminal['execution']['status'], 'internal_error')
        self.assertIn('cannot create worker', terminal['errors'][0])
        self.assertEqual(dispatch.reserve_task(unrelated, 'other-fingerprint'), unrelated['run_dir'])

        second_run = Path(second['run_dir'])
        class AcceptedPlan(io.BytesIO):
            def close(self):
                (second_run / 'accepted.json').write_text('{}', encoding='utf-8')
                super().close()

        with patch.object(cli, 'probe_codex'), patch.object(cli, 'link_submitted_run'), \
             patch.object(cli.subprocess, 'Popen', return_value=SimpleNamespace(pid=os.getpid(), stdin=AcceptedPlan())):
            new_run, accepted = cli.submit(second, 'review code', None)
        self.assertTrue(accepted)
        self.assertEqual(new_run, second_run)
        self.assertEqual(cli.read_result(run)['status'], 'internal_error')

    def test_failure_after_popen_keeps_idempotency_reservation(self):
        first = self.request('first', task_id='stable')
        retry = self.request('retry', task_id='stable')
        def unavailable_identity(_pid):
            # Even missing status metadata is not proof that an already launched PID never started.
            (Path(first['run_dir']) / 'result.json').unlink()
            raise OSError('identity lookup failed')

        with patch.object(cli, 'probe_codex'), patch.object(cli, 'link_submitted_run'), \
             patch.object(cli.subprocess, 'Popen', return_value=SimpleNamespace(pid=os.getpid())), \
             patch.object(cli, 'process_birth', side_effect=unavailable_identity):
            with self.assertRaisesRegex(OSError, 'identity lookup failed'):
                cli.submit(first, 'review code', None)
        self.assertEqual(dispatch.reserve_task(retry, cli.fingerprint(retry, 'review code', None)),
                         first['run_dir'])

    def make_uncertain(self, run_id='first', *, turn=TURN, thread=THREAD, child=None):
        req = self.request(run_id)
        run = Path(req['run_dir'])
        run.mkdir(parents=True)
        ticket = dispatch.Ticket(req, run)
        self.assertEqual(ticket.acquire(), {})
        ticket.record_thread(thread)
        if child:
            ticket.record_child(child)
        result = initial_result(req)
        result.update(status='timeout', exit_code=5, pending_reconciliation=True,
                      thread_id=thread, turn_id=turn, execution={'status': 'status_unknown'})
        write_json(run / 'result.json', result)
        ticket.finish(result)
        return run

    def test_exact_terminal_read_releases_lane_and_preserves_original_receipt(self):
        run = self.make_uncertain()
        other_req = self.request('unrelated')
        other_req['lane'] = 'other'
        other_run = Path(other_req['run_dir'])
        other = dispatch.Ticket(other_req, other_run)
        self.assertEqual(other.acquire(), {})
        other.finish({'thread_id': OTHER, 'pending_reconciliation': True,
                      'execution': {'status': 'status_unknown'}})

        with patch.object(dispatch, 'process_birth', return_value=None), \
             patch.object(cli, 'read_reconciliation_turn', return_value='completed') as lookup:
            output = io.StringIO()
            with redirect_stdout(output):
                rc = cli.main(['reconcile', str(run), '--state-dir', str(self.state)])
            self.assertEqual(rc, 0)
            recovered = json.loads(output.getvalue())
            self.assertEqual(recovered['remote_turn_status'], 'completed')
            self.assertEqual(recovered['status'], 'reconciled')
            self.assertEqual(recovered['run_status'], 'timeout')
            self.assertIsNone(self.ticket_in_db('first'))
            self.assertIsNotNone(self.ticket_in_db('unrelated'))
            self.assertEqual(cli.reconcile_run(run, self.state)['remote_turn_status'], 'completed')
            lookup.assert_called_once()

        saved = cli.read_result(run)
        self.assertEqual(saved['status'], 'timeout')
        self.assertEqual(saved['verification']['status'], 'not_run')
        self.assertFalse(saved['pending_reconciliation'])
        followup = self.request('followup', resume=THREAD)
        self.assertEqual(dispatch.Ticket(followup, Path(followup['run_dir'])).acquire(), {})

    def test_remote_nonterminal_or_absent_turn_keeps_ticket(self):
        run = self.make_uncertain()
        for remote in (None, 'inProgress'):
            with self.subTest(remote=remote), patch.object(dispatch, 'process_birth', return_value=None), \
                 patch.object(cli, 'read_reconciliation_turn', return_value=remote):
                with self.assertRaisesRegex(ValueError, 'could not confirm'):
                    cli.reconcile_run(run, self.state)
                self.assertEqual(self.ticket_in_db('first')['reconcile'], 1)
        self.assertTrue(cli.read_result(run)['pending_reconciliation'])

    def test_missing_turn_id_never_guesses_last_turn(self):
        run = self.make_uncertain(turn='')
        with patch.object(dispatch, 'process_birth', return_value=None), \
             patch.object(cli, 'read_reconciliation_turn') as lookup:
            with self.assertRaisesRegex(ValueError, 'turn ID'):
                cli.reconcile_run(run, self.state)
            lookup.assert_not_called()
        self.assertEqual(self.ticket_in_db('first')['reconcile'], 1)

    def test_live_supervisor_blocks_read_and_release(self):
        run = self.make_uncertain()
        with patch.object(cli, 'read_reconciliation_turn') as lookup:
            with self.assertRaisesRegex(ValueError, 'process tree'):
                cli.reconcile_run(run, self.state)
            lookup.assert_not_called()
        self.assertEqual(self.ticket_in_db('first')['reconcile'], 1)

    def test_unknown_remote_remains_quarantined_with_unconfirmed_child(self):
        child = {'pid': 123, 'group_id': 123, 'birth': 'original', 'platform': os.name}
        with patch.object(dispatch, 'owned_tree_stopped', return_value=False):
            run = self.make_uncertain(child=child)
            with patch.object(dispatch, 'process_birth', return_value=None), \
                 patch.object(cli, 'read_reconciliation_turn') as lookup:
                with self.assertRaisesRegex(ValueError, 'process tree'):
                    cli.reconcile_run(run, self.state)
                lookup.assert_not_called()
        self.assertEqual(self.ticket_in_db('first')['reconcile'], 1)

    def test_release_rechecks_owner_after_sdk_query(self):
        run = self.make_uncertain()
        birth = dispatch.process_birth(os.getpid())
        self.assertTrue(birth)
        with patch.object(dispatch, 'process_birth', side_effect=[None, birth]), \
             patch.object(cli, 'read_reconciliation_turn', return_value='completed'):
            with self.assertRaisesRegex(ValueError, 'process tree'):
                cli.reconcile_run(run, self.state)
        self.assertEqual(self.ticket_in_db('first')['reconcile'], 1)
        self.assertTrue(cli.read_result(run)['pending_reconciliation'])

    def test_turn_changed_in_receipt_cannot_release_quarantined_work(self):
        run = self.make_uncertain()
        original = cli.read_result(run)
        write_json(run / 'result.json', {**original, 'turn_id': OTHER})
        with patch.object(dispatch, 'process_birth', return_value=None), \
             patch.object(cli, 'read_reconciliation_turn', return_value='completed') as lookup:
            with self.assertRaisesRegex(ValueError, 'recorded SDK turn'):
                cli.reconcile_run(run, self.state)
            lookup.assert_not_called()
        self.assertEqual(self.ticket_in_db('first')['reconcile'], 1)

    def test_committed_proof_survives_receipt_refresh_error(self):
        run = self.make_uncertain()
        with patch.object(dispatch, 'process_birth', return_value=None), \
             patch.object(cli, 'read_reconciliation_turn', return_value='interrupted'), \
             patch.object(cli, 'write_json', side_effect=OSError('disk unavailable')):
            outcome = cli.reconcile_run(run, self.state)
        self.assertFalse(outcome['receipt_refreshed'])
        self.assertIsNone(self.ticket_in_db('first'))
        self.assertTrue(cli.read_result(run)['pending_reconciliation'])
        with patch.object(cli, 'read_reconciliation_turn') as lookup:
            refreshed = cli.reconcile_run(run, self.state)
        self.assertTrue(refreshed['receipt_refreshed'])
        lookup.assert_not_called()
        self.assertFalse(cli.read_result(run)['pending_reconciliation'])

    def test_legacy_hold_needs_matching_run_owned_backend_evidence(self):
        run = self.make_uncertain()
        with dispatch.transaction(self.state) as db:
            db.execute('DROP TABLE IF EXISTS reconciliations')
        with patch.object(dispatch, 'process_birth', return_value=None), \
             patch.object(cli, 'read_reconciliation_turn', return_value='failed') as lookup:
            with self.assertRaisesRegex(ValueError, 'backend evidence'):
                cli.reconcile_run(run, self.state)
            lookup.assert_not_called()
            write_json(run / 'backend-result.json', {'thread_id': THREAD, 'turn_id': TURN,
                                                      'status': 'status_unknown'})
            self.assertEqual(cli.reconcile_run(run, self.state)['remote_turn_status'], 'failed')
        self.assertIsNone(self.ticket_in_db('first'))

    def test_sdk_query_rejects_different_thread_or_turn(self):
        real_thread = {'id': THREAD, 'turns': [{'id': OTHER, 'status': 'completed'},
                                               {'id': TURN, 'status': 'failed'}]}
        fake = SimpleNamespace(__path__=[])
        with patch.dict(sys.modules, {'openai_codex': fake, 'openai_codex.client': fake}):
            for payload, expected in ((real_thread, 'failed'),
                                      ({**real_thread, 'id': OTHER}, None),
                                      ({'id': THREAD, 'turns': real_thread['turns'][:1]}, None)):
                with self.subTest(payload=payload):
                    thread = SimpleNamespace(model_dump=lambda **kw: payload)
                    fake.CodexConfig = lambda **kw: kw
                    fake.CodexClient = lambda **kw: SimpleNamespace(
                        start=lambda: None, initialize=lambda: None, close=lambda: None,
                        thread_read=lambda thread_id, include_turns: SimpleNamespace(thread=thread))
                    self.assertEqual(backends.inspect_sdk_turn(sys.executable, ROOT, THREAD, TURN), expected)


if __name__ == '__main__':
    unittest.main()

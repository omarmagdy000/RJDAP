import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "src"))
import protocol as P  # noqa: E402
import worker as W  # noqa: E402

KEY = b"0123456789abcdef"


def dispatch(task_id, attempt=1, data=b"", frag_idx=0, frag_count=1, flags=0):
    payload = P.encode_dispatch(KEY, 0, 100, 4, data)
    frame = P.pack(P.TASK_DISPATCH, 1, task_id, attempt, payload, flags,
                   frag_idx, frag_count)
    return P.unpack(frame)


def fragment(task_id, attempt, idx, count, body):
    frame = P.pack(P.TASK_DISPATCH, 1, task_id, attempt, body, P.FLAG_FRAG,
                   idx, count)
    return P.unpack(frame)


def ack(task_id, done=()):
    frame = P.pack(P.ACK_RESULT, 1, task_id, 1, P.encode_ack(task_id, set(done)))
    return P.unpack(frame)


class ReassemblerTests(unittest.TestCase):
    def setUp(self):
        self.big = P.encode_dispatch(KEY, 0, 100, 4, b"x" * 1200)
        self.parts = [self.big[i:i + 512] for i in range(0, len(self.big), 512)]

    def test_unfragmented_payload_passes_through(self):
        header, body = dispatch(1)
        self.assertEqual(W.Reassembler().add(header, body, 0.0), body)

    def test_out_of_order_and_duplicate_fragments(self):
        r = W.Reassembler()
        results = []
        for idx in (2, 0, 0, 1, 1):
            header, body = fragment(7, 1, idx, 3, self.parts[idx])
            results.append(r.add(header, body, 0.0))
        self.assertEqual([x for x in results if x is not None], [self.big])

    def test_incomplete_assembly_expires(self):
        r = W.Reassembler(timeout=1.0)
        header, body = fragment(7, 1, 0, 3, self.parts[0])
        self.assertIsNone(r.add(header, body, 0.0))
        r.expire(2.0)
        self.assertEqual(r.partial, {})

    def test_newer_attempt_replaces_older_and_older_is_ignored(self):
        r = W.Reassembler()
        h1, b1 = fragment(7, 1, 0, 3, self.parts[0])
        h2, b2 = fragment(7, 2, 0, 3, self.parts[0])
        r.add(h1, b1, 0.0)
        r.add(h2, b2, 0.1)
        self.assertEqual(list(r.partial), [(7, 2)])
        self.assertIsNone(r.add(h1, b1, 0.2))
        self.assertEqual(list(r.partial), [(7, 2)])


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        args = types.SimpleNamespace(
            server="127.0.0.1:9", id=1, seed=42, scenario="test", run=1,
            log=os.path.join(self.tmp.name, "w.csv"))
        self.w = W.Worker(args)
        self.sent = []
        self.w.send = lambda msg_type, task_id=0, attempt=0, payload=b"", \
            flags=0: self.sent.append((msg_type, task_id, attempt, payload, flags))

    def tearDown(self):
        self.w.close()
        self.tmp.cleanup()

    def results(self):
        return [s for s in self.sent if s[0] == P.TASK_RESULT]

    def test_dispatch_is_computed_cached_and_answered(self):
        header, body = dispatch(5)
        self.w.handle_dispatch(header, body, 0.0)
        self.assertEqual(len(self.results()), 1)
        self.assertEqual(self.results()[0][1:3], (5, 1))
        self.assertIn(5, self.w.cache)
        self.assertIn(5, self.w.unacked)
        self.assertEqual(self.w.tasks_done, 1)

    def test_repeated_dispatch_uses_cache_without_recomputing(self):
        with mock.patch.object(W.tasks, "run_task", return_value=(True, 5)) as run:
            h1, b1 = dispatch(5, attempt=1)
            h2, b2 = dispatch(5, attempt=2)
            self.w.handle_dispatch(h1, b1, 0.0)
            self.w.handle_dispatch(h2, b2, 0.1)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self.w.cache_hits, 1)
        self.assertEqual([r[2] for r in self.results()], [1, 2])
        self.assertEqual(P.decode_result(self.results()[0][3]),
                         P.decode_result(self.results()[1][3]))

    def test_ack_bitmap_clears_earlier_results(self):
        for tid in (4, 5):
            header, body = dispatch(tid)
            self.w.handle_dispatch(header, body, 0.0)
        header, body = ack(5, done={4})
        self.w.handle_ack(header, body, 0.01)
        self.assertEqual(self.w.unacked, {})
        self.assertEqual(self.w.cache, {})
        self.assertEqual(self.w.confirmed, {4, 5})

    def test_late_duplicate_dispatch_after_ack_is_ignored(self):
        with mock.patch.object(W.tasks, "run_task", return_value=(True, 5)) as run:
            header, body = dispatch(5)
            self.w.handle_dispatch(header, body, 0.0)
            ack_header, ack_body = ack(5)
            self.w.handle_ack(ack_header, ack_body, 0.01)
            self.w.handle_dispatch(header, body, 0.02)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(len(self.results()), 1)

    def test_corrupt_dispatch_payload_is_dropped(self):
        header, _ = dispatch(5)
        self.w.handle_dispatch(header, b"short", 0.0)
        self.assertEqual(self.results(), [])

    def test_retransmit_doubles_rto_and_marks_retx(self):
        header, body = dispatch(5)
        self.w.handle_dispatch(header, body, 0.0)
        entry = self.w.unacked[5]
        first_rto = entry.rto
        self.sent.clear()
        self.w.retransmit_tick(entry.deadline + 0.001)
        self.assertEqual(len(self.results()), 1)
        self.assertTrue(self.results()[0][4] & P.FLAG_RETX)
        self.assertEqual(entry.retries, 1)
        self.assertAlmostEqual(entry.rto, first_rto * 2)
        self.assertEqual(self.w.retransmits, 1)

    def test_not_resent_before_deadline(self):
        header, body = dispatch(5)
        self.w.handle_dispatch(header, body, 0.0)
        self.sent.clear()
        self.w.retransmit_tick(self.w.unacked[5].sent_at)
        self.assertEqual(self.sent, [])

    def test_gives_up_after_max_retries_but_keeps_cache(self):
        header, body = dispatch(5)
        self.w.handle_dispatch(header, body, 0.0)
        entry = self.w.unacked[5]
        entry.retries = self.w.max_retries
        self.sent.clear()
        self.w.retransmit_tick(entry.deadline + 0.001)
        self.assertEqual(self.sent, [])
        self.assertNotIn(5, self.w.unacked)
        self.assertIn(5, self.w.cache)
        self.assertEqual(self.w.gave_up, 1)

    def test_rto_never_drops_below_base_and_never_exceeds_max(self):
        for _ in range(20):
            self.w.update_rto(0.0001)
        self.assertGreaterEqual(self.w.rto, self.w.base_rto)
        self.w.update_rto(10.0)
        self.assertLessEqual(self.w.rto, W.RTO_MAX)
        self.w.update_rto(0.4)
        self.assertGreater(self.w.rto, self.w.base_rto)

    def test_retransmitted_result_does_not_update_rto(self):
        header, body = dispatch(5)
        self.w.handle_dispatch(header, body, 0.0)
        self.w.unacked[5].retries = 1
        ack_header, ack_body = ack(5)
        self.w.handle_ack(ack_header, ack_body, 5.0)
        self.assertIsNone(self.w.srtt)

    def test_heartbeat_once_per_interval(self):
        self.w.heartbeat_s = 1.0
        self.w.heartbeat_tick(10.0)
        self.w.heartbeat_tick(10.5)
        self.w.heartbeat_tick(11.1)
        beats = [s for s in self.sent if s[0] == P.HEARTBEAT]
        self.assertEqual(len(beats), 2)
        self.assertEqual(P.decode_heartbeat(beats[0][3]).state, P.STATE_IDLE)

    def test_heartbeat_reports_busy_while_waiting_for_ack(self):
        header, body = dispatch(5)
        self.w.handle_dispatch(header, body, 0.0)
        self.sent.clear()
        self.w.heartbeat_tick(100.0)
        self.assertEqual(P.decode_heartbeat(self.sent[0][3]).state,
                         P.STATE_BUSY)

    def joins(self):
        return [s for s in self.sent if s[0] == P.WORKER_JOIN]

    def test_rejoins_when_quiet_and_nothing_to_resend(self):
        self.w.rejoin_tick(10.0, last_activity=10.0 - W.REJOIN_AFTER)
        self.w.rejoin_tick(10.5, last_activity=10.0 - W.REJOIN_AFTER)
        self.w.rejoin_tick(11.0, last_activity=10.0 - W.REJOIN_AFTER)
        self.assertEqual(len(self.joins()), 2)
        self.assertEqual(self.w.rejoins, 2)

    def test_no_rejoin_while_recently_active(self):
        self.w.rejoin_tick(10.0, last_activity=9.9)
        self.assertEqual(self.joins(), [])

    def test_no_rejoin_while_a_result_is_unacked(self):
        header, body = dispatch(5)
        self.w.handle_dispatch(header, body, 0.0)
        self.w.rejoin_tick(100.0, last_activity=0.0)
        self.assertEqual(self.joins(), [])

    def test_join_ack_after_rejoin_keeps_learned_rto(self):
        self.w.update_rto(0.4)
        learned = self.w.rto
        self.w.apply_join_ack(P.encode_join_ack(1000, 200))
        self.assertEqual(self.w.rto, learned)

    def test_stop_signal_exits_cleanly(self):
        with self.assertRaises(SystemExit) as stop:
            W.handle_stop(15, None)
        self.assertEqual(stop.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
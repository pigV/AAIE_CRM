from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
from unittest.mock import call, patch

from business_change_sync import BusinessChangeSyncMixin


class SnapshotAdmissionTests(unittest.TestCase):
    def test_excess_full_reads_return_busy_without_queueing_and_capacity_recovers(self):
        entered=threading.Barrier(2);release=threading.Event()
        class Handler(BusinessChangeSyncMixin):
            user={'id':1}
            def _business_change_snapshot(self,method):
                entered.wait(timeout=3);release.wait(timeout=3);return 200,{'ok':True}
            def json_response(self,data,status=200):return status,data
        with ThreadPoolExecutor(max_workers=10) as pool:
            first=[pool.submit(Handler().business_change_snapshot,'GET')]
            try:
                entered.wait(timeout=3)
                overflow=[pool.submit(Handler().business_change_snapshot,'GET') for _ in range(8)]
                for future in overflow:
                    status,data=future.result(timeout=1)
                    self.assertEqual(503,status);self.assertEqual('snapshot_busy',data['code'])
            finally:release.set()
            for future in first:self.assertEqual(200,future.result(timeout=3)[0])

    def test_lan_dashboard_waits_only_if_a_waiter_slot_is_available(self):
        from business_changes import read_admission

        class Handler(BusinessChangeSyncMixin):
            user = {"id": 1}
            query = {"surface": ["dashboard_overview"], "dashboard_wait": ["1"]}

            def _business_change_snapshot(self, method):
                return 200, {"ok": True}

            def json_response(self, data, status=200):
                return status, data

        with patch.object(read_admission, "_snapshot_slots") as slots, \
                patch.object(read_admission, "_dashboard_waiters") as waiters:
            slots.acquire.side_effect = [False, True]
            self.assertEqual(200, Handler().business_change_snapshot("GET")[0])
            self.assertEqual([call(blocking=False), call(timeout=5)], slots.acquire.call_args_list)
            waiters.release.assert_called_once_with()
            slots.release.assert_called_once_with()

        with patch.object(read_admission, "_snapshot_slots") as slots, \
                patch.object(read_admission, "_dashboard_waiters") as waiters:
            slots.acquire.return_value = False
            waiters.acquire.return_value = False
            status, body = Handler().business_change_snapshot("GET")
            self.assertEqual(503, status)
            self.assertEqual("snapshot_busy", body["code"])
            slots.acquire.assert_called_once_with(blocking=False)
            slots.release.assert_not_called()
            waiters.release.assert_not_called()

    def test_matching_dashboard_entries_share_only_an_inflight_result(self):
        from business_changes import read_admission

        entered = threading.Event()
        release = threading.Event()
        joined = threading.Event()
        handler = type("Handler", (), {"query": {}})()
        key = ("session-test", "permission-test", (1, 2), 0)
        packet = {"stats": 7}

        def load():
            entered.set()
            self.assertTrue(release.wait(timeout=3))
            return packet

        load_follower = lambda: self.fail("The matching follower ran a second load")
        acquire = read_admission._dashboard_entry_followers.acquire
        def record_join(*args, **kwargs):
            result = acquire(*args, **kwargs)
            joined.set()
            return result

        with patch.object(read_admission._dashboard_entry_followers, "acquire", side_effect=record_join):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(read_admission.read_dashboard_entry, handler, key, load)
                try:
                    self.assertTrue(entered.wait(timeout=3))
                    second = pool.submit(read_admission.read_dashboard_entry, handler, key, load_follower)
                    self.assertTrue(joined.wait(timeout=3))
                finally:
                    release.set()
                self.assertIs(first.result(timeout=3), packet)
                self.assertIs(second.result(timeout=3), packet)
        self.assertEqual({"stats": 8}, read_admission.read_dashboard_entry(handler, key, lambda: {"stats": 8}))

    def test_dashboard_entry_failures_release_the_slot_and_inflight_key(self):
        from business_changes import read_admission

        handler = type("Handler", (), {"query": {}})()
        key = ("session-test", "permission-test", (1, 2), 0)
        def fail():
            raise ValueError("load failed")
        with self.assertRaisesRegex(ValueError, "load failed"):
            read_admission.read_dashboard_entry(handler, key, fail)
        self.assertEqual({"stats": 9}, read_admission.read_dashboard_entry(handler, key, lambda: {"stats": 9}))

    def test_exception_releases_the_slot(self):
        class Handler(BusinessChangeSyncMixin):
            user={'id':1}
            def _business_change_snapshot(self,method):raise ValueError('native error')
        for _ in range(4):
            with self.assertRaisesRegex(ValueError,'native error'):Handler().business_change_snapshot('GET')

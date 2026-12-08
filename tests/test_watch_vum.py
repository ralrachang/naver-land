import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import watch, watch_vum  # noqa: E402


def grp(gid, cnt=1, pnu="1168010100106580021", price=9_800_000_000):
    return {"id": gid, "pnu": pnu, "shortAddress": "강남구 역삼동", "price": price, "itemCount": cnt,
            "propertyType2": {"label": "일반건물"},
            "summaryAttributes": [{"title": "대지면적", "content": "89.9"},
                                  {"title": "연면적", "content": "148.3"},
                                  {"title": "규모", "content": "3F/B1"}],
            "dealMethodTypes": [{"label": "실매물"}, {"label": "전속매물"}]}


class VumTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = watch.WatchStore(Path(self.tmp.name) / "w.db", None)

    def tearDown(self):
        self.ws.close()
        self.tmp.cleanup()

    def run_scan(self, groups):
        with mock.patch.object(watch_vum, "fetch_gu", return_value=groups):
            return watch_vum.scan(self.ws, [("1168000000", "강남구")], 40, "2026-10-14 09:00:00",
                                  sleep_sec=0)

    def test_jibun_from_pnu(self):
        self.assertEqual(watch_vum.jibun("1168010100106580021"), "658-21")
        self.assertEqual(watch_vum.jibun("1168010100106580000"), "658")
        self.assertEqual(watch_vum.jibun("1168010100206580000"), "산658")

    def test_message_fields(self):
        m = watch_vum.format_message(grp(1))
        self.assertIn("강남구 역삼동 658-21", m)
        self.assertIn("98억", m)
        self.assertIn("전속", m)
        self.assertLessEqual(len(m), 200)
        self.assertTrue(m.endswith("?dealType=SALES"))

    def seed(self, groups):
        with mock.patch.object(watch_vum, "fetch_gu_all", return_value=groups):
            return watch_vum.seed(self.ws, [("1168000000", "강남구")], "2026-10-14 08:00:00", sleep_sec=0)

    def test_only_never_seen_address_alerts(self):
        A, B, C = "1168010100100010001", "1168010100100020002", "1168010100100030003"
        self.seed([grp(10, pnu=A), grp(20, pnu=B)])      # 시딩 시점에 이미 올라와 있던 주소들
        # id 가 아무리 커져도(광고 갱신/추가) 아는 주소면 알리지 않는다 — 2026-10-15 오탐 재현
        r = self.run_scan([grp(9000, cnt=8, pnu=A), grp(9001, cnt=4, pnu=B)])
        self.assertEqual((r["vum_new"], r["vum_queued"]), (0, 0))
        # 처음 보는 주소만 알린다
        r = self.run_scan([grp(9002, pnu=C), grp(9003, cnt=2, pnu=A)])
        self.assertEqual((r["vum_new"], r["vum_queued"]), (1, 1))
        al = self.ws.pending(10)
        self.assertEqual([x["kind"] for x in al], ["vum_new"])
        self.assertEqual(al[0]["article_no"], C)
        r = self.run_scan([grp(9004, pnu=C)])             # 같은 주소 재알림 없음
        self.assertEqual(r["vum_queued"], 0)

    def test_no_alert_before_seeding(self):
        r = self.run_scan([grp(1, pnu="1168010100100010001")])
        self.assertEqual((r["vum_new"], r["vum_queued"], r["vum_seeded"]), (1, 0, False))
        self.assertEqual(self.ws.pending_count(), 0)
        # 시딩 전이라도 기록은 남아 이후에 같은 주소가 알림으로 새지 않는다
        self.seed([])
        r = self.run_scan([grp(2, pnu="1168010100100010001")])
        self.assertEqual((r["vum_new"], r["vum_queued"]), (0, 0))

    def test_seed_failure_leaves_unseeded(self):
        with mock.patch.object(watch_vum, "fetch_gu_all", side_effect=RuntimeError("x")):
            with self.assertRaises(RuntimeError):
                watch_vum.seed(self.ws, [("1168000000", "강남구")], "2026-10-14 08:00:00", sleep_sec=0)
        self.assertIsNone(self.ws.get_state("vum_pnu_seeded"))

    def test_all_gu_failure_raises(self):
        with mock.patch.object(watch_vum, "fetch_gu", side_effect=RuntimeError("x")):
            with self.assertRaises(RuntimeError):
                watch_vum.scan(self.ws, [("1168000000", "강남구")], 40, "2026-10-14 09:00:00",
                               sleep_sec=0)


GUS3 = [("1168000000", "강남구"), ("1165000000", "서초구"), ("1171000000", "송파구")]


class VumBlockTests(unittest.TestCase):
    """2026-12-08: 5분마다 25구를 부르다 VPS IP가 막혔다(403). 구마다 재시도하느라 스캔이 4~5분 걸렸다."""

    A, B = "1168010100100010001", "1168010100100020002"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = watch.WatchStore(Path(self.tmp.name) / "w.db", None)
        self.ws.set_state("vum_pnu_seeded", "2026-12-08 08:00:00")

    def tearDown(self):
        self.ws.close()
        self.tmp.cleanup()

    def scan(self, ts, fetch, **kw):
        with mock.patch.object(watch_vum, "fetch_gu", side_effect=fetch) as spy:
            res = watch_vum.scan(self.ws, GUS3, 40, ts, sleep_sec=0, **kw)
        return res, [c.args[0] for c in spy.call_args_list]

    @staticmethod
    def blocked(code, size):
        raise watch_vum.VumBlocked(code, 403)

    def test_block_stops_at_first_district_and_pauses(self):
        res, called = self.scan("2026-12-08 09:00:00", self.blocked)
        self.assertEqual(called, ["1168000000"])                 # 남은 구는 부르지 않는다
        self.assertIn("차단(HTTP 403)", res["vum_error"])
        self.assertIn("10:00까지", res["vum_error"])
        self.assertEqual(self.ws.get_state("vum_blocked_until"), "2026-12-08 10:00:00")

    def test_no_request_while_paused_then_one_probe(self):
        self.scan("2026-12-08 09:00:00", self.blocked)
        res, called = self.scan("2026-12-08 09:55:00", self.blocked)
        self.assertEqual(called, [])                              # 쉬는 동안 0요청
        self.assertIn("휴식 중", res["vum_error"])
        res, called = self.scan("2026-12-08 10:00:00", self.blocked)
        self.assertEqual(called, ["1168000000"])                  # 재확인은 1요청
        self.assertEqual(self.ws.get_state("vum_blocked_until"), "2026-12-08 11:00:00")

    def test_resumes_normally_after_block_lifts(self):
        self.scan("2026-12-08 09:00:00", self.blocked)
        res, called = self.scan("2026-12-08 10:00:00", lambda c, s: [grp(1, pnu=self.A)])
        self.assertEqual(len(called), 3)
        self.assertNotIn("vum_error", res)
        self.assertEqual((res["vum_new"], res["vum_queued"]), (1, 1))

    def test_districts_before_the_block_are_kept(self):
        def fetch(code, size):
            if code == "1168000000":
                return [grp(1, pnu=self.A)]
            raise watch_vum.VumBlocked(code, 429)
        res, called = self.scan("2026-12-08 09:00:00", fetch)
        self.assertEqual(called, ["1168000000", "1165000000"])
        self.assertEqual(res["vum_queued"], 1)                    # 막히기 전 강남구 결과는 알림
        self.assertIn("HTTP 429", res["vum_error"])
        self.assertEqual(self.ws.get_state("vum_ok:1168000000"), "2026-12-08 09:00:00")
        self.assertIsNone(self.ws.get_state("vum_ok:1165000000"))

    def test_interval_limits_calls(self):
        ok = lambda c, s: []  # noqa: E731
        _, called = self.scan("2026-12-08 09:00:10", ok, interval_min=30)
        self.assertEqual(len(called), 3)
        res, called = self.scan("2026-12-08 09:05:00", ok, interval_min=30)
        self.assertEqual(called, [])
        self.assertEqual(res["vum_queued"], 0)
        self.assertNotIn("vum_error", res)
        _, called = self.scan("2026-12-08 09:25:00", ok, interval_min=30)
        self.assertEqual(called, [])
        _, called = self.scan("2026-12-08 09:30:05", ok, interval_min=30)   # 틱이 몇 초 일러도 돈다
        self.assertEqual(len(called), 3)

    def test_consecutive_failures_cut_the_round_short(self):
        gus5 = GUS3 + [("1174000000", "강동구"), ("1150000000", "강서구")]

        def down(code, size):
            raise RuntimeError("timeout")
        with mock.patch.object(watch_vum, "fetch_gu", side_effect=down) as spy:
            with self.assertRaises(RuntimeError):
                watch_vum.scan(self.ws, gus5, 40, "2026-12-08 09:00:00", sleep_sec=0)
        self.assertEqual(spy.call_count, watch_vum.MAX_FAIL_STREAK)

    def test_time_budget_stops_the_loop(self):
        res, called = self.scan("2026-12-08 09:00:00", lambda c, s: [], budget_sec=-1)
        self.assertEqual(called, ["1168000000"])                  # 첫 구는 보고, 남은 구는 다음 회차
        self.assertNotIn("vum_error", res)
        self.assertIsNone(self.ws.get_state("vum_ok:1165000000"))

    def test_long_interval_does_not_force_wide_window(self):
        sizes = []

        def fetch(code, size):
            sizes.append(size)
            return []
        self.scan("2026-12-08 09:00:00", fetch, interval_min=60)
        self.scan("2026-12-08 10:00:00", fetch, interval_min=60)
        self.assertEqual(sizes, [200] * 3 + [40] * 3)              # 처음만 넓게, 주기대로 돌면 평소 크기

    def test_seed_stops_on_block(self):
        self.ws.conn.execute("DELETE FROM watch_state WHERE key='vum_pnu_seeded'")
        with mock.patch.object(watch_vum, "fetch_gu_all",
                               side_effect=watch_vum.VumBlocked("1168000000", 403)) as spy:
            with self.assertRaises(watch_vum.VumBlocked):
                watch_vum.seed(self.ws, GUS3, "2026-12-08 09:00:00", sleep_sec=0)
        self.assertEqual(spy.call_count, 1)
        self.assertIsNone(self.ws.get_state("vum_pnu_seeded"))

    def test_failed_attempt_also_counts_for_interval(self):
        def down(code, size):
            raise RuntimeError("timeout")
        with self.assertRaises(RuntimeError):
            self.scan("2026-12-08 09:00:00", down, interval_min=30)
        _, called = self.scan("2026-12-08 09:05:00", down, interval_min=30)
        self.assertEqual(called, [])


class GetPageTests(unittest.TestCase):
    def http_error(self, status):
        return urllib.error.HTTPError("u", status, "x", {}, None)

    def test_403_raises_blocked_without_retry(self):
        with mock.patch.object(watch_vum.urllib.request, "urlopen",
                               side_effect=self.http_error(403)) as op, \
                mock.patch.object(watch_vum.time, "sleep") as sl:
            with self.assertRaises(watch_vum.VumBlocked) as cm:
                watch_vum._get_page("1168000000", 40, 0)
        self.assertEqual((op.call_count, sl.call_count, cm.exception.status), (1, 0, 403))

    def test_other_errors_still_retry(self):
        with mock.patch.object(watch_vum.urllib.request, "urlopen",
                               side_effect=self.http_error(500)) as op, \
                mock.patch.object(watch_vum.time, "sleep") as sl:
            with self.assertRaises(RuntimeError) as cm:
                watch_vum._get_page("1168000000", 40, 0)
        self.assertNotIsInstance(cm.exception, watch_vum.VumBlocked)
        self.assertEqual((op.call_count, sl.call_count), (3, 2))   # 마지막 실패 뒤엔 기다리지 않는다


if __name__ == "__main__":
    unittest.main()

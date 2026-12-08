"""🔔 새 주소 실시간 감시기(app/watch.py) 단위 테스트 — 가짜 클라이언트, stdlib unittest."""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import watch as W  # noqa: E402
from app import watch_vum  # noqa: E402
from app.client import BlockedError, NaverLandError  # noqa: E402
from app.config import Config, CrawlCfg, DeployCfg, SiteCfg, WatchCfg  # noqa: E402
from app.store import Store  # noqa: E402

KST = timezone(timedelta(hours=9))
T0 = datetime(2026, 9, 3, 8, 0, 0, tzinfo=KST)
GN, SC = "1168000000", "1165000000"   # 강남구, 서초구
KNOWN = ("37.500000", "127.030000")   # 홈페이지 DB(seen_locations)가 이미 아는 좌표


def art(no, lat, lng, **kw):
    base = {"articleNo": no, "latitude": lat, "longitude": lng,
            "realEstateTypeName": "건물", "articleRealEstateTypeName": "상가건물",
            "dealOrWarrantPrc": "230억", "area1": 255, "area2": 868, "floorInfo": "5/B1",
            "articleFeatureDesc": "압구정로데오역 도보 1분 삼거리 노출 건물",
            "articleConfirmYmd": "20260902", "cpName": "공실클럽", "isLocationShow": True}
    base.update(kw)
    return base


class FakeClient:
    """구 코드별 페이지 목록을 돌려주는 가짜 네이버 클라이언트."""

    def __init__(self, pages=None, details=None, block_gus=()):
        self.pages = pages or {}        # gu_code -> [page1_list, page2_list, ...]
        self.details = details or {}    # article_no -> articleDetail dict
        self.block_gus = set(block_gus)
        self.calls = []
        self.detail_calls = []

    def get_token(self, force=False):
        return "token"

    def articles(self, cortar, types, trade, order, page):
        if cortar in self.block_gus:
            raise BlockedError("403 차단 추정")
        self.calls.append((cortar, page))
        pg = self.pages.get(cortar, [])
        arts = pg[page - 1] if page - 1 < len(pg) else []
        return {"articleList": arts, "isMoreData": page < len(pg)}

    def article_detail(self, no):
        self.detail_calls.append(no)
        if no not in self.details:
            raise NaverLandError("HTTP 500")
        return {"articleDetail": self.details[no]}


def make_cfg(tmp: str) -> Config:
    cfg = Config(crawl=CrawlCfg(request_delay_sec=0, request_jitter_sec=0),
                 site=SiteCfg(), deploy=DeployCfg(), regions=[], root=Path(tmp),
                 watch=WatchCfg(vum_enabled=False))
    for d in (cfg.data_dir, cfg.logs_dir):
        d.mkdir(parents=True, exist_ok=True)
    leaves = [
        {"cortarNo": "1168010300", "sido": "서울특별시", "gu": "강남구", "dong": "개포동"},
        {"cortarNo": "1168010400", "sido": "서울특별시", "gu": "강남구", "dong": "청담동"},
        {"cortarNo": "1165010100", "sido": "서울특별시", "gu": "서초구", "dong": "방배동"},
    ]
    cfg.regions_cache.write_text(json.dumps({"sig": "x", "regions": leaves}), encoding="utf-8")
    st = Store(cfg.db_path)
    st.conn.execute("INSERT INTO seen_locations(loc_key, first_seen_at) VALUES (?,?)",
                    (",".join(KNOWN), "2026-08-01 09:00:00"))
    st.conn.commit()
    st.close()
    return cfg


class WatchBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = make_cfg(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def warmup(self, pages=None):
        """첫 스캔(워밍업). 기본으로 강남구에 매물 A 하나."""
        pages = pages or {GN: [[art("A", "37.510000", "127.040000")]]}
        res = W.scan(self.cfg, now=T0, client=FakeClient(pages))
        self.assertTrue(res["warmup"])
        self.assertEqual(res["alerts"], [])
        return res


class TestGuList(unittest.TestCase):
    def test_derive_gu_from_dong_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp)
            self.assertEqual(W.gu_list(cfg.regions_cache), [(GN, "강남구"), (SC, "서초구")])

    def test_missing_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(W.gu_list(Path(tmp) / "none.json"), [])


def vgrp(pnu):
    return {"id": int(pnu[-4:]), "pnu": pnu, "shortAddress": "강남구 역삼동",
            "price": 9_800_000_000, "itemCount": 1}


class TestVumFirstTick(WatchBase):
    """밸류맵 새 주소는 그날 첫 틱(워밍업)에서도 알린다 — 기록만 하면 다시는 알려지지 않는다."""

    A, B, C = "1168010100100010001", "1168010100100020002", "1168010100100030003"

    def setUp(self):
        super().setUp()
        self.cfg.watch.vum_enabled = True
        self.cfg.watch.vum_interval_min = 0     # 5분 간격 틱마다 밸류맵도 도는 상황을 본다
        sleep = mock.patch.object(watch_vum.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        with mock.patch.object(watch_vum, "fetch_gu_all", return_value=[vgrp(self.A)]):
            W.vum_seed(self.cfg, now=T0)

    def vscan(self, when, pnus, fail=()):
        """pnus: 강남구의 밸류맵 최신순 목록. 실제 API 처럼 앞에서 size 개만 돌려준다."""
        def fetch(code, size):
            if code in fail:
                raise RuntimeError("timeout")
            return [vgrp(p) for p in pnus][:size] if code == GN else []
        with mock.patch.object(watch_vum, "fetch_gu", side_effect=fetch) as spy:
            res = W.scan(self.cfg, now=when, client=FakeClient())
        self.sizes = {c.args[0]: c.args[1] for c in spy.call_args_list}
        return res

    def test_vum_runs_every_30_min_and_block_does_not_stop_naver(self):
        self.cfg.watch.vum_interval_min = 30
        self.vscan(T0, [self.A])
        self.assertEqual(len(self.sizes), 2)
        res = self.vscan(T0 + timedelta(minutes=5), [self.A, self.B])
        self.assertEqual(self.sizes, {})                       # 30분 안이면 밸류맵 0요청
        self.assertNotIn("vum_error", res)

        def blocked(code, size):
            raise watch_vum.VumBlocked(code, 403)
        with mock.patch.object(watch_vum, "fetch_gu", side_effect=blocked) as spy:
            res = W.scan(self.cfg, now=T0 + timedelta(minutes=30), client=FakeClient())
        self.assertEqual(spy.call_count, 1)
        self.assertTrue(res["ok"])                             # 네이버 결과는 그대로 나간다
        self.assertIn("차단(HTTP 403)", res["vum_error"])

    def test_failed_district_keeps_wide_window_until_it_succeeds(self):
        self.cfg.watch.vum_size = 1
        self.vscan(T0, [self.A])
        next_day = T0 + timedelta(days=1)
        self.vscan(next_day, [self.A, self.B], fail={GN})        # 첫 틱에 강남구만 실패
        res = self.vscan(next_day + timedelta(minutes=5), [self.A, self.B])
        self.assertEqual([a["article_no"] for a in res["alerts"]], [self.B])
        self.assertEqual(self.sizes, {GN: 200, SC: 1})

    def test_unsent_vum_alert_is_not_expired(self):
        self.cfg.watch.max_alerts_per_tick = 1
        self.vscan(T0, [self.B, self.C])                          # 못 보낸 채 세션 종료
        res = self.vscan(T0 + timedelta(days=1), [self.B, self.C])
        self.assertEqual([a["article_no"] for a in res["alerts"]], [self.B])
        self.assertEqual((res["pending_total"], res["expired"]), (2, 0))

    def test_first_tick_after_gap_looks_past_the_normal_window(self):
        self.cfg.watch.vum_size = 1
        self.vscan(T0, [self.A])
        # 밤새 광고 갱신(A)이 위를 덮어 새 주소 B 는 평소 조회 범위 밖에 있다
        next_day = T0 + timedelta(days=1)
        res = self.vscan(next_day, [self.A, self.B])
        self.assertEqual([a["article_no"] for a in res["alerts"]], [self.B])
        self.assertEqual(self.sizes, {GN: 200, SC: 200})
        self.vscan(next_day + timedelta(minutes=5), [self.A, self.B])
        self.assertEqual(self.sizes, {GN: 1, SC: 1})      # 평소 틱은 vum_size 그대로

    def test_first_tick_after_gap_alerts_new_address_once(self):
        self.vscan(T0, [self.A])                          # 어제 틱: 아는 주소뿐
        next_day = T0 + timedelta(days=1)
        res = self.vscan(next_day, [self.B, self.A])      # 밤새 B 가 올라온 다음 날 첫 틱
        self.assertTrue(res["warmup"])
        self.assertEqual([(a["kind"], a["article_no"]) for a in res["alerts"]],
                         [("vum_new", self.B)])
        self.assertEqual((res["vum_new"], res["vum_queued"]), (1, 1))
        W.ack(self.cfg, [res["alerts"][0]["id"]], now=next_day)
        res = self.vscan(next_day + timedelta(minutes=5), [self.B, self.A])
        self.assertEqual(res["alerts"], [])

    def test_first_tick_overflow_is_carried_to_next_tick(self):
        self.cfg.watch.max_alerts_per_tick = 1
        res = self.vscan(T0, [self.B, self.C])
        self.assertTrue(res["warmup"])
        self.assertEqual(([a["article_no"] for a in res["alerts"]], res["pending_total"]),
                         ([self.B], 2))
        W.ack(self.cfg, [res["alerts"][0]["id"]], now=T0)
        res = self.vscan(T0 + timedelta(minutes=5), [self.B, self.C])
        self.assertEqual([a["article_no"] for a in res["alerts"]], [self.C])


class TestScan(WatchBase):
    def test_first_scan_is_warmup_one_page_no_alert(self):
        client = FakeClient({GN: [[art("A", "37.510000", "127.040000")],
                                  [art("B", "37.511000", "127.041000")]]})
        res = W.scan(self.cfg, now=T0, client=client)
        self.assertTrue(res["ok"] and res["warmup"])
        self.assertEqual(res["new_listings"], 1)         # 2페이지는 안 감
        self.assertEqual(res["alerts"], [])
        self.assertEqual(client.calls, [(GN, 1), (SC, 1)])
        ws = W.WatchStore(self.cfg.watch_db_path, self.cfg.db_path)
        self.assertEqual(ws.seen_ids(), {"A"})
        ws.close()

    def test_second_scan_alerts_only_new_buildings(self):
        self.warmup()
        pages = {GN: [[
            art("N1", "37.520000", "127.050000"),            # 처음 보는 건물 → 알림
            art("K1", *KNOWN),                              # 홈페이지가 아는 좌표 → X
            art("J1", "37.510001", "127.040001"),            # A 의 지터 좌표 → X
            art("N2a", "37.530000", "127.060000"),           # 새 건물, 첫 매물 → 알림
            art("N2b", "37.530001", "127.060000"),           # 같은 새 건물 두 번째 → X
            art("A", "37.510000", "127.040000"),             # 이미 봄 → 페이지 중단
        ]]}
        client = FakeClient(pages, details={
            "N1": {"divisionName": "강남구", "sectionName": "청담동",
                   "exposureAddress": "서울시 강남구 청담동"}})
        res = W.scan(self.cfg, now=T0 + timedelta(minutes=10), client=client)
        self.assertFalse(res["warmup"])
        self.assertEqual(res["new_listings"], 5)
        self.assertEqual(res["new_addresses"], 2)
        self.assertEqual(len(res["alerts"]), 2)
        m1, m2 = res["alerts"][0]["message"], res["alerts"][1]["message"]
        self.assertIn("강남구 청담동", m1)
        self.assertTrue(m1.endswith("https://m.land.naver.com/article/info/N1"))
        self.assertIn("상가건물 230억", m1)
        self.assertIn("🆕 새주소 · 강남구\n", m2)              # 상세 실패 → 구만
        self.assertTrue(m2.endswith("/article/info/N2a"))
        self.assertEqual(client.detail_calls, ["N1", "N2a"])
        for a in res["alerts"]:
            self.assertEqual(a["kind"], "new_address")
            self.assertLessEqual(len(a["message"]), W.MAX_MSG_CHARS)

    def test_page_stops_at_first_seen_item_and_caps(self):
        self.warmup()
        pages = {GN: [[art("N1", "37.520000", "127.050000"), art("N2", "37.521000", "127.051000")],
                      [art("N3", "37.522000", "127.052000"), art("A", "37.510000", "127.040000")],
                      [art("N4", "37.523000", "127.053000")]]}
        client = FakeClient(pages)
        res = W.scan(self.cfg, now=T0 + timedelta(minutes=10), client=client)
        self.assertEqual([c for c in client.calls if c[0] == GN], [(GN, 1), (GN, 2)])
        self.assertEqual(res["new_listings"], 3)
        # max_pages 상한
        self.cfg.watch.max_pages = 2
        pages = {GN: [[art(f"P{i}{j}", f"37.6{i}{j}000", "127.000000")] for i in range(4)
                      for j in range(1)]}
        client = FakeClient(pages)
        W.scan(self.cfg, now=T0 + timedelta(minutes=20), client=client)
        self.assertEqual([c for c in client.calls if c[0] == GN], [(GN, 1), (GN, 2)])

    def test_price_drop_over_threshold_triggers_discount_alert(self):
        self.warmup()  # A: 230억
        client = FakeClient({GN: [[art("A", "37.510000", "127.040000",
                                        dealOrWarrantPrc="190억")]]})
        res = W.scan(self.cfg, now=T0 + timedelta(minutes=10), client=client)
        self.assertFalse(res["warmup"])
        self.assertEqual(res["discounts"], 1)
        self.assertEqual(len(res["alerts"]), 1)
        alert = res["alerts"][0]
        self.assertEqual(alert["kind"], "discount")
        self.assertEqual(alert["message"].split("\n")[0], "💰 17%↓ · 강남구")
        self.assertIn("190억(이전 230억)", alert["message"])
        ws = W.WatchStore(self.cfg.watch_db_path, self.cfg.db_path)
        self.assertEqual(ws.seen_prices()["A"], (1900000, "190억"))
        ws.close()

    def test_price_drop_below_threshold_no_alert_but_baseline_updates(self):
        self.warmup()  # A: 230억
        client = FakeClient({GN: [[art("A", "37.510000", "127.040000",
                                        dealOrWarrantPrc="210억")]]})   # -8.7%, threshold 미달
        res = W.scan(self.cfg, now=T0 + timedelta(minutes=10), client=client)
        self.assertEqual(res["discounts"], 0)
        self.assertEqual(res["alerts"], [])
        # 다음 하락은 갱신된 기준가(210억) 대비로 계산된다(누적 아님)
        client2 = FakeClient({GN: [[art("A", "37.510000", "127.040000",
                                         dealOrWarrantPrc="180억")]]})  # 210억 대비 -14.3%, 미달
        res2 = W.scan(self.cfg, now=T0 + timedelta(minutes=20), client=client2)
        self.assertEqual(res2["discounts"], 0)

    def test_gap_resets_to_warmup(self):
        self.warmup()
        client = FakeClient({GN: [[art("N1", "37.520000", "127.050000")]]})
        res = W.scan(self.cfg, now=T0 + timedelta(hours=2), client=client)
        self.assertTrue(res["warmup"])
        self.assertEqual(res["alerts"], [])
        # 그 다음 틱부터는 알림
        client = FakeClient({GN: [[art("N2", "37.540000", "127.070000"),
                                   art("N1", "37.520000", "127.050000")]]})
        res = W.scan(self.cfg, now=T0 + timedelta(hours=2, minutes=10), client=client)
        self.assertFalse(res["warmup"])
        self.assertEqual(len(res["alerts"]), 1)

    def test_warmup_reports_new_address_and_discount_once_without_queueing(self):
        self.warmup()  # A: 230억
        pages = {GN: [[art("N1", "37.520000", "127.050000"),
                       art("A", "37.510000", "127.040000", dealOrWarrantPrc="190억")]]}
        client = FakeClient(pages, details={"N1": {"divisionName": "강남구", "sectionName": "청담동"}})
        res = W.scan(self.cfg, now=T0 + timedelta(hours=2), client=client)
        self.assertTrue(res["warmup"])
        self.assertEqual(res["alerts"], [])          # 큐 알림은 여전히 없음
        self.assertEqual(res["pending_total"], 0)
        self.assertEqual([(i["kind"], i["article_no"]) for i in res["warmup_items"]],
                         [("new_address", "N1"), ("discount", "A")])
        self.assertIn("🆕 새주소 · 강남구 청담동", res["warmup_items"][0]["message"])
        self.assertIn("190억(이전 230억)", res["warmup_items"][1]["message"])
        for i in res["warmup_items"]:
            self.assertLessEqual(len(i["message"]), W.MAX_MSG_CHARS)
        # 일회성 — 다음 틱(워밍업 아님)에는 다시 나오지 않는다
        client2 = FakeClient({GN: [[art("A", "37.510000", "127.040000", dealOrWarrantPrc="190억")]]})
        res2 = W.scan(self.cfg, now=T0 + timedelta(hours=2, minutes=10), client=client2)
        self.assertFalse(res2["warmup"])
        self.assertNotIn("warmup_items", res2)
        self.assertEqual(res2["alerts"], [])

    def test_warmup_items_respect_alert_cap(self):
        self.warmup()
        self.cfg.watch.max_alerts_per_tick = 1
        pages = {GN: [[art("N1", "37.520000", "127.050000"), art("N2", "37.530000", "127.060000")]]}
        res = W.scan(self.cfg, now=T0 + timedelta(hours=2), client=FakeClient(pages))
        self.assertTrue(res["warmup"])
        self.assertEqual(res["new_addresses"], 2)
        self.assertEqual([i["article_no"] for i in res["warmup_items"]], ["N1"])

    def test_blocked_pauses_and_notifies_once(self):
        self.warmup()
        t1 = T0 + timedelta(minutes=10)
        client = FakeClient({GN: [[art("N1", "37.520000", "127.050000")]]}, block_gus={SC})
        res = W.scan(self.cfg, now=t1, client=client)
        self.assertFalse(res["ok"])
        self.assertIn("blocked", res["error"])
        self.assertEqual(len(res["alerts"]), 1)
        self.assertEqual(res["alerts"][0]["kind"], "notice")
        self.assertIn("차단", res["alerts"][0]["message"])
        # 휴식 중엔 스캔 안 함(대기열만), 안내 중복 없음
        client2 = FakeClient({GN: [[art("N1", "37.520000", "127.050000")]]})
        res = W.scan(self.cfg, now=t1 + timedelta(minutes=5), client=client2)
        self.assertTrue(res["skipped"].startswith("blocked_until"))
        self.assertEqual(client2.calls, [])
        self.assertEqual(len(res["alerts"]), 1)
        # 휴식 끝 → 재개, 차단 직전에 봤던 N1 은 기록 안 됐으므로 이제 알림
        res = W.scan(self.cfg, now=t1 + timedelta(minutes=31), client=client2)
        self.assertTrue(res["ok"])
        self.assertEqual(res["new_addresses"], 1)
        kinds = [a["kind"] for a in res["alerts"]]
        self.assertEqual(kinds, ["notice", "new_address"])

    def test_lock_prevents_concurrent_scan(self):
        self.warmup()
        lock = self.cfg.data_dir / "watch.lock"
        lock.write_text("123")
        client = FakeClient({GN: [[art("N1", "37.520000", "127.050000")]]})
        res = W.scan(self.cfg, now=T0 + timedelta(minutes=10), client=client)
        self.assertEqual(res["skipped"], "scan_running")
        self.assertEqual(client.calls, [])
        old = time.time() - 600
        os.utime(lock, (old, old))                       # 5분 넘은 잠금은 stale
        res = W.scan(self.cfg, now=T0 + timedelta(minutes=10), client=client)
        self.assertTrue(res["ok"])
        self.assertFalse(lock.exists())

    def test_no_region_cache_is_error(self):
        self.cfg.regions_cache.unlink()
        res = W.scan(self.cfg, now=T0, client=FakeClient())
        self.assertFalse(res["ok"])
        self.assertIn("regions", res["error"])


class TestQueue(WatchBase):
    def test_pending_cap_ack_expire(self):
        ws = W.WatchStore(self.cfg.watch_db_path, self.cfg.db_path)
        ts = T0.strftime("%Y-%m-%d %H:%M:%S")
        ids = [ws.add_alert("new_address", str(i), f"msg{i}", ts) for i in range(20)]
        pend = ws.pending(15)
        self.assertEqual([p["id"] for p in pend], ids[:15])
        self.assertEqual(ws.ack(ids[:15], ts), 15)
        self.assertEqual([p["id"] for p in ws.pending(15)], ids[15:])
        self.assertEqual(ws.expire(180, T0 + timedelta(minutes=181)), 5)
        self.assertEqual(ws.pending(15), [])
        ws.close()

    def test_ack_and_status_api(self):
        self.warmup()
        client = FakeClient({GN: [[art("N1", "37.520000", "127.050000"),
                                   art("A", "37.510000", "127.040000")]]})
        res = W.scan(self.cfg, now=T0 + timedelta(minutes=10), client=client)
        aid = res["alerts"][0]["id"]
        self.assertEqual(W.ack(self.cfg, [aid], now=T0 + timedelta(minutes=11))["acked"], 1)
        st = W.status(self.cfg, now=T0 + timedelta(minutes=12))
        self.assertEqual(st["pending_total"], 0)
        self.assertEqual(st["sent_today"], 1)
        self.assertEqual(st["last_scan_at"], (T0 + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"))


class TestMessage(unittest.TestCase):
    def item(self, **kw):
        base = {"article_no": "123", "gu": "강남구", "dong": "청담동", "re_type": "건물",
                "sub_type": "상가건물", "price_text": "230억", "area1": 255, "area2": 868,
                "floor": "5/B1", "feature_desc": "압구정로데오역 도보 1분 삼거리 노출 건물"}
        base.update(kw)
        return base

    def test_full(self):
        msg = W.format_message(self.item())
        self.assertEqual(msg.split("\n"), [
            "🆕 새주소 · 강남구 청담동",
            "상가건물 230억 · 대지255/연868㎡ · 5/B1",
            "압구정로데오역 도보 1분 삼거리 노출 건물",
            "https://m.land.naver.com/article/info/123"])

    def test_long_desc_is_trimmed_to_limit(self):
        msg = W.format_message(self.item(feature_desc="가" * 500))
        self.assertLessEqual(len(msg), W.MAX_MSG_CHARS)
        self.assertTrue(msg.endswith("https://m.land.naver.com/article/info/123"))
        self.assertIn("…", msg)

    def test_discount_kind(self):
        it = self.item(price_text="190억", discount_pct=17, prev_price_text="230억")
        msg = W.format_message(it, kind="discount")
        self.assertEqual(msg.split("\n"), [
            "💰 17%↓ · 강남구 청담동",
            "상가건물 190억(이전 230억) · 대지255/연868㎡ · 5/B1",
            "압구정로데오역 도보 1분 삼거리 노출 건물",
            "https://m.land.naver.com/article/info/123"])

    def test_land_without_area2_floor_dong(self):
        msg = W.format_message(self.item(dong="", sub_type="", re_type="토지", area2=0,
                                         floor="", feature_desc=""))
        self.assertEqual(msg.split("\n"), [
            "🆕 새주소 · 강남구",
            "토지 230억 · 대지255㎡",
            "https://m.land.naver.com/article/info/123"])


if __name__ == "__main__":
    unittest.main()

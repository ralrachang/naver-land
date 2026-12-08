"""🏢 밸류맵(valueupmap.com) 신규 매물 감시 — watch.py 틱에 얹혀 같은 알림 대기열로 카톡을 보낸다.

비로그인 내부 API `/api/plus/item-groups`(구 코드 + sort=LATEST)를 구 단위로 부른다(실측 2026-10-14).
항목은 '건물(필지) 그룹'이고 itemCount = 그 건물의 매매 광고 수다. 주의: `id` 는 건물 고유 id 가 아니라
광고가 갱신·추가될 때마다 새로 붙는 값이다(2026-10-15 실측: id 가 방금 생성돼도 광고 8개·조회수 1813).
알림 조건: 지금까지 한 번도 본 적 없는 주소(pnu)만. pnu 이력은 `--vum-seed` 로 전체를 한 번 심어 둔다.
광고 갱신/추가·재등장한 옛 건물·가격인하는 알리지 않는다.
지번은 pnu(19자리: 법정동10 + 구분1 + 본번4 + 부번4)에서 복원한다 — 네이버와 달리 번지까지 나온다.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

log = logging.getLogger("naver_land.watch.vum")

API = "https://www.valueupmap.com/api/plus/item-groups"
# 밤새·주말 공백 뒤 첫 틱의 구당 조회 건수. 평소 vum_size(40)로는 그 사이 올라온 분량을 다 못 본다
# (2026-12-01 실측: 전날 17시 이후 강남구 61건, 직전 금요일 17시 이후 104건).
GAP_SIZE = 200
DETAIL_URL = "https://www.valueupmap.com/properties/rental-items/{pnu}?dealType=SALES"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124 Safari/537.36")

SCHEMA = """
CREATE TABLE IF NOT EXISTS vum_pnu (
    pnu           TEXT PRIMARY KEY,
    first_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vum_seen (
    group_id      TEXT PRIMARY KEY,
    item_count    INTEGER,
    first_seen_at TEXT NOT NULL
);
"""


class VumBlocked(RuntimeError):
    """403/429: 밸류맵(CloudFront)이 이 서버 IP를 막았다. 다시 시도해도 더 오래 막힐 뿐이라 바로 멈춘다.

    2026-12-08 실측: VPS에서는 `403 Request blocked`, 같은 시각 다른 IP에서는 200이었다.
    """

    def __init__(self, code: str, status: int):
        super().__init__(f"{code}: HTTP {status}")
        self.status = status


def _get_page(code: str, size: int, page: int, timeout: int = 20, retries: int = 2) -> dict:
    q = urllib.parse.urlencode({
        "areaUnitType": "PYEONG", "dealTypes": "SALES", "districtCode": code,
        "isSearched": "false", "isSelectedThreeDepth": "false",
        "page": page, "size": size, "sort": "LATEST"})
    last: Exception | None = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(f"{API}?{q}",
                                         headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                raise VumBlocked(code, e.code) from e
            last = e
        except Exception as e:  # noqa: BLE001
            last = e
        if i < retries:
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"{code}: {last}")


def fetch_gu(code: str, size: int, timeout: int = 15, retries: int = 1) -> list[dict]:
    """구의 최신순 첫 페이지. 틱 경로라 재시도·대기를 짧게 둔다(스캔 전체가 240초 안에 끝나야 한다)."""
    return _get_page(code, size, 0, timeout, retries).get("contents") or []


def fetch_gu_all(code: str, size: int = 200, sleep_sec: float = 0.5, max_pages: int = 60) -> list[dict]:
    """구의 전체 목록(hasNext 가 꺼질 때까지 페이징). 시딩 전용 — 평시 틱에선 쓰지 않는다."""
    out: list[dict] = []
    for page in range(max_pages):
        d = _get_page(code, size, page)
        out.extend(d.get("contents") or [])
        if not d.get("hasNext"):
            break
        time.sleep(sleep_sec)
    return out


def jibun(pnu: str) -> str:
    if len(pnu) != 19 or not pnu.isdigit():
        return ""
    bon, bu = int(pnu[11:15]), int(pnu[15:19])
    s = f"{bon}-{bu}" if bu else f"{bon}"
    return ("산" if pnu[10] == "2" else "") + s


def _eok(won) -> str:
    try:
        man = int(round(float(won) / 10000))
    except (TypeError, ValueError):
        return ""
    if man >= 10000:
        e, r = divmod(man, 10000)
        return f"{e}억" + (f"{r:,}" if r else "")
    return f"{man:,}만"


def format_message(g: dict, added: int = 0, limit: int = 200) -> str:
    """added=0 → 새 건물, added>0 → 기존 건물에 광고 N개 추가."""
    where = (g.get("shortAddress") or "").strip()
    jb = jibun(str(g.get("pnu", "")))
    if jb:
        where = f"{where} {jb}".strip()
    head = f"🏢 밸류맵 +{added} · {where}" if added else f"🏢 밸류맵 신규 · {where}"
    attrs = {a.get("title"): a.get("content") for a in g.get("summaryAttributes") or []}
    parts = [(g.get("propertyType2") or {}).get("label", ""), _eok(g.get("price"))]
    extra = []
    if attrs.get("대지면적"):
        extra.append(f"대지{attrs['대지면적']}평")
    if attrs.get("연면적"):
        extra.append(f"연{attrs['연면적']}평")
    if attrs.get("규모"):
        extra.append(attrs["규모"])
    mt = {t.get("label") for t in g.get("dealMethodTypes") or []}
    if "전속매물" in mt:
        extra.append("전속")
    line2 = " · ".join(x for x in [" ".join(p for p in parts if p)] + extra if x)
    if g.get("itemCount") and int(g["itemCount"]) > 1:
        line2 += f" · 광고{g['itemCount']}"
    url = DETAIL_URL.format(pnu=g.get("pnu", ""))
    msg = "\n".join(x for x in (head, line2, url) if x)
    if len(msg) <= limit:
        return msg
    room = max(0, limit - len(head) - len(url) - 3)
    return "\n".join((head, line2[:room] + "…", url))


def seed(ws, gus, now_ts: str, size: int = 200, sleep_sec: float = 0.5) -> dict:
    """현재 밸류맵에 올라 있는 모든 주소(pnu)를 '이미 아는 주소'로 기록한다(알림 없음).

    한 구라도 실패하면 seeded 표시를 하지 않고 예외를 던진다(다시 돌리면 이어서 채운다).
    """
    ws.conn.executescript(SCHEMA)
    total = 0
    failed: list[str] = []
    for code, name in gus:
        try:
            contents = fetch_gu_all(code, size, sleep_sec)
        except VumBlocked:
            raise   # 막혔으면 남은 구도 막혀 있다. 시딩은 표시 없이 끝나고 나중에 다시 돌리면 된다
        except Exception as e:  # noqa: BLE001
            failed.append(name)
            log.warning("밸류맵 시딩 실패 %s(%s): %s", name, code, e)
            continue
        ws.conn.executemany(
            "INSERT OR IGNORE INTO vum_pnu(pnu, first_seen_at) VALUES (?,?)",
            [(str(g["pnu"]), now_ts) for g in contents if g.get("pnu")])
        ws.conn.commit()
        total += len(contents)
        time.sleep(sleep_sec)
    if failed:
        raise RuntimeError("밸류맵 시딩 실패 구: " + ",".join(failed))
    ws.set_state("vum_pnu_seeded", now_ts)
    n = ws.conn.execute("SELECT COUNT(*) FROM vum_pnu").fetchone()[0]
    log.info("밸류맵 시딩 완료: 구 %d, 그룹 %d, 주소 %d", len(gus), total, n)
    return {"ok": True, "gus": len(gus), "groups": total, "pnu_total": n}


def _stale(last: str | None, now_ts: str, gap_min: int) -> bool:
    """마지막 성공 조회가 없거나 gap_min 분보다 오래됐으면 True."""
    if not last:
        return True
    fmt = "%Y-%m-%d %H:%M:%S"
    return datetime.strptime(now_ts, fmt) - datetime.strptime(last, fmt) > timedelta(minutes=gap_min)


MAX_FAIL_STREAK = 3   # 연속 이만큼 구가 실패하면(시간초과 등 403이 아닌 차단 모양) 이번 회차를 접는다


def scan(ws, gus, size: int, now_ts: str, gap_min: int = 60, sleep_sec: float = 1.0,
         interval_min: int = 0, block_pause_min: int = 60, budget_sec: float = 90) -> dict:
    """ws: watch.WatchStore. 알림은 ws.add_alert 로 큐에 넣는다.

    구마다 마지막 성공 조회가 gap_min 분보다 오래됐으면 그 구만 GAP_SIZE 건을 본다(실패한 구는
    성공할 때까지 넓게 본다).

    '새 주소' = 지금까지 한 번도 본 적 없는 pnu. 그룹 id 는 광고가 갱신될 때마다 새로 붙어 신규 판정에
    쓸 수 없다. 시딩(`--vum-seed`)이 끝나기 전에는 이력이 불완전하므로 기록만 하고 알리지 않는다.
    네이버와 달리 워밍업(긴 공백 뒤 첫 틱)이 없다: 여기서 pnu 를 기록하고 알리지 않으면 다시는
    알려지지 않는다. 한꺼번에 많이 쌓이면 대기열이 max_alerts_per_tick 씩 나눠 내보낸다.

    호출 빈도: 직전 조회 시도가 interval_min 분 안이면 건너뛴다(0 이면 매번). 403/429 를 받으면
    남은 구를 부르지 않고 멈춘 뒤 block_pause_min 분 쉰다. 쉬는 동안에는 요청을 한 건도 보내지 않는다.
    budget_sec 이 지나거나 MAX_FAIL_STREAK 구가 연달아 실패해도 이번 회차를 접는다(네이버 결과까지
    240초 안에 돌려줘야 한다). 못 본 구는 마지막 성공이 오래됐으니 다음 회차에 넓게 본다.
    """
    ws.conn.executescript(SCHEMA)
    seeded = bool(ws.get_state("vum_pnu_seeded"))
    idle = {"vum_new": 0, "vum_added": 0, "vum_queued": 0, "vum_failed": 0, "vum_seeded": seeded}
    until = ws.get_state("vum_blocked_until")
    if until and now_ts < until:
        log.info("밸류맵 차단 휴식 중(%s까지) — 건너뜀", until)
        return {**idle, "vum_error": f"밸류맵 차단 휴식 중({until[11:16]}까지)"}
    last_try = ws.get_state("vum_last_try_at")
    # 5분 틱이 몇 초씩 밀려도 30분 주기가 35분으로 늘지 않게 1분 여유를 둔다
    if interval_min > 0 and not _stale(last_try, now_ts, interval_min - 1):
        return {**idle, "vum_skipped": f"interval {interval_min}m"}
    ws.set_state("vum_last_try_at", now_ts)
    known = {r[0] for r in ws.conn.execute("SELECT pnu FROM vum_pnu")}
    new_groups: list[dict] = []
    skipped_old = 0
    found: set[str] = set()
    failed = 0
    ok: list[str] = []
    blocked: VumBlocked | None = None
    streak = 0
    # 조회 주기가 공백 기준보다 길면 매번 넓게(구당 200건) 보게 되므로 기준을 주기보다 넉넉히 잡는다
    wide_gap = max(gap_min, interval_min * 2)
    t0 = time.monotonic()
    for code, name in gus:
        if (ok or failed) and time.monotonic() - t0 > budget_sec:
            log.warning("밸류맵 조회 시간 %d초 초과 — 남은 구는 다음 회차에", budget_sec)
            break
        wide = _stale(ws.get_state(f"vum_ok:{code}"), now_ts, wide_gap)
        try:
            contents = fetch_gu(code, max(size, GAP_SIZE) if wide else size)
        except VumBlocked as e:
            blocked = e
            break   # IP 단위 차단이라 다른 구도 똑같이 막힌다. 더 부르면 차단만 길어진다
        except Exception as e:  # noqa: BLE001
            failed += 1
            streak += 1
            log.warning("밸류맵 조회 실패 %s(%s): %s", name, code, e)
            if streak >= MAX_FAIL_STREAK:
                log.warning("밸류맵 %d구 연속 실패 — 이번 회차 중단", streak)
                break
            continue
        streak = 0
        ok.append(code)
        for g in contents:
            pnu = str(g.get("pnu", ""))
            if not pnu or pnu in found:
                continue
            found.add(pnu)
            if pnu in known:
                skipped_old += 1   # 이미 광고가 있던 주소 — 광고 갱신/추가일 뿐 새 주소 아님
            else:
                new_groups.append(g)
        time.sleep(sleep_sec)
    pause_note = ""
    if blocked:
        fmt = "%Y-%m-%d %H:%M:%S"
        until = (datetime.strptime(now_ts, fmt) + timedelta(minutes=block_pause_min)).strftime(fmt)
        ws.set_state("vum_blocked_until", until)
        log.error("밸류맵 차단 추정(%s) — %s까지 요청 중단", blocked, until)
        pause_note = f"밸류맵 차단(HTTP {blocked.status}) — {until[11:16]}까지 쉼"
    elif failed and not ok:
        raise RuntimeError(f"밸류맵 조회 실패({failed}구 시도, 성공 0)")
    ws.conn.executemany("INSERT OR IGNORE INTO vum_pnu(pnu, first_seen_at) VALUES (?,?)",
                        [(p, now_ts) for p in found])
    ws.conn.commit()
    queued = 0
    if seeded:
        for g in new_groups:
            ws.add_alert("vum_new", str(g["pnu"]), format_message(g), now_ts)
            queued += 1
    for code in ok:
        ws.set_state(f"vum_ok:{code}", now_ts)
    log.info("밸류맵 스캔: 구 %d(성공 %d, 실패 %d), 새 주소 %d, 기존 주소(제외) %d, 알림 %d%s%s",
             len(gus), len(ok), failed, len(new_groups), skipped_old, queued,
             "" if seeded else " (시딩 전 — 알림 보류)", f" ({pause_note})" if pause_note else "")
    out = {"vum_new": len(new_groups), "vum_added": 0,
           "vum_queued": queued, "vum_failed": failed, "vum_seeded": seeded}
    if pause_note:
        out["vum_error"] = pause_note
    return out

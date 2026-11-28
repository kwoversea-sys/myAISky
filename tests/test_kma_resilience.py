"""KMA 호출 장애 시나리오 회귀 테스트 (외부 네트워크 없음, requests.get 을 mock).

실행 (프로젝트 루트):  python -m unittest tests.test_kma_resilience -v
실제 backend/weather_logs.db 는 건드리지 않고 임시 DB 를 사용한다.
"""

import asyncio
import gc
import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import requests

import backend.main as m

FAKE_KEY = "TESTKEY+abc/123=="          # 디코딩 키 형태 (인코딩 시 %2B %2F %3D 포함)
FAKE_KEY_ENC = "TESTKEY%2Babc%2F123%3D%3D"

XML_AUTH_ERR = (
    "<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
    "<returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg>"
    "<returnReasonCode>30</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>")


def make_resp(status=200, payload=None, text=None, ctype="application/json"):
    r = requests.models.Response()
    r.status_code = status
    body = text if text is not None else json.dumps(payload)
    r._content = body.encode("utf-8")
    r.headers["content-type"] = ctype
    r.url = f"{m.KMA_BASE}/getUltraSrtNcst?serviceKey={FAKE_KEY_ENC}&nx=55&ny=127"
    return r


def kma_json(code="00", msg="NORMAL_SERVICE", items=None):
    body = {"response": {"header": {"resultCode": code, "resultMsg": msg}}}
    if items is not None:
        body["response"]["body"] = {"items": {"item": items} if items != "" else ""}
    return body


NCST_ITEMS = [{"category": c, "obsrValue": v} for c, v in
              [("T1H", "9.0"), ("REH", "39"), ("WSD", "4.9"), ("RN1", "0"), ("PTY", "0")]]
FCST_ITEMS = [{"category": "SKY", "fcstDate": "20261128", "fcstTime": "1400", "fcstValue": "1"},
              {"category": "T1H", "fcstDate": "20261128", "fcstTime": "1400", "fcstValue": "9.5"}]


def router(ncst, fcst=None):
    """operation 별 응답. ncst 는 Response / Exception / list(순차) 가능."""
    seq = list(ncst) if isinstance(ncst, list) else None

    def get(url, params=None, timeout=None):
        if "getUltraSrtFcst" in url:
            return fcst or make_resp(payload=kma_json(items=FCST_ITEMS))
        item = seq.pop(0) if seq is not None else ncst
        if isinstance(item, Exception):
            raise item
        return item
    return get


class KMAResilienceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.patches = [
            mock.patch.object(m, "DB_PATH", Path(self.tmp.name) / "test.db"),
            mock.patch.object(m, "KMA_SERVICE_KEY", FAKE_KEY),
        ]
        for p in self.patches:
            p.start()
        m.init_db()
        m._cache.clear()
        m._kma_backoff.clear()
        m.AGENT_LOGS.clear()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        m._cache.clear()
        m._kma_backoff.clear()
        gc.collect()   # sqlite 연결 해제 (Windows 파일 잠금)
        self.tmp.cleanup()

    def get_mock(self, ncst, fcst=None):
        return mock.patch("backend.main.requests.get", side_effect=router(ncst, fcst))

    def logs_text(self):
        return "\n".join(l.message for l in m.AGENT_LOGS)

    def seed_db(self, temp=7.5, ts="2026-11-28 10:00"):
        m.save_weather_log(m.WeatherData(
            city="Seoul", latitude=0, longitude=0, nx=m.KMA_NX, ny=m.KMA_NY, temperature=temp,
            humidity=50, wind_speed=1, precipitation=0, condition="흐림", source=m.KMA_SOURCE,
            observed_at=ts, fetched_at=ts))

    # --- 1. 정상 ---------------------------------------------------------
    def test_normal_json(self):
        with self.get_mock(make_resp(payload=kma_json(items=NCST_ITEMS))):
            w = m.collect_weather()
        self.assertEqual(w.temperature, 9.0)
        self.assertEqual(w.humidity, 39.0)
        self.assertEqual(w.condition, "맑음")
        self.assertEqual(w.source, m.KMA_SOURCE)
        self.assertFalse(w.stale)
        self.assertIsNone(w.stale_reason)
        self.assertEqual(m.count_weather_logs(), 1)

    # --- 2. HTTP 403 -----------------------------------------------------
    def test_http_403_no_retry(self):
        with self.get_mock(make_resp(403, text="Forbidden", ctype="text/plain")) as g:
            with self.assertRaises(m.KMAError) as cm:
                m.fetch_kma_ultra_ncst(55, 127)
        self.assertEqual(cm.exception.code, "HTTP403")
        self.assertEqual(g.call_count, 1)          # 인증 오류는 재시도 안 함

    def test_http_403_with_xml_reason(self):
        with self.get_mock(make_resp(403, text=XML_AUTH_ERR, ctype="text/xml")):
            with self.assertRaises(m.KMAError) as cm:
                m.fetch_kma_ultra_ncst(55, 127)
        self.assertEqual(cm.exception.code, "30")

    # --- 3. XML 인증 에러 (HTTP 200) ---------------------------------------
    def test_xml_auth_error(self):
        with self.get_mock(make_resp(200, text=XML_AUTH_ERR, ctype="text/xml")) as g:
            with self.assertRaises(m.KMAError) as cm:
                m.fetch_kma_ultra_ncst(55, 127)
        self.assertEqual(cm.exception.code, "30")
        self.assertIn("SERVICE_KEY_IS_NOT_REGISTERED_ERROR", str(cm.exception))
        self.assertEqual(g.call_count, 1)

    # --- 4. NO_DATA 후 이전 시각 성공 -------------------------------------
    def test_no_data_then_previous_hour(self):
        seq = [make_resp(payload=kma_json("03", "NO_DATA")),
               make_resp(payload=kma_json(items=NCST_ITEMS))]
        now = datetime(2026, 11, 28, 13, 15)
        with self.get_mock(seq) as g:
            d = m.fetch_kma_ultra_ncst(55, 127, now=now)
        self.assertEqual(g.call_count, 2)
        self.assertEqual(d["observed"], datetime(2026, 11, 28, 12, 0))
        self.assertEqual(g.call_args_list[1].kwargs["params"]["base_time"], "1200")

    def test_no_data_exhausted(self):
        with self.get_mock(make_resp(payload=kma_json("03", "NO_DATA"))) as g:
            with self.assertRaises(m.KMAError) as cm:
                m.fetch_kma_ultra_ncst(55, 127)
        self.assertEqual(cm.exception.code, "03")
        self.assertEqual(g.call_count, 3)

    # --- 5. 깨진 JSON / 필드 누락 -----------------------------------------
    def test_malformed_payloads_normalized(self):
        cases = {
            "broken json": make_resp(text="{not json", ctype="application/json"),
            "no response key": make_resp(payload={"foo": 1}),
            "no body": make_resp(payload=kma_json()),
            "items empty string": make_resp(payload=kma_json(items="")),
            "items empty list": make_resp(payload=kma_json(items=[])),
            "T1H missing": make_resp(payload=kma_json(items=[{"category": "REH", "obsrValue": "40"}])),
            "T1H not number": make_resp(payload=kma_json(items=[{"category": "T1H", "obsrValue": "-"}])),
            "item missing keys": make_resp(payload=kma_json(items=[{"x": 1}])),
        }
        for name, resp in cases.items():
            with self.subTest(name), self.get_mock(resp) as g:
                with self.assertRaises(m.KMAError) as cm:
                    m.fetch_kma_ultra_ncst(55, 127)
                self.assertEqual(cm.exception.code, "PARSE", name)
                self.assertEqual(g.call_count, 1, name)

    def test_optional_fields_missing_become_none(self):
        items = [{"category": "T1H", "obsrValue": "3.2"}, {"category": "REH", "obsrValue": ""}]
        with self.get_mock(make_resp(payload=kma_json(items=items))):
            d = m.fetch_kma_ultra_ncst(55, 127)
        self.assertEqual(d["temperature"], 3.2)
        self.assertIsNone(d["humidity"])
        self.assertIsNone(d["wind_speed"])
        self.assertEqual(d["precipitation"], 0.0)

    # --- 6. 타임아웃 ------------------------------------------------------
    def test_timeout(self):
        exc = requests.exceptions.ConnectTimeout(
            f"Max retries exceeded with url: /getUltraSrtNcst?serviceKey={FAKE_KEY_ENC}&nx=55")
        with self.get_mock(exc) as g:
            with self.assertRaises(m.KMAError) as cm:
                m.fetch_kma_ultra_ncst(55, 127)
        self.assertEqual(cm.exception.code, "NETWORK")
        self.assertEqual(g.call_count, 1)
        self.assertNotIn(FAKE_KEY_ENC, str(cm.exception))

    # --- 7. KMA 실패 → DB stale 폴백 --------------------------------------
    def test_db_stale_fallback(self):
        self.seed_db(temp=7.5, ts="2026-11-28 10:00")
        with self.get_mock(make_resp(403, text="Forbidden", ctype="text/plain")):
            w = m.collect_weather()
        self.assertTrue(w.stale)
        self.assertEqual(w.temperature, 7.5)
        self.assertEqual(w.observed_at, "2026-11-28 10:00")
        self.assertEqual(w.source, m.KMA_SOURCE)
        self.assertIn("HTTP 403", w.stale_reason)
        self.assertIn("DB 최근 관측(2026-11-28 10:00", self.logs_text())

    def test_memory_cache_fallback_preferred(self):
        with self.get_mock(make_resp(payload=kma_json(items=NCST_ITEMS))):
            ok = m.collect_weather()
        with self.get_mock(make_resp(500, text="err", ctype="text/plain")):
            w = m.collect_weather(force=True)
        self.assertTrue(w.stale)
        self.assertEqual(w.temperature, ok.temperature)
        self.assertEqual(w.sky, "맑음")              # 캐시값이라 하늘상태/트렌드 유지
        self.assertFalse(m._cache[(m.KMA_NX, m.KMA_NY, m.DEFAULT_CITY)][1].stale)  # 캐시 원본 불변

    # --- 8. DB 도 비었을 때 503 -------------------------------------------
    def test_503_when_no_data(self):
        with self.get_mock(make_resp(403, text="Forbidden", ctype="text/plain")):
            with self.assertRaises(m.WeatherUnavailable) as cm:
                m.collect_weather()
        resp = asyncio.run(m._weather_unavailable(None, cm.exception))
        self.assertEqual(resp.status_code, 503)
        body = json.loads(resp.body)
        self.assertEqual(body["source"], m.KMA_SOURCE)
        self.assertIn("HTTP 403", body["detail"])

    # --- 9. 백오프 동안 KMA 재호출 안 함 -----------------------------------
    def test_backoff_prevents_hammering(self):
        self.seed_db()
        with self.get_mock(make_resp(200, text=XML_AUTH_ERR, ctype="text/xml")) as g:
            for _ in range(10):
                w = m.collect_weather(force=True)
                self.assertTrue(w.stale)
        self.assertEqual(g.call_count, 1)
        until, _ = m._kma_backoff[(m.KMA_NX, m.KMA_NY)]
        self.assertGreater(until - time.time(), m.KMA_BACKOFF_AUTH - 5)   # 인증 오류 → 긴 백오프

    def test_backoff_durations_and_recovery(self):
        self.assertEqual(m._kma_backoff_seconds("30"), m.KMA_BACKOFF_AUTH)
        self.assertEqual(m._kma_backoff_seconds("HTTP403"), m.KMA_BACKOFF_AUTH)
        self.assertEqual(m._kma_backoff_seconds("22"), m.KMA_BACKOFF_QUOTA)
        self.assertEqual(m._kma_backoff_seconds("NETWORK"), m.KMA_BACKOFF_DEFAULT)
        self.seed_db()
        with self.get_mock(requests.exceptions.ReadTimeout("timeout")):
            m.collect_weather()
        # 백오프 만료 후에는 다시 호출하고 성공하면 백오프 해제
        key = (m.KMA_NX, m.KMA_NY)
        m._kma_backoff[key] = (time.time() - 1, m._kma_backoff[key][1])
        with self.get_mock(make_resp(payload=kma_json(items=NCST_ITEMS))) as g:
            w = m.collect_weather(force=True)
        self.assertFalse(w.stale)
        self.assertGreaterEqual(g.call_count, 1)
        self.assertNotIn(key, m._kma_backoff)

    # --- 10. 로그에 serviceKey 미노출 -------------------------------------
    def test_service_key_never_logged(self):
        self.seed_db()
        failures = [
            requests.exceptions.ConnectionError(
                f"HTTPSConnectionPool: url: /getUltraSrtNcst?serviceKey={FAKE_KEY_ENC}&pageNo=1"),
            requests.exceptions.HTTPError(f"403 for url: ...?serviceKey={FAKE_KEY}&nx=55"),
            make_resp(200, text=f"<html>echo serviceKey={FAKE_KEY_ENC}</html>", ctype="text/html"),
        ]
        for f in failures:
            m._kma_backoff.clear()
            m._cache.clear()
            with self.get_mock(f):
                w = m.collect_weather()
            for text in (self.logs_text(), w.stale_reason or ""):
                self.assertNotIn(FAKE_KEY, text)
                self.assertNotIn(FAKE_KEY_ENC, text)
                self.assertNotIn("TESTKEY", text)
        self.assertIn("serviceKey=***", self.logs_text())

    # --- 기타: 예보 실패는 실황에 영향 없음, 스케줄러는 예외에 죽지 않음 -----
    def test_forecast_failure_is_non_fatal(self):
        with self.get_mock(make_resp(payload=kma_json(items=NCST_ITEMS)),
                           fcst=make_resp(payload=kma_json(items=""))):
            w = m.collect_weather()
        self.assertFalse(w.stale)
        self.assertEqual(w.condition, "강수 없음")

    def test_scheduler_survives_exceptions(self):
        calls = {"n": 0}

        def boom(**_):
            calls["n"] += 1
            raise RuntimeError("unexpected")

        async def run():
            with mock.patch.object(m, "collect_weather", boom), \
                 mock.patch.object(m, "COLLECT_INTERVAL", 0):
                task = asyncio.create_task(m._collector_loop())
                while calls["n"] < 3:
                    await asyncio.sleep(0.01)
                self.assertFalse(task.done())
                task.cancel()
        asyncio.run(run())
        self.assertIn("자동 수집 실패", self.logs_text())


if __name__ == "__main__":
    unittest.main()

"""/api/weather 캐시 폴백 및 기상청 예외 처리 테스트.

- 외부 네트워크 없이 동작한다 (httpx.MockTransport 로 기상청 응답을 모킹).
- DB_PATH 를 임시 파일로 패치하므로 backend/weather_logs.db 를 건드리지 않는다.
- lifespan(자동 수집 루프)을 실행하지 않고 get_weather() 코루틴을 직접 호출한다.

실행 (프로젝트 루트에서):
    python -m unittest discover -s tests -v
"""

import asyncio
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from backend import main as m  # noqa: E402

REAL_ASYNC_CLIENT = httpx.AsyncClient  # 패치 전 원본 보관
TEST_KEY = "TEST_ONLY_KEY_NOT_REAL"
SOURCE = "Korea Meteorological Administration (KMA)"

NCST_OK = {"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL_SERVICE"},
           "body": {"items": {"item": [
               {"category": "T1H", "obsrValue": "-3.5", "baseDate": "20261128", "baseTime": "1200"},
               {"category": "PTY", "obsrValue": "0", "baseDate": "20261128", "baseTime": "1200"},
           ]}}}}
FCST_OK = {"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL_SERVICE"},
           "body": {"items": {"item": [
               {"category": "SKY", "fcstValue": "3", "fcstDate": "20261128", "fcstTime": "1300"},
           ]}}}}


def ok_responder(request):
    if request.url.path.endswith("/getUltraSrtNcst"):
        return httpx.Response(200, json=NCST_OK)
    return httpx.Response(200, json=FCST_OK)


def status_responder(code):
    def responder(request):
        return httpx.Response(code, text="<OpenAPI_ServiceResponse>denied</OpenAPI_ServiceResponse>")
    return responder


def network_error_responder(request):
    raise httpx.ConnectError("connection refused", request=request)


def items_responder(items_value):
    """resultCode 는 정상(00)이지만 items 값만 바꾼 응답."""
    def responder(request):
        return httpx.Response(200, json={"response": {
            "header": {"resultCode": "00", "resultMsg": "NORMAL_SERVICE"},
            "body": {"items": items_value}}})
    return responder


def missing_t1h_responder(request):
    return httpx.Response(200, json={"response": {
        "header": {"resultCode": "00", "resultMsg": "NORMAL_SERVICE"},
        "body": {"items": {"item": [
            {"category": "PTY", "obsrValue": "0", "baseDate": "20261128", "baseTime": "1200"},
        ]}}}})


class WeatherFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="myaisky_test_")
        self.db = Path(self.tmpdir) / "test_weather_logs.db"
        self._patches = [
            mock.patch.object(m, "DB_PATH", self.db),
            mock.patch.object(m, "KMA_SERVICE_KEY", TEST_KEY),
            mock.patch.object(m, "KMA_RETRY_BACKOFF", 0),  # 재시도 대기 제거
        ]
        for p in self._patches:
            p.start()
        m.init_db()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # -- helpers -----------------------------------------------------------
    def seed(self, temperature, condition, timestamp):
        m.save_weather(temperature, condition, timestamp)

    def row_count(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT COUNT(*) FROM weather_logs").fetchone()[0]

    def call_get_weather(self, responder):
        """responder 로 기상청 응답을 모킹하고 /api/weather 를 호출한다.

        반환: (결과 dict 또는 None, HTTPException 또는 None, 기상청 요청 경로 목록)
        """
        calls = []

        def handler(request):
            calls.append(request.url.path)
            return responder(request)

        def factory(*args, **kwargs):
            kwargs.pop("transport", None)
            return REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler))

        result, error = None, None
        with mock.patch.object(m.httpx, "AsyncClient", factory):
            try:
                result = asyncio.run(m.get_weather())
            except HTTPException as exc:
                error = exc
        return result, error, calls

    # -- tests: 403 / 캐시 폴백 -------------------------------------------
    def test_a_403_is_not_retried_and_falls_back(self):
        """a) 403 은 재시도 없이(호출 1회) 폴백 경로로 간다."""
        self.seed(8.8, "맑음", "2026-11-28T12:00:00+09:00")
        result, error, calls = self.call_get_weather(status_responder(403))
        self.assertIsNone(error)
        self.assertEqual(len(calls), 1, "403 은 재시도하면 안 된다")
        self.assertTrue(result["cached"])
        self.assertTrue(result["stale"])

    def test_b_db_row_returns_cached_200_with_flags(self):
        """b) DB 에 행이 있으면 cached=true, stale=true 로 정상 반환(예외 없음)."""
        self.seed(7.2, "비", "2026-11-28T11:00:00+09:00")
        self.seed(8.8, "맑음", "2026-11-28T12:00:00+09:00")
        result, error, _ = self.call_get_weather(status_responder(403))
        self.assertIsNone(error)
        self.assertIs(result["cached"], True)
        self.assertIs(result["stale"], True)
        self.assertEqual(result["timestamp"], "2026-11-28T12:00:00+09:00")  # 최신 행
        self.assertEqual(result["temperature"], 8.8)
        self.assertEqual(result["condition"], "맑음")
        self.assertEqual(result["source"], SOURCE)
        self.assertTrue(result["error"])

    def test_c_empty_db_returns_error(self):
        """c) DB 가 비어 있으면 에러 상태코드를 반환한다."""
        result, error, _ = self.call_get_weather(status_responder(403))
        self.assertIsNone(result)
        self.assertIsNotNone(error)
        self.assertEqual(error.status_code, 502)

    def test_c2_error_detail_does_not_leak_key(self):
        """c-보강) 에러 detail 과 폴백 error 에 serviceKey 값이 포함되지 않는다."""
        _, error, _ = self.call_get_weather(status_responder(403))
        self.assertNotIn(TEST_KEY, str(error.detail))
        self.assertIn("활용신청", error.detail)

        self.seed(8.8, "맑음", "2026-11-28T12:00:00+09:00")
        result, _, _ = self.call_get_weather(status_responder(403))
        self.assertNotIn(TEST_KEY, result["error"])

    def test_d_fallback_does_not_insert(self):
        """d) 폴백 시 DB 행 수가 변하지 않는다."""
        self.seed(8.8, "맑음", "2026-11-28T12:00:00+09:00")
        before = self.row_count()
        self.call_get_weather(status_responder(403))
        self.call_get_weather(network_error_responder)
        self.assertEqual(self.row_count(), before)

    def test_e_success_stores_and_has_no_cached_flag(self):
        """e) 정상 응답은 기존처럼 저장되고 cached 필드가 없거나 false 이다."""
        result, error, calls = self.call_get_weather(ok_responder)
        self.assertIsNone(error)
        self.assertEqual(len(calls), 2)  # 초단기실황 + 초단기예보(PTY=0)
        self.assertFalse(result.get("cached", False))
        self.assertFalse(result.get("stale", False))
        self.assertEqual(result["temperature"], -3.5)
        self.assertEqual(result["condition"], "구름많음")  # SKY=3
        self.assertEqual(result["timestamp"], "2026-11-28T12:00:00+09:00")
        self.assertEqual(result["source"], SOURCE)
        self.assertEqual(self.row_count(), 1)

        # 같은 timestamp 재조회 시 UNIQUE 로 중복 저장되지 않는다.
        self.call_get_weather(ok_responder)
        self.assertEqual(self.row_count(), 1)

    def test_f_missing_key_falls_back(self):
        """f) KMA_SERVICE_KEY 미설정(RuntimeError)이면 폴백 처리된다. 기상청 호출은 나가지 않는다."""
        self.seed(8.8, "맑음", "2026-11-28T12:00:00+09:00")
        with mock.patch.object(m, "KMA_SERVICE_KEY", ""):
            result, error, calls = self.call_get_weather(ok_responder)
        self.assertIsNone(error)
        self.assertEqual(calls, [])
        self.assertTrue(result["cached"])
        self.assertTrue(result["stale"])

    def test_f2_missing_key_empty_db_returns_500(self):
        """f-보강) 키 미설정 + DB 비어 있음 이면 기존처럼 500."""
        with mock.patch.object(m, "KMA_SERVICE_KEY", ""):
            result, error, _ = self.call_get_weather(ok_responder)
        self.assertIsNone(result)
        self.assertEqual(error.status_code, 500)

    # -- tests: 재시도 / 기타 예외 경로 ----------------------------------
    def test_g_transient_5xx_retries_twice_then_falls_back(self):
        """g) 5xx 는 최대 2회 재시도(총 3회 호출) 후 폴백한다."""
        self.seed(8.8, "맑음", "2026-11-28T12:00:00+09:00")
        result, error, calls = self.call_get_weather(status_responder(503))
        self.assertIsNone(error)
        self.assertEqual(len(calls), 3)
        self.assertTrue(result["cached"])

    def test_g2_network_error_retries_twice_then_falls_back(self):
        """g-보강) 네트워크 오류도 최대 2회 재시도 후 폴백한다."""
        self.seed(8.8, "맑음", "2026-11-28T12:00:00+09:00")
        result, error, calls = self.call_get_weather(network_error_responder)
        self.assertIsNone(error)
        self.assertEqual(len(calls), 3)
        self.assertTrue(result["cached"])

    def test_h_empty_items_string_falls_back(self):
        """h) resultCode 00 이지만 items 가 빈 문자열이면 TypeError 대신 폴백한다."""
        self.seed(8.8, "맑음", "2026-11-28T12:00:00+09:00")
        result, error, _ = self.call_get_weather(items_responder(""))
        self.assertIsNone(error)
        self.assertTrue(result["cached"])

    def test_i_missing_t1h_falls_back(self):
        """i) 필수 카테고리 T1H 가 없으면 폴백한다."""
        self.seed(8.8, "맑음", "2026-11-28T12:00:00+09:00")
        result, error, _ = self.call_get_weather(missing_t1h_responder)
        self.assertIsNone(error)
        self.assertTrue(result["cached"])
        self.assertEqual(result["temperature"], 8.8)  # DB 값 그대로

    def test_j_non_json_200_body_falls_back(self):
        """j) 200 이지만 JSON 이 아니면 ValueError 를 폴백으로 처리한다."""
        self.seed(8.8, "맑음", "2026-11-28T12:00:00+09:00")
        result, error, _ = self.call_get_weather(
            lambda req: httpx.Response(200, text="<html>error</html>"))
        self.assertIsNone(error)
        self.assertTrue(result["cached"])


if __name__ == "__main__":
    unittest.main()

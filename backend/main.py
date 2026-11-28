"""myAISky backend - 기상청 단기예보 API 연동 + SQLite 적재 + 대시보드 서빙.

실행 (프로젝트 루트에서):
    run.bat                                   # Windows: 더블클릭 또는 실행
    uvicorn backend.main:app --reload         # 직접 실행

환경변수:
    KMA_SERVICE_KEY       : 공공데이터포털 인증키 (Decoding 키). 필수.
    WEATHER_POLL_SECONDS  : 자동 수집 주기(초). 기본 600.
"""

import asyncio
import logging
import os
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------
KST = timezone(timedelta(hours=9))

KMA_BASE_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"
KMA_SERVICE_KEY = os.environ.get("KMA_SERVICE_KEY", "")

# 서울 격자 좌표 (고정)
SEOUL_NX = 55
SEOUL_NY = 127
LOCATION_NAME = "서울"

BASE_DIR = Path(__file__).resolve().parent          # backend/
FRONTEND_DIR = BASE_DIR.parent / "frontend"         # frontend/
DB_PATH = BASE_DIR / "weather_logs.db"              # backend/weather_logs.db (없으면 자동 생성)

POLL_SECONDS = int(os.environ.get("WEATHER_POLL_SECONDS", "600"))

# 기상청 재시도: 일시 장애(네트워크/타임아웃/5xx)만 최대 2회. 인증 거부(401/403)는 재시도하지 않는다.
KMA_MAX_RETRIES = 2
KMA_RETRY_BACKOFF = 1.0  # 재시도 대기(초) = 값 * 시도 번호

# 강수형태(PTY) 코드 -> 설명
PTY_LABEL = {1: "비", 2: "비/눈", 3: "눈", 5: "빗방울", 6: "빗방울/눈날림", 7: "눈날림"}
# 하늘상태(SKY) 코드 -> 설명
SKY_LABEL = {1: "맑음", 3: "구름많음", 4: "흐림"}

log = logging.getLogger("myaisky")
logging.basicConfig(level=logging.INFO)
# httpx 는 요청 URL(serviceKey 포함)을 INFO 로 남기므로 로그에서 숨긴다.
logging.getLogger("httpx").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# SQLite  (테이블: weather_logs (id, temperature, condition, timestamp))
# ---------------------------------------------------------------------------
def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """DB 파일과 테이블이 없으면 생성한다. 이미 있으면 아무 것도 하지 않는다."""
    with closing(_connect()) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS weather_logs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                temperature REAL    NOT NULL,        -- 기온 (℃)
                condition   TEXT    NOT NULL,        -- 날씨 상태 (예: 맑음, 비)
                timestamp   TEXT    NOT NULL UNIQUE  -- 관측 시각 (ISO 8601, KST)
            )
            """
        )
        conn.commit()


def save_weather(temperature: float, condition: str, timestamp: str) -> bool:
    """관측값을 INSERT한다. 같은 timestamp가 이미 있으면 저장하지 않고 False를 반환한다.

    값은 모두 바인딩 파라미터(?)로 전달해 SQL 인젝션을 막는다.
    """
    with closing(_connect()) as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO weather_logs (temperature, condition, timestamp) "
            "VALUES (?, ?, ?)",
            (temperature, condition, timestamp),
        )
        conn.commit()
        return cur.rowcount == 1


def query_history(limit: int, offset: int) -> list[dict]:
    """최신순으로 기록을 조회한다."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT id, temperature, condition, timestamp FROM weather_logs "
            "ORDER BY timestamp DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    return [dict(r) for r in rows]


def latest_cached_weather(reason: str) -> dict | None:
    """DB의 가장 최근 관측 1건을 폴백 응답 형식으로 반환한다. 없거나 읽기에 실패하면 None.

    DB에 쓰지 않는다(폴백 결과를 가짜 관측으로 적재하지 않기 위함).
    """
    try:
        with closing(_connect()) as conn:
            row = conn.execute(
                "SELECT temperature, condition, timestamp FROM weather_logs "
                "ORDER BY timestamp DESC LIMIT 1"
            ).fetchone()
    except sqlite3.Error as exc:
        log.warning("캐시 조회 실패: %s", exc)
        return None
    if row is None:
        return None
    return {
        "location": LOCATION_NAME,
        "nx": SEOUL_NX,
        "ny": SEOUL_NY,
        "timestamp": row["timestamp"],
        "temperature": row["temperature"],
        "condition": row["condition"],
        "source": "Korea Meteorological Administration (KMA)",
        "cached": True,
        "stale": True,
        "error": reason,
    }


# ---------------------------------------------------------------------------
# 기상청 API
# ---------------------------------------------------------------------------
def _kma_base_datetime(now: datetime) -> tuple[str, str]:
    """초단기실황(getUltraSrtNcst)은 매시 정각 기준, 매시 40분 이후 제공된다."""
    t = now if now.minute >= 40 else now - timedelta(hours=1)
    return t.strftime("%Y%m%d"), t.strftime("%H00")


def _kma_fcst_base_datetime(now: datetime) -> tuple[str, str]:
    """초단기예보(getUltraSrtFcst)는 매시 30분 기준, 매시 45분 이후 제공된다."""
    t = now if now.minute >= 45 else now - timedelta(hours=1)
    return t.strftime("%Y%m%d"), t.strftime("%H30")


class KmaError(Exception):
    """기상청 조회 실패(상위 장애). 메시지에는 serviceKey(요청 URL)를 포함하지 않는다. DB 미기록 시 502."""


class KmaAuthError(KmaError):
    """인증키 거부(401/403). 재시도하지 않는다."""


async def _kma_request(client: httpx.AsyncClient, url: str, query: dict) -> httpx.Response:
    """기상청 GET. 일시 장애(네트워크/타임아웃/5xx)만 KMA_MAX_RETRIES 회까지 재시도한다.

    예외 메시지에 요청 URL을 넣지 않는다(URL에 serviceKey가 들어 있기 때문).
    """
    for attempt in range(KMA_MAX_RETRIES + 1):
        try:
            resp = await client.get(url, params=query, timeout=10)
        except httpx.TransportError as exc:
            reason = f"네트워크 오류({type(exc).__name__})"
        else:
            if resp.status_code in (401, 403):
                raise KmaAuthError(
                    f"기상청 인증 거부(HTTP {resp.status_code}): 인증키(KMA_SERVICE_KEY) 설정 "
                    "또는 공공데이터포털 활용신청 승인 상태를 확인하세요."
                )
            if resp.status_code < 400:
                return resp
            if resp.status_code < 500:
                raise KmaError(f"기상청 HTTP {resp.status_code} 응답")
            reason = f"기상청 서버 오류(HTTP {resp.status_code})"
        if attempt == KMA_MAX_RETRIES:
            raise KmaError(f"{reason}, 재시도 {KMA_MAX_RETRIES}회 후 실패")
        await asyncio.sleep(KMA_RETRY_BACKOFF * (attempt + 1))
    raise KmaError("기상청 요청 실패")  # 루프 내에서 항상 return 또는 raise 되므로 도달하지 않음


async def _kma_get(client: httpx.AsyncClient, operation: str, params: dict) -> list[dict]:
    """KMA 공통 호출. 성공 시 items 목록을 반환하고, 실패 시 예외를 던진다."""
    if not KMA_SERVICE_KEY:
        raise RuntimeError("환경변수 KMA_SERVICE_KEY 가 설정되지 않았습니다.")

    query = {
        "serviceKey": KMA_SERVICE_KEY,
        "pageNo": 1,
        "numOfRows": 100,
        "dataType": "JSON",
        "nx": SEOUL_NX,
        "ny": SEOUL_NY,
        **params,
    }
    resp = await _kma_request(client, f"{KMA_BASE_URL}/{operation}", query)
    body = resp.json()["response"]
    header = body["header"]
    if header["resultCode"] != "00":
        raise KmaError(f"KMA 오류 {header['resultCode']}: {header['resultMsg']}")
    items = body["body"]["items"]
    if not isinstance(items, dict) or not items.get("item"):
        raise KmaError("기상청 응답 items 가 비어 있습니다.")
    return items["item"]


async def fetch_current_weather() -> dict:
    """서울 현재 기온과 날씨 상태를 기상청에서 가져온다.

    1) 초단기실황(getUltraSrtNcst): 기온(T1H), 강수형태(PTY)
    2) 강수가 없으면(PTY=0) 초단기예보(getUltraSrtFcst)의 하늘상태(SKY)로 판정
    """
    now = datetime.now(KST)
    base_date, base_time = _kma_base_datetime(now)

    async with httpx.AsyncClient() as client:
        ncst_items = await _kma_get(
            client, "getUltraSrtNcst", {"base_date": base_date, "base_time": base_time}
        )
        values = {it["category"]: it["obsrValue"] for it in ncst_items}
        obs_date = ncst_items[0]["baseDate"]
        obs_time = ncst_items[0]["baseTime"]

        if "T1H" not in values:
            raise KmaError("기상청 응답에 기온(T1H) 항목이 없습니다.")
        temperature = float(values["T1H"])
        pty = int(float(values.get("PTY", 0)))

        if pty != 0:
            condition = PTY_LABEL.get(pty, "강수")
        else:
            fcst_date, fcst_time = _kma_fcst_base_datetime(now)
            fcst_items = await _kma_get(
                client, "getUltraSrtFcst", {"base_date": fcst_date, "base_time": fcst_time}
            )
            sky_items = [it for it in fcst_items if it["category"] == "SKY"]
            if not sky_items:
                raise KmaError("기상청 응답에 하늘상태(SKY) 항목이 없습니다.")
            sky = int(sky_items[0]["fcstValue"])
            condition = SKY_LABEL.get(sky, "맑음")

    observed_at = datetime.strptime(f"{obs_date}{obs_time}", "%Y%m%d%H%M").replace(tzinfo=KST)
    return {
        "location": LOCATION_NAME,
        "nx": SEOUL_NX,
        "ny": SEOUL_NY,
        "timestamp": observed_at.isoformat(timespec="seconds"),
        "temperature": temperature,
        "condition": condition,
        "source": "Korea Meteorological Administration (KMA)",
    }


async def fetch_and_store() -> dict:
    data = await fetch_current_weather()
    inserted = save_weather(data["temperature"], data["condition"], data["timestamp"])
    log.info("weather %s %s C %s (inserted=%s)",
             data["timestamp"], data["temperature"], data["condition"], inserted)
    return data


# ---------------------------------------------------------------------------
# 백그라운드 자동 수집
# ---------------------------------------------------------------------------
async def _poll_loop() -> None:
    while True:
        try:
            await fetch_and_store()
        except Exception as exc:  # 수집 실패해도 루프는 계속 돈다
            log.warning("자동 수집 실패: %s", exc)
        await asyncio.sleep(POLL_SECONDS)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    task = asyncio.create_task(_poll_loop())
    try:
        yield
    finally:
        task.cancel()


# ---------------------------------------------------------------------------
# FastAPI
# ---------------------------------------------------------------------------
app = FastAPI(title="myAISky", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.get("/")
def dashboard():
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/api/weather")
async def get_weather():
    """기상청 실제 데이터를 조회해 DB에 저장하고 JSON으로 반환한다.

    조회가 실패하면 DB의 최신 기록을 cached/stale 표시와 함께 200으로 반환한다(DB에는 저장하지 않음).
    DB에도 기록이 없으면 에러 상태코드를 반환한다.
    """
    try:
        return await fetch_and_store()
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        log.warning("기상청 조회 실패, 캐시 폴백 시도: %s", reason)
        cached = latest_cached_weather(reason)
        if cached is not None:
            return cached
        if isinstance(exc, RuntimeError):
            raise HTTPException(status_code=500, detail=reason)
        raise HTTPException(status_code=502, detail=f"기상청 API 호출 실패: {reason}")


@app.get("/api/weather/history")
def weather_history(
    limit: int = Query(24, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """적재된 관측 기록을 최신순으로 반환한다. limit(1~500), offset으로 페이지네이션."""
    return query_history(limit, offset)

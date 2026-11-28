"""myAISky backend - 기상청 단기예보 API 연동 + SQLite 적재 + 대시보드 서빙.

실행 (프로젝트 루트에서):
    set KMA_SERVICE_KEY=<인증키>        # Windows CMD
    $env:KMA_SERVICE_KEY="<인증키>"     # PowerShell
    uvicorn backend.main:app --reload
"""

import asyncio
import logging
import os
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------
KST = timezone(timedelta(hours=9))

KMA_BASE_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"
KMA_SERVICE_KEY = os.environ.get("KMA_SERVICE_KEY", "")

# 서울 격자 좌표
SEOUL_NX = 55
SEOUL_NY = 127
LOCATION_NAME = "서울"

BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR.parent / "frontend"
DB_PATH = BASE_DIR / "weather_logs.db"

# 자동 수집 주기(초). 기본 10분. 환경변수 WEATHER_POLL_SECONDS 로 변경 가능.
POLL_SECONDS = int(os.environ.get("WEATHER_POLL_SECONDS", "600"))

# 강수형태(PTY) 코드 -> 설명
PTY_LABEL = {
    1: "비",
    2: "비/눈",
    3: "눈",
    5: "빗방울",
    6: "빗방울/눈날림",
    7: "눈날림",
}
# 하늘상태(SKY) 코드 -> 설명
SKY_LABEL = {1: "맑음", 3: "구름많음", 4: "흐림"}

log = logging.getLogger("myaisky.weather")
logging.basicConfig(level=logging.INFO)
# httpx 는 요청 URL(serviceKey 포함)을 INFO 로 남기므로 로그에서 숨긴다.
logging.getLogger("httpx").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------
def init_db() -> None:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS weather_logs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp   TEXT    NOT NULL,   -- 관측 시각 (ISO 8601, KST)
                temperature REAL,               -- 기온 (℃)
                condition   TEXT,               -- 날씨 상태 (예: 맑음, 비)
                nx          INTEGER NOT NULL,
                ny          INTEGER NOT NULL,
                created_at  TEXT    NOT NULL,   -- 적재 시각
                UNIQUE (timestamp, nx, ny)      -- 같은 관측은 한 번만 저장
            )
            """
        )
        conn.commit()


def save_weather(data: dict) -> bool:
    """관측 데이터를 weather_logs 에 INSERT. 중복이면 무시하고 False 반환."""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO weather_logs
                (timestamp, temperature, condition, nx, ny, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                data["timestamp"],
                data["temperature"],
                data["condition"],
                data["nx"],
                data["ny"],
                datetime.now(KST).isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
        return cur.rowcount == 1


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
    resp = await client.get(f"{KMA_BASE_URL}/{operation}", params=query, timeout=10)
    resp.raise_for_status()
    body = resp.json()["response"]
    header = body["header"]
    if header["resultCode"] != "00":
        raise RuntimeError(f"KMA 오류 {header['resultCode']}: {header['resultMsg']}")

    items = body["body"]["items"]["item"]
    return items


async def fetch_current_weather() -> dict:
    """서울(nx=55, ny=127) 현재 기온과 날씨 상태를 기상청에서 가져온다.

    1) 초단기실황(getUltraSrtNcst): 기온(T1H), 강수형태(PTY)
    2) 강수가 없으면(PTY=0) 초단기예보(getUltraSrtFcst)의 하늘상태(SKY)로 맑음/구름많음/흐림 판정
    """
    now = datetime.now(KST)
    base_date, base_time = _kma_base_datetime(now)

    async with httpx.AsyncClient() as client:
        ncst_items = await _kma_get(
            client,
            "getUltraSrtNcst",
            {"base_date": base_date, "base_time": base_time},
        )
        values = {it["category"]: it["obsrValue"] for it in ncst_items}
        obs_date = ncst_items[0]["baseDate"]
        obs_time = ncst_items[0]["baseTime"]

        temperature = float(values["T1H"])
        pty = int(float(values.get("PTY", 0)))

        if pty != 0:
            condition = PTY_LABEL.get(pty, "강수")
        else:
            fcst_date, fcst_time = _kma_fcst_base_datetime(now)
            fcst_items = await _kma_get(
                client,
                "getUltraSrtFcst",
                {"base_date": fcst_date, "base_time": fcst_time},
            )
            sky_items = [it for it in fcst_items if it["category"] == "SKY"]
            sky = int(sky_items[0]["fcstValue"]) if sky_items else 1
            condition = SKY_LABEL.get(sky, "맑음")

    observed_at = datetime.strptime(f"{obs_date}{obs_time}", "%Y%m%d%H%M").replace(tzinfo=KST)
    return {
        "location": LOCATION_NAME,
        "nx": SEOUL_NX,
        "ny": SEOUL_NY,
        "timestamp": observed_at.isoformat(timespec="seconds"),
        "temperature": temperature,
        "condition": condition,
        "source": "기상청 초단기실황/초단기예보",
    }


async def fetch_and_store() -> dict:
    data = await fetch_current_weather()
    inserted = save_weather(data)
    log.info("weather %s %s℃ %s (inserted=%s)",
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


@app.get("/")
def dashboard():
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/api/weather")
async def get_weather():
    """기상청 실제 데이터를 조회해 DB에 저장하고 JSON으로 반환한다."""
    try:
        data = await fetch_and_store()
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except (httpx.HTTPError, KeyError, ValueError, IndexError) as exc:
        raise HTTPException(status_code=502, detail=f"기상청 API 호출 실패: {exc}")
    return data


@app.get("/api/weather/history")
def weather_history(limit: int = 24):
    """최근 적재된 관측 기록 (최신순)."""
    limit = max(1, min(limit, 500))
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT timestamp, temperature, condition FROM weather_logs "
            "ORDER BY timestamp DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]

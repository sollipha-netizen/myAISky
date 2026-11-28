"""
myAISky - AI Weather & Agent Monitoring Dashboard
FastAPI 미니 백엔드 (1교시)

실행 (프로젝트 루트에서):
    uvicorn app:app --reload --host 0.0.0.0 --port 8000

환경변수:
    KMA_SERVICE_KEY : 공공데이터포털(기상청 단기예보 API) 인증키 (Decoding 키)
                      미설정 시 데모 데이터(source="demo")로 동작합니다.
"""

import os
import random
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# 기본 설정
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))

# 기상청 초단기실황 조회 (공공데이터포털 - 기상청 단기예보 API 2.0)
KMA_URL = "http://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
KMA_SERVICE_KEY = os.getenv("KMA_SERVICE_KEY", "").strip()

# 기본 관측 지점: 서울 종로구 격자 좌표 (nx, ny)
DEFAULT_LOCATION = "서울 종로구"
DEFAULT_NX, DEFAULT_NY = 60, 127

# 강수형태(PTY) 코드 -> 표시 라벨
PTY_LABELS = {
    "0": "강수 없음",
    "1": "비",
    "2": "비/눈",
    "3": "눈",
    "5": "빗방울",
    "6": "빗방울/눈날림",
    "7": "눈날림",
}

# 메모리 저장소 (데모용: 서버 재시작 시 초기화)
weather_history = deque(maxlen=48)   # 온도 추이
agent_logs = deque(maxlen=100)       # AI 에이전트 로그

app = FastAPI(title="myAISky", version="0.1.0")

# 배경 이미지 등 정적 파일 제공: /images/sky.jpg
app.mount("/images", StaticFiles(directory=BASE_DIR / "images"), name="images")


# ---------------------------------------------------------------------------
# 유틸리티
# ---------------------------------------------------------------------------
def now_kst() -> datetime:
    return datetime.now(KST)


def add_log(agent: str, message: str, level: str = "INFO") -> None:
    agent_logs.append({
        "time": now_kst().strftime("%H:%M:%S"),
        "agent": agent,
        "level": level,
        "message": message,
    })


def kma_base_datetime(now: datetime) -> datetime:
    """
    초단기실황은 매시 정각 기준 자료이며 약 40분 후부터 제공됩니다.
    45분 이전이면 직전 정시 자료를 조회합니다.
    """
    base = now if now.minute >= 45 else now - timedelta(hours=1)
    return base.replace(minute=0, second=0, microsecond=0)


def demo_weather() -> dict:
    """API 키가 없을 때 대시보드가 동작하도록 만드는 데모 데이터."""
    return {
        "location": DEFAULT_LOCATION,
        "temperature": round(random.uniform(-2.0, 28.0), 1),
        "humidity": random.randint(30, 90),
        "wind_speed": round(random.uniform(0.0, 8.0), 1),
        "precipitation_type": "0",
        "status": PTY_LABELS["0"],
        "observed_at": now_kst().strftime("%Y-%m-%d %H:%M"),
        "source": "demo",
    }


# ---------------------------------------------------------------------------
# 기상 데이터 수집
# ---------------------------------------------------------------------------
def fetch_current_weather(nx: int = DEFAULT_NX, ny: int = DEFAULT_NY) -> dict:
    """
    기상청 초단기실황 API에서 현재 기온 및 강수 상태를 가져옵니다.
    - T1H : 기온(℃)
    - REH : 습도(%)
    - WSD : 풍속(m/s)
    - PTY : 강수형태 코드
    """
    if not KMA_SERVICE_KEY:
        return demo_weather()

    base = kma_base_datetime(now_kst())
    params = {
        "serviceKey": KMA_SERVICE_KEY,
        "pageNo": 1,
        "numOfRows": 10,
        "dataType": "JSON",
        "base_date": base.strftime("%Y%m%d"),
        "base_time": base.strftime("%H%M"),
        "nx": nx,
        "ny": ny,
    }

    try:
        resp = requests.get(KMA_URL, params=params, timeout=5)
        resp.raise_for_status()
        body = resp.json()["response"]
    except (requests.RequestException, ValueError, KeyError) as exc:
        # 예외 메시지에는 serviceKey가 포함된 URL이 있으므로 클라이언트에 노출하지 않습니다.
        status = getattr(getattr(exc, "response", None), "status_code", "network")
        add_log("WeatherAgent", f"기상청 API 호출 실패 (status={status})", level="ERROR")
        raise HTTPException(status_code=502, detail=f"기상청 API 호출 실패 (status={status})")

    header = body["header"]
    if header["resultCode"] != "00":
        raise HTTPException(
            status_code=502,
            detail=f"기상청 API 오류 {header['resultCode']}: {header['resultMsg']}",
        )

    items = body["body"]["items"]["item"]
    values = {item["category"]: item["obsrValue"] for item in items}

    def to_float(key: str) -> float:
        try:
            return float(values.get(key, 0))
        except (TypeError, ValueError):
            return 0.0

    pty = str(int(to_float("PTY")))
    return {
        "location": DEFAULT_LOCATION,
        "temperature": to_float("T1H"),
        "humidity": int(to_float("REH")),
        "wind_speed": to_float("WSD"),
        "precipitation_type": pty,
        "status": PTY_LABELS.get(pty, "알 수 없음"),
        "observed_at": base.strftime("%Y-%m-%d %H:%M"),
        "source": "KMA",
    }


def refresh_weather() -> dict:
    """수집 후 추이(history)와 에이전트 로그에 기록합니다."""
    data = fetch_current_weather()
    weather_history.append({"time": now_kst().strftime("%H:%M"),
                            "temperature": data["temperature"]})
    add_log("WeatherAgent",
            f"{data['location']} 기온 {data['temperature']}℃ / {data['status']} "
            f"(source={data['source']})")
    return data


# 서버 시작 시 초기 로그
add_log("System", "myAISky 백엔드가 시작되었습니다.")


# ---------------------------------------------------------------------------
# 대시보드 HTML
# ---------------------------------------------------------------------------
DASHBOARD_HTML = """<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>myAISky · AI Weather & Agent Monitoring</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link href="https://fonts.googleapis.com/css2?family=Noto+Sans+KR:wght@400;500;700&display=swap" rel="stylesheet" />
  <style>
    :root {
      --cream: #F8F5EE;
      --cream-glass: rgba(248, 245, 238, 0.92);
      --ink: #2B2A28;
      --muted: #7A746A;
      --accent: #C9A227;
      --ok: #3E9B6B;
      --charcoal: #1F2124;
      --charcoal-2: #2A2D31;
      --line: rgba(43, 42, 40, 0.08);
      --radius: 20px;
      --shadow: 0 12px 40px rgba(20, 18, 14, 0.18);
    }
    * { box-sizing: border-box; }
    html, body { margin: 0; min-height: 100%; }
    body {
      font-family: 'Noto Sans KR', system-ui, -apple-system, sans-serif;
      color: var(--ink);
      background-color: #6F8BA3;
      background-image: url('/images/sky.jpg');
      background-size: cover;
      background-position: center;
      background-attachment: fixed;
      background-repeat: no-repeat;
    }
    .wrap {
      max-width: 1200px;
      margin: 0 auto;
      padding: 32px 16px 48px;
    }
    .container {
      background: var(--cream-glass);
      border-radius: var(--radius);
      box-shadow: var(--shadow);
      padding: 28px;
    }

    /* 헤더 */
    header {
      display: flex; flex-wrap: wrap; gap: 12px;
      align-items: center; justify-content: space-between;
      padding-bottom: 20px; border-bottom: 1px solid var(--line);
      margin-bottom: 24px;
    }
    h1 { margin: 0; font-size: 2rem; letter-spacing: -0.02em; }
    .subtitle { margin: 4px 0 0; color: var(--muted); font-size: 0.95rem; }
    .badge {
      display: inline-flex; align-items: center; gap: 8px;
      padding: 8px 14px; border-radius: 999px;
      background: #E6F2EA; color: var(--ok); font-weight: 500; font-size: 0.9rem;
    }
    .dot {
      width: 8px; height: 8px; border-radius: 50%; background: var(--ok);
      box-shadow: 0 0 0 0 rgba(62,155,107,.6); animation: pulse 2s infinite;
    }
    @keyframes pulse {
      0% { box-shadow: 0 0 0 0 rgba(62,155,107,.6); }
      70% { box-shadow: 0 0 0 8px rgba(62,155,107,0); }
      100% { box-shadow: 0 0 0 0 rgba(62,155,107,0); }
    }

    /* 통계 카드 */
    .stats {
      display: grid; gap: 16px;
      grid-template-columns: repeat(4, 1fr);
      margin-bottom: 24px;
    }
    .stat {
      background: #fff; border-radius: 16px; padding: 18px 20px;
      border: 1px solid var(--line);
    }
    .stat .label { color: var(--muted); font-size: 0.85rem; }
    .stat .value { font-size: 1.9rem; font-weight: 700; margin-top: 6px; }
    .stat .unit { font-size: 0.95rem; color: var(--muted); margin-left: 2px; }

    /* 2분할 레이아웃 */
    .main {
      display: grid; gap: 20px;
      grid-template-columns: 1.4fr 1fr;
      margin-bottom: 24px;
    }
    .card {
      background: #fff; border-radius: 16px; padding: 22px;
      border: 1px solid var(--line);
    }
    .card h2 { margin: 0 0 4px; font-size: 1.1rem; }
    .card .hint { margin: 0 0 16px; color: var(--muted); font-size: 0.85rem; }
    .chart { width: 100%; height: 220px; display: block; }
    .chart-empty { color: var(--muted); font-size: 0.9rem; padding: 60px 0; text-align: center; }
    .detail-grid {
      display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; margin-top: 16px;
    }
    .detail {
      background: var(--cream); border-radius: 12px; padding: 12px 14px; font-size: 0.9rem;
    }
    .detail span { color: var(--muted); display: block; font-size: 0.8rem; }

    /* 다크 에이전트 로그 패널 */
    .agent-panel {
      background: var(--charcoal); color: #E9E6DF; border-radius: 16px;
      padding: 22px; display: flex; flex-direction: column;
    }
    .agent-panel h2 { margin: 0 0 4px; font-size: 1.1rem; color: #fff; }
    .agent-panel .hint { margin: 0 0 14px; color: #9A958B; font-size: 0.85rem; }
    .log-list {
      list-style: none; margin: 0; padding: 0;
      flex: 1; overflow-y: auto; max-height: 340px;
      font-family: ui-monospace, Consolas, monospace; font-size: 0.82rem;
    }
    .log-list li {
      padding: 10px 12px; border-radius: 10px; margin-bottom: 8px;
      background: var(--charcoal-2); border-left: 3px solid var(--accent);
    }
    .log-list li.warn { border-left-color: #E07A5F; }
    .log-list .meta { color: #9A958B; font-size: 0.75rem; }
    .log-list .agent { color: var(--accent); margin-right: 6px; }

    /* 수동 제어 패널 */
    .control {
      background: #fff; border-radius: 16px; padding: 22px;
      border: 1px solid var(--line);
      display: flex; flex-wrap: wrap; gap: 16px; align-items: center; justify-content: space-between;
    }
    .control h2 { margin: 0 0 4px; font-size: 1.1rem; }
    .control .hint { margin: 0; color: var(--muted); font-size: 0.85rem; }
    .actions { display: flex; flex-wrap: wrap; gap: 10px; }
    button {
      font: inherit; cursor: pointer;
      padding: 12px 20px; border-radius: 12px; border: none;
      background: var(--charcoal); color: #fff; font-weight: 500;
      transition: transform .1s ease, opacity .2s ease;
    }
    button.secondary { background: var(--cream); color: var(--ink); border: 1px solid var(--line); }
    button:hover { transform: translateY(-1px); }
    button:disabled { opacity: .5; cursor: not-allowed; transform: none; }

    footer {
      margin-top: 20px; text-align: center; color: var(--muted); font-size: 0.8rem;
    }

    /* 반응형 */
    @media (max-width: 900px) {
      .stats { grid-template-columns: repeat(2, 1fr); }
      .main { grid-template-columns: 1fr; }
    }
    @media (max-width: 520px) {
      .wrap { padding: 16px 16px 32px; }
      .container { padding: 18px; }
      h1 { font-size: 1.6rem; }
      .stat .value { font-size: 1.5rem; }
    }
  </style>
</head>
<body>
  <div class="wrap">
    <main class="container">
      <header>
        <div>
          <h1>myAISky</h1>
          <p class="subtitle">AI Weather &amp; Agent Monitoring Dashboard</p>
        </div>
        <div class="badge"><span class="dot"></span>24/7 Sandbox Active</div>
      </header>

      <!-- 상단 통계 카드 -->
      <section class="stats">
        <div class="stat"><div class="label">현재 기온</div>
          <div class="value"><span id="temp">--</span><span class="unit">℃</span></div></div>
        <div class="stat"><div class="label">습도</div>
          <div class="value"><span id="humidity">--</span><span class="unit">%</span></div></div>
        <div class="stat"><div class="label">풍속</div>
          <div class="value"><span id="wind">--</span><span class="unit">m/s</span></div></div>
        <div class="stat"><div class="label">강수 상태</div>
          <div class="value" style="font-size:1.3rem" id="status">--</div></div>
      </section>

      <!-- 2분할 레이아웃 -->
      <section class="main">
        <div class="card">
          <h2>실시간 기상 데이터 분석 · 온도 트렌드</h2>
          <p class="hint" id="meta">데이터를 불러오는 중입니다…</p>
          <div id="chart-box"></div>
          <div class="detail-grid">
            <div class="detail"><span>관측 지점</span><b id="location">--</b></div>
            <div class="detail"><span>관측 시각</span><b id="observed">--</b></div>
          </div>
        </div>

        <aside class="agent-panel">
          <h2>AI 에이전트 실시간 로그</h2>
          <p class="hint">WeatherAgent · System 이벤트 스트림</p>
          <ul class="log-list" id="logs"></ul>
        </aside>
      </section>

      <!-- 하단 수동 제어 패널 -->
      <section class="control">
        <div>
          <h2>Manual Control Panel</h2>
          <p class="hint">데이터 동기화 및 리포트 생성을 수동으로 실행합니다.</p>
        </div>
        <div class="actions">
          <button id="btn-sync">데이터 동기화</button>
          <button id="btn-report" class="secondary" disabled title="2교시에서 구현 예정">리포트 생성 (준비 중)</button>
        </div>
      </section>

      <footer>myAISky · FastAPI backend · 자동 갱신 60초</footer>
    </main>
  </div>

<script>
  const $ = (id) => document.getElementById(id);

  function renderWeather(w) {
    $('temp').textContent = w.temperature;
    $('humidity').textContent = w.humidity;
    $('wind').textContent = w.wind_speed;
    $('status').textContent = w.status;
    $('location').textContent = w.location;
    $('observed').textContent = w.observed_at;
    $('meta').textContent = `source: ${w.source === 'demo' ? 'DEMO 데이터' : w.source}`;
  }

  function renderChart(points) {
    const box = $('chart-box');
    box.innerHTML = '';
    if (points.length < 2) {
      box.innerHTML = '<div class="chart-empty">추이 데이터를 수집하는 중입니다. (동기화를 2회 이상 실행하세요)</div>';
      return;
    }
    const W = 600, H = 200, P = 24;
    const temps = points.map(p => p.temperature);
    const min = Math.min(...temps), max = Math.max(...temps);
    const span = (max - min) || 1;
    const xy = points.map((p, i) => {
      const x = P + (i * (W - 2 * P)) / (points.length - 1);
      const y = H - P - ((p.temperature - min) / span) * (H - 2 * P);
      return [x.toFixed(1), y.toFixed(1)];
    });
    const line = xy.map(([x, y]) => `${x},${y}`).join(' ');
    const area = `${P},${H - P} ` + line + ` ${W - P},${H - P}`;
    box.innerHTML = `
      <svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="온도 트렌드">
        <defs>
          <linearGradient id="g" x1="0" x2="0" y1="0" y2="1">
            <stop offset="0%" stop-color="#C9A227" stop-opacity="0.35"/>
            <stop offset="100%" stop-color="#C9A227" stop-opacity="0"/>
          </linearGradient>
        </defs>
        <polygon points="${area}" fill="url(#g)"/>
        <polyline points="${line}" fill="none" stroke="#2B2A28" stroke-width="2.5" stroke-linejoin="round"/>
      </svg>
      <div class="hint" style="display:flex;justify-content:space-between;margin-top:6px">
        <span>${points[0].time}</span>
        <span>min ${min.toFixed(1)}℃ · max ${max.toFixed(1)}℃</span>
        <span>${points[points.length - 1].time}</span>
      </div>`;
  }

  function renderLogs(logs) {
    const ul = $('logs');
    ul.innerHTML = '';
    logs.slice().reverse().forEach(l => {
      const li = document.createElement('li');
      if (l.level === 'WARN' || l.level === 'ERROR') li.className = 'warn';
      const meta = document.createElement('div');
      meta.className = 'meta';
      meta.textContent = `${l.time} · ${l.level}`;
      const head = document.createElement('div');
      const ag = document.createElement('span');
      ag.className = 'agent';
      ag.textContent = `[${l.agent}]`;
      const msg = document.createElement('span');
      msg.textContent = l.message;
      head.append(ag, msg);
      li.append(meta, head);
      ul.appendChild(li);
    });
  }

  async function loadAll() {
    try {
      const [w, h, l] = await Promise.all([
        fetch('/api/weather').then(r => r.json()),
        fetch('/api/history').then(r => r.json()),
        fetch('/api/logs').then(r => r.json()),
      ]);
      renderWeather(w);
      renderChart(h);
      renderLogs(l);
    } catch (e) {
      $('meta').textContent = '데이터를 불러오지 못했습니다: ' + e.message;
    }
  }

  $('btn-sync').addEventListener('click', async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    btn.textContent = '동기화 중…';
    try {
      await fetch('/api/sync', { method: 'POST' });
      await loadAll();
    } finally {
      btn.disabled = false;
      btn.textContent = '데이터 동기화';
    }
  });

  loadAll();
  setInterval(loadAll, 60000);
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 라우트
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard() -> str:
    """대시보드 화면 (배경: /images/sky.jpg)."""
    return DASHBOARD_HTML


@app.get("/api/health")
def health() -> dict:
    return {
        "status": "ok",
        "time": now_kst().isoformat(),
        "kma_key_configured": bool(KMA_SERVICE_KEY),
    }


@app.get("/api/weather")
def get_weather() -> dict:
    """현재 기상 데이터(JSON)를 반환합니다."""
    return refresh_weather()


@app.get("/api/history")
def get_history() -> list:
    """온도 추이 데이터."""
    return list(weather_history)


@app.get("/api/logs")
def get_logs() -> list:
    """AI 에이전트 로그 목록."""
    return list(agent_logs)


@app.post("/api/sync")
def sync_data() -> dict:
    """수동 데이터 동기화 (Manual Control Panel)."""
    data = refresh_weather()
    add_log("SyncAgent", "수동 데이터 동기화 완료")
    return {"ok": True, "weather": data}

"""
myAISky - AI Weather & Agent Monitoring Dashboard (1교시 백엔드)

실행:
    pip install -r requirements.txt
    uvicorn app:app --reload --host 127.0.0.1 --port 8000      # 로컬
    uvicorn app:app --host 0.0.0.0 --port 8000                  # 샌드박스/컨테이너

기상 데이터 소스 (우선순위):
    1) 기상청 초단기실황 API (공공데이터포털) - 환경변수 KMA_SERVICE_KEY 가 있을 때
    2) Open-Meteo (키 불필요 공개 API)
    3) 오프라인 샘플 데이터 (네트워크 불가 시)
"""

from __future__ import annotations

import math
import os
import random
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import requests
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# 기본 설정
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
IMAGES_DIR = BASE_DIR / "images"

KMA_SERVICE_KEY = os.getenv("KMA_SERVICE_KEY", "")  # 공공데이터포털 '디코딩' 인증키
DEFAULT_CITY = os.getenv("MYAISKY_CITY", "Seoul")
DEFAULT_LAT = float(os.getenv("MYAISKY_LAT", "37.5665"))
DEFAULT_LON = float(os.getenv("MYAISKY_LON", "126.9780"))
HTTP_TIMEOUT = 5

app = FastAPI(title="myAISky", version="0.1.0",
              description="AI Weather & Agent Monitoring Dashboard")

# 배경 이미지 경로가 깨지지 않도록 /images 를 정적 경로로 마운트 (절대 경로 기준)
IMAGES_DIR.mkdir(exist_ok=True)
app.mount("/images", StaticFiles(directory=IMAGES_DIR), name="images")


# ---------------------------------------------------------------------------
# 데이터 모델
# ---------------------------------------------------------------------------
class TrendPoint(BaseModel):
    time: str
    temperature: float


class WeatherData(BaseModel):
    city: str
    latitude: float
    longitude: float
    temperature: float          # °C
    humidity: Optional[float]   # %
    wind_speed: Optional[float]  # m/s
    precipitation: Optional[float]  # mm
    condition: str              # 맑음 / 흐림 / 비 ...
    source: str                 # KMA / Open-Meteo / Sample
    observed_at: str
    trend: list[TrendPoint] = []


class LogEntry(BaseModel):
    time: str
    level: str
    agent: str
    message: str


# ---------------------------------------------------------------------------
# AI 에이전트 로그 (메모리 저장)
# ---------------------------------------------------------------------------
AGENT_LOGS: deque[LogEntry] = deque(maxlen=100)
STATS = {"sync_count": 0, "report_count": 0, "started_at": datetime.now()}


def add_log(agent: str, message: str, level: str = "INFO") -> None:
    AGENT_LOGS.append(LogEntry(time=datetime.now().strftime("%H:%M:%S"),
                               level=level, agent=agent, message=message))


add_log("System", "myAISky sandbox booted")
add_log("WeatherAgent", "Weather collector initialized")


# ---------------------------------------------------------------------------
# 기상청 API 연동 (초단기실황 getUltraSrtNcst) - 초안
# ---------------------------------------------------------------------------
KMA_URL = "http://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
PTY_CODE = {"0": "맑음", "1": "비", "2": "비/눈", "3": "눈", "5": "빗방울",
            "6": "빗방울/눈날림", "7": "눈날림"}


def latlon_to_kma_grid(lat: float, lon: float) -> tuple[int, int]:
    """위경도 → 기상청 격자(nx, ny) 변환 (LCC DFS 공식)."""
    RE, GRID, SLAT1, SLAT2, OLON, OLAT, XO, YO = 6371.00877, 5.0, 30.0, 60.0, 126.0, 38.0, 43, 136
    D = math.pi / 180.0
    re = RE / GRID
    slat1, slat2, olon, olat = SLAT1 * D, SLAT2 * D, OLON * D, OLAT * D
    sn = math.log(math.cos(slat1) / math.cos(slat2)) / math.log(
        math.tan(math.pi * 0.25 + slat2 * 0.5) / math.tan(math.pi * 0.25 + slat1 * 0.5))
    sf = math.pow(math.tan(math.pi * 0.25 + slat1 * 0.5), sn) * math.cos(slat1) / sn
    ro = re * sf / math.pow(math.tan(math.pi * 0.25 + olat * 0.5), sn)
    ra = re * sf / math.pow(math.tan(math.pi * 0.25 + lat * D * 0.5), sn)
    theta = lon * D - olon
    theta = (theta + math.pi) % (2 * math.pi) - math.pi
    theta *= sn
    return int(ra * math.sin(theta) + XO + 0.5), int(ro - ra * math.cos(theta) + YO + 0.5)


def fetch_kma_weather(lat: float, lon: float) -> Optional[dict]:
    """기상청 초단기실황 조회. 키가 없거나 실패하면 None."""
    if not KMA_SERVICE_KEY:
        return None
    nx, ny = latlon_to_kma_grid(lat, lon)
    # 실황은 매시 정각 생성, 약 40분 이후 제공 → 40분 이전이면 1시간 전 자료 사용
    base = datetime.now() - timedelta(minutes=40)
    params = {
        "serviceKey": KMA_SERVICE_KEY, "pageNo": 1, "numOfRows": 20, "dataType": "JSON",
        "base_date": base.strftime("%Y%m%d"), "base_time": base.strftime("%H00"),
        "nx": nx, "ny": ny,
    }
    try:
        r = requests.get(KMA_URL, params=params, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        items = r.json()["response"]["body"]["items"]["item"]
        v = {it["category"]: it["obsrValue"] for it in items}
        return {
            "temperature": float(v["T1H"]),
            "humidity": float(v.get("REH", 0)),
            "wind_speed": float(v.get("WSD", 0)),
            "precipitation": float(v.get("RN1", 0) or 0),
            "condition": PTY_CODE.get(str(v.get("PTY", "0")), "알 수 없음"),
            "source": f"KMA (nx={nx}, ny={ny})",
            "observed_at": f"{params['base_date']} {params['base_time']}",
        }
    except Exception as e:  # noqa: BLE001
        add_log("WeatherAgent", f"KMA API failed: {e.__class__.__name__}", "WARN")
        return None


# ---------------------------------------------------------------------------
# Open-Meteo (키 불필요) - 현재값 + 시간별 온도 트렌드
# ---------------------------------------------------------------------------
WMO_CODE = {0: "맑음", 1: "대체로 맑음", 2: "구름 조금", 3: "흐림", 45: "안개", 48: "안개",
            51: "이슬비", 53: "이슬비", 55: "이슬비", 61: "비", 63: "비", 65: "강한 비",
            71: "눈", 73: "눈", 75: "강한 눈", 80: "소나기", 81: "소나기", 82: "강한 소나기",
            95: "뇌우", 96: "뇌우", 99: "뇌우"}


def fetch_open_meteo(lat: float, lon: float) -> Optional[dict]:
    params = {
        "latitude": lat, "longitude": lon, "timezone": "auto",
        "current": "temperature_2m,relative_humidity_2m,wind_speed_10m,precipitation,weather_code",
        "hourly": "temperature_2m", "past_hours": 12, "forecast_hours": 12,
        "wind_speed_unit": "ms",
    }
    try:
        r = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        d = r.json()
        cur = d["current"]
        trend = [{"time": t[-5:], "temperature": temp}
                 for t, temp in zip(d["hourly"]["time"], d["hourly"]["temperature_2m"])
                 if temp is not None]
        return {
            "temperature": cur["temperature_2m"],
            "humidity": cur.get("relative_humidity_2m"),
            "wind_speed": cur.get("wind_speed_10m"),
            "precipitation": cur.get("precipitation"),
            "condition": WMO_CODE.get(cur.get("weather_code"), "알 수 없음"),
            "source": "Open-Meteo",
            "observed_at": cur["time"].replace("T", " "),
            "trend": trend,
        }
    except Exception as e:  # noqa: BLE001
        add_log("WeatherAgent", f"Open-Meteo failed: {e.__class__.__name__}", "WARN")
        return None


def sample_weather() -> dict:
    now = datetime.now()
    base = 12 + 6 * math.sin((now.hour - 9) / 24 * 2 * math.pi)
    trend = []
    for i in range(-12, 13):
        t = now + timedelta(hours=i)
        trend.append({"time": t.strftime("%H:00"),
                      "temperature": round(12 + 6 * math.sin((t.hour - 9) / 24 * 2 * math.pi)
                                           + random.uniform(-0.5, 0.5), 1)})
    return {"temperature": round(base, 1), "humidity": 55.0, "wind_speed": 2.4,
            "precipitation": 0.0, "condition": "맑음 (샘플)", "source": "Sample",
            "observed_at": now.strftime("%Y-%m-%d %H:%M"), "trend": trend}


def get_current_weather(lat: float = DEFAULT_LAT, lon: float = DEFAULT_LON,
                        city: str = DEFAULT_CITY) -> WeatherData:
    """현재 기온/상태 조회: 기상청 → Open-Meteo → 샘플 순으로 폴백."""
    om = fetch_open_meteo(lat, lon)
    kma = fetch_kma_weather(lat, lon)
    data = kma or om or sample_weather()
    data.setdefault("trend", (om or {}).get("trend") or sample_weather()["trend"])
    add_log("WeatherAgent", f"{city}: {data['temperature']}°C, {data['condition']} [{data['source']}]")
    return WeatherData(city=city, latitude=lat, longitude=lon, **data)


# ---------------------------------------------------------------------------
# API 엔드포인트
# ---------------------------------------------------------------------------
@app.get("/api/weather", response_model=WeatherData)
def api_weather(lat: float = Query(DEFAULT_LAT), lon: float = Query(DEFAULT_LON),
                city: str = Query(DEFAULT_CITY)):
    return get_current_weather(lat, lon, city)


@app.get("/api/logs", response_model=list[LogEntry])
def api_logs(limit: int = Query(30, ge=1, le=100)):
    return list(AGENT_LOGS)[-limit:][::-1]


@app.get("/api/stats")
def api_stats():
    uptime = datetime.now() - STATS["started_at"]
    return {"sync_count": STATS["sync_count"], "report_count": STATS["report_count"],
            "uptime_minutes": int(uptime.total_seconds() // 60), "log_count": len(AGENT_LOGS)}


@app.post("/api/sync")
def api_sync():
    STATS["sync_count"] += 1
    add_log("SyncAgent", f"Manual data sync #{STATS['sync_count']} requested")
    return get_current_weather()


@app.post("/api/report")
def api_report():
    w = get_current_weather()
    temps = [p.temperature for p in w.trend] or [w.temperature]
    STATS["report_count"] += 1
    summary = (f"[{w.city}] 현재 {w.temperature}°C · {w.condition} · 습도 {w.humidity}% · "
               f"풍속 {w.wind_speed}m/s · 24h 범위 {min(temps)}~{max(temps)}°C")
    add_log("ReportAgent", f"Report #{STATS['report_count']} generated")
    return {"generated_at": datetime.now().isoformat(timespec="seconds"), "summary": summary}


@app.get("/health")
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# 대시보드 HTML
# ---------------------------------------------------------------------------
DASHBOARD_HTML = r"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>myAISky · AI Weather & Agent Monitoring</title>
<link rel="preconnect" href="https://cdn.jsdelivr.net">
<link href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css" rel="stylesheet">
<style>
  :root{
    --cream:#F8F5EE; --ink:#2B2A27; --muted:#7A746A; --line:#E6E0D3;
    --accent:#C9824A; --sky:#5B8DB8; --char:#22252A; --char2:#2D3137; --ok:#5FB37A;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{
    font-family:Pretendard,-apple-system,"Segoe UI","Malgun Gothic",sans-serif;
    color:var(--ink); min-height:100vh; padding:40px 20px;
    background-image:url('/images/sky.jpg');
    background-size:cover; background-position:center; background-attachment:fixed;
    background-color:#9DB8CF;
  }
  .container{
    max-width:1180px; margin:0 auto; padding:32px 36px;
    background:rgba(248,245,238,.94); border-radius:24px;
    box-shadow:0 20px 50px rgba(30,40,60,.25), 0 2px 8px rgba(30,40,60,.08);
    backdrop-filter:blur(6px);
  }
  header{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;
         padding-bottom:22px;border-bottom:1px solid var(--line);margin-bottom:24px}
  h1{font-size:30px;font-weight:800;letter-spacing:-.5px}
  h1 span{color:var(--sky)}
  .subtitle{color:var(--muted);font-size:14px;margin-top:4px}
  .badge{display:inline-flex;align-items:center;gap:8px;padding:8px 14px;border-radius:999px;
         background:#fff;border:1px solid var(--line);font-size:13px;font-weight:600;white-space:nowrap}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--ok);box-shadow:0 0 0 0 rgba(95,179,122,.6);
       animation:pulse 2s infinite}
  @keyframes pulse{70%{box-shadow:0 0 0 8px rgba(95,179,122,0)}100%{box-shadow:0 0 0 0 rgba(95,179,122,0)}}

  .card{background:#fff;border:1px solid var(--line);border-radius:18px;padding:20px 22px;
        box-shadow:0 4px 14px rgba(60,50,30,.05)}
  .card h2{font-size:14px;font-weight:700;color:var(--muted);margin-bottom:14px;letter-spacing:.2px}

  .stats{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:20px}
  .stat .label{font-size:12px;color:var(--muted)}
  .stat .value{font-size:28px;font-weight:800;margin-top:6px;font-variant-numeric:tabular-nums}
  .stat .value small{font-size:14px;color:var(--muted);font-weight:600;margin-left:2px}

  .main{display:grid;grid-template-columns:1.45fr 1fr;gap:20px;margin-bottom:20px}
  .left{display:flex;flex-direction:column;gap:20px}
  .now{display:flex;align-items:center;justify-content:space-between}
  .now .temp{font-size:56px;font-weight:800;letter-spacing:-2px}
  .now .cond{font-size:18px;font-weight:700}
  .now .meta{color:var(--muted);font-size:13px;margin-top:4px;line-height:1.6}
  .kv{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:16px}
  .kv div{background:var(--cream);border-radius:12px;padding:10px 12px;font-size:12px;color:var(--muted)}
  .kv b{display:block;font-size:17px;color:var(--ink);margin-top:2px}
  svg{width:100%;height:200px;display:block}

  .logs{background:var(--char);color:#D8DCE2;border-radius:18px;padding:20px 22px;
        box-shadow:0 8px 24px rgba(0,0,0,.2);display:flex;flex-direction:column;min-height:520px}
  .logs h2{color:#A9B0BA;font-size:14px;margin-bottom:12px;display:flex;justify-content:space-between}
  .logs h2 em{font-style:normal;color:var(--ok);font-size:12px}
  .logbox{flex:1;overflow-y:auto;font-family:"JetBrains Mono",Consolas,monospace;font-size:12.5px;
          background:var(--char2);border-radius:12px;padding:12px;max-height:560px}
  .log{padding:5px 0;border-bottom:1px dashed rgba(255,255,255,.06);line-height:1.5}
  .log .t{color:#6F7782}.log .a{color:#8FB8E0}.log .w{color:#E8B05C}.log .i{color:#7FCB95}

  .control{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap}
  .btns{display:flex;gap:10px}
  button{font:inherit;font-weight:700;font-size:14px;padding:11px 18px;border-radius:12px;cursor:pointer;
         border:1px solid var(--line);background:#fff;color:var(--ink);transition:.15s}
  button:hover{transform:translateY(-1px);box-shadow:0 4px 12px rgba(0,0,0,.08)}
  button.primary{background:var(--ink);color:#fff;border-color:var(--ink)}
  button:disabled{opacity:.5;cursor:wait}
  #report{margin-top:14px;font-size:14px;background:var(--cream);border-radius:12px;padding:12px 14px;display:none}
  footer{text-align:center;color:var(--muted);font-size:12px;margin-top:20px}

  @media (max-width:900px){.stats{grid-template-columns:repeat(2,1fr)}.main{grid-template-columns:1fr}
    header{flex-direction:column}}
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>my<span>AI</span>Sky</h1>
      <p class="subtitle">AI Weather &amp; Agent Monitoring Dashboard</p>
    </div>
    <div class="badge"><span class="dot"></span>24/7 Sandbox Active</div>
  </header>

  <section class="stats">
    <div class="card stat"><div class="label">현재 기온</div><div class="value" id="s-temp">--<small>°C</small></div></div>
    <div class="card stat"><div class="label">습도</div><div class="value" id="s-hum">--<small>%</small></div></div>
    <div class="card stat"><div class="label">데이터 동기화</div><div class="value" id="s-sync">0<small>회</small></div></div>
    <div class="card stat"><div class="label">가동 시간</div><div class="value" id="s-up">0<small>분</small></div></div>
  </section>

  <section class="main">
    <div class="left">
      <div class="card">
        <h2>실시간 기상 데이터 분석</h2>
        <div class="now">
          <div>
            <div class="cond" id="w-cond">불러오는 중…</div>
            <div class="meta" id="w-meta"></div>
          </div>
          <div class="temp" id="w-temp">--°</div>
        </div>
        <div class="kv">
          <div>풍속<b id="w-wind">--</b></div>
          <div>강수량<b id="w-rain">--</b></div>
          <div>데이터 소스<b id="w-src" style="font-size:13px">--</b></div>
        </div>
      </div>
      <div class="card">
        <h2>온도 트렌드 (±12시간)</h2>
        <svg id="chart" viewBox="0 0 640 200" preserveAspectRatio="none"></svg>
      </div>
    </div>

    <aside class="logs">
      <h2>AI 에이전트 실시간 로그 <em>● LIVE</em></h2>
      <div class="logbox" id="logbox"></div>
    </aside>
  </section>

  <section class="card">
    <h2>Manual Control Panel</h2>
    <div class="control">
      <span style="color:var(--muted);font-size:14px">수동으로 기상 데이터를 동기화하거나 요약 리포트를 생성합니다.</span>
      <div class="btns">
        <button id="btn-sync">⟳ 데이터 동기화</button>
        <button id="btn-report" class="primary">리포트 생성</button>
      </div>
    </div>
    <div id="report"></div>
  </section>

  <footer>myAISky · FastAPI · API: <a href="/docs">/docs</a> · <a href="/api/weather">/api/weather</a></footer>
</div>

<script>
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

function renderWeather(w){
  $('w-temp').textContent = Math.round(w.temperature) + '°';
  $('w-cond').textContent = w.condition;
  $('w-meta').innerHTML = `${esc(w.city)} · 관측 ${esc(w.observed_at)}`;
  $('w-wind').textContent = (w.wind_speed ?? '--') + ' m/s';
  $('w-rain').textContent = (w.precipitation ?? '--') + ' mm';
  $('w-src').textContent = w.source;
  $('s-temp').innerHTML = `${w.temperature}<small>°C</small>`;
  $('s-hum').innerHTML = `${w.humidity ?? '--'}<small>%</small>`;
  drawChart(w.trend || []);
}

function drawChart(pts){
  const svg = $('chart'); if(!pts.length){svg.innerHTML='';return;}
  const W=640,H=200,P=28, t=pts.map(p=>p.temperature);
  const min=Math.floor(Math.min(...t))-1, max=Math.ceil(Math.max(...t))+1;
  const x=i=>P+i*(W-2*P)/(pts.length-1), y=v=>H-P-(v-min)/(max-min)*(H-2*P);
  const line=pts.map((p,i)=>`${x(i)},${y(p.temperature)}`).join(' ');
  const mid=Math.floor(pts.length/2);
  let g='';
  for(let k=0;k<=3;k++){const v=min+(max-min)*k/3, yy=y(v);
    g+=`<line x1="${P}" x2="${W-P}" y1="${yy}" y2="${yy}" stroke="#EEE8DC"/>
        <text x="4" y="${yy+4}" font-size="10" fill="#9A9387">${v.toFixed(0)}°</text>`;}
  pts.forEach((p,i)=>{ if(i%4===0) g+=`<text x="${x(i)}" y="${H-6}" font-size="10" fill="#9A9387" text-anchor="middle">${esc(p.time)}</text>`; });
  svg.innerHTML = `${g}
    <defs><linearGradient id="fill" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#5B8DB8" stop-opacity=".28"/><stop offset="1" stop-color="#5B8DB8" stop-opacity="0"/></linearGradient></defs>
    <polygon points="${x(0)},${H-P} ${line} ${x(pts.length-1)},${H-P}" fill="url(#fill)"/>
    <polyline points="${line}" fill="none" stroke="#5B8DB8" stroke-width="2.5" stroke-linejoin="round"/>
    <line x1="${x(mid)}" x2="${x(mid)}" y1="${P}" y2="${H-P}" stroke="#C9824A" stroke-dasharray="4 4"/>
    <circle cx="${x(mid)}" cy="${y(pts[mid].temperature)}" r="5" fill="#C9824A"/>`;
}

async function loadLogs(){
  const logs = await (await fetch('/api/logs?limit=40')).json();
  $('logbox').innerHTML = logs.map(l=>`<div class="log"><span class="t">[${esc(l.time)}]</span>
    <span class="${l.level==='WARN'?'w':'i'}">${esc(l.level)}</span>
    <span class="a">${esc(l.agent)}</span> ${esc(l.message)}</div>`).join('');
}
async function loadStats(){
  const s = await (await fetch('/api/stats')).json();
  $('s-sync').innerHTML = `${s.sync_count}<small>회</small>`;
  $('s-up').innerHTML = `${s.uptime_minutes}<small>분</small>`;
}
async function loadWeather(){ renderWeather(await (await fetch('/api/weather')).json()); }

async function withBtn(btn, fn){ btn.disabled=true; try{ await fn(); } finally { btn.disabled=false; await loadLogs(); await loadStats(); } }
$('btn-sync').onclick = e => withBtn(e.currentTarget, async()=>renderWeather(await (await fetch('/api/sync',{method:'POST'})).json()));
$('btn-report').onclick = e => withBtn(e.currentTarget, async()=>{
  const r = await (await fetch('/api/report',{method:'POST'})).json();
  const box=$('report'); box.style.display='block';
  box.innerHTML = `<b>리포트 (${esc(r.generated_at)})</b><br>${esc(r.summary)}`;
});

(async()=>{ await loadWeather(); await loadLogs(); await loadStats(); })();
setInterval(loadLogs, 5000); setInterval(loadStats, 30000); setInterval(loadWeather, 10*60*1000);
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return DASHBOARD_HTML


# ---------------------------------------------------------------------------
# 직접 실행 시 안내 출력
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    print("=" * 64)
    print(" myAISky - 서버 실행 안내")
    print("-" * 64)
    print(" 1) 의존성 설치 :  pip install -r requirements.txt")
    print(" 2) 로컬 실행   :  uvicorn app:app --reload --host 127.0.0.1 --port 8000")
    print(" 3) 샌드박스    :  uvicorn app:app --host 0.0.0.0 --port 8000")
    print(" (선택) 기상청 키:  set KMA_SERVICE_KEY=<공공데이터포털 디코딩 키>")
    print("-" * 64)
    print(" 대시보드  : http://127.0.0.1:8000/")
    print(" 날씨 API  : http://127.0.0.1:8000/api/weather")
    print(" API 문서  : http://127.0.0.1:8000/docs")
    print("=" * 64)
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)

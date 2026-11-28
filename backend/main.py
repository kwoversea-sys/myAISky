"""
myAISky - AI Weather & Agent Monitoring Dashboard (backend)

실행 (프로젝트 루트에서):
    pip install -r requirements.txt
    uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000

환경 변수 (.env 파일 또는 OS 환경 변수):
    KMA_SERVICE_KEY  공공데이터포털 기상청 단기예보 인증키 (인코딩/디코딩 키 모두 허용)
    KMA_NX, KMA_NY   기상청 격자 좌표 (기본: 서울 nx=55, ny=127)
    WEATHER_DB       SQLite 파일 경로 (기본: backend/weather_logs.db, 서버 시작 시 자동 생성)
    COLLECT_INTERVAL 자동 수집 주기(초, 기본 600)

기상 데이터 소스:
    1) 기상청 초단기실황(getUltraSrtNcst) - 기온/습도/풍속/강수/강수형태
       + 초단기예보(getUltraSrtFcst)   - 하늘상태(SKY: 맑음/구름많음/흐림), 6시간 기온 예보
    2) Open-Meteo (키 없음 / 기상청 장애 시 폴백, 트렌드 보조)
    3) 오프라인 샘플 데이터
"""

from __future__ import annotations

import asyncio
import math
import os
import random
import sqlite3
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# 기본 설정
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent      # 프로젝트 루트
FRONTEND_DIR = BASE_DIR / "frontend"
load_dotenv(BASE_DIR / ".env")


def _service_key() -> str:
    """포털의 '인코딩' 키(%2B, %3D 포함)도 받아서 디코딩 키로 정규화.
    requests 가 params 를 다시 URL 인코딩하므로 디코딩 키를 넘겨야 이중 인코딩이 안 된다."""
    key = os.getenv("KMA_SERVICE_KEY", "").strip()
    return unquote(key) if "%" in key else key


KMA_SERVICE_KEY = _service_key()
KMA_NX = int(os.getenv("KMA_NX", "55"))
KMA_NY = int(os.getenv("KMA_NY", "127"))
DEFAULT_CITY = os.getenv("MYAISKY_CITY", "Seoul")
DEFAULT_LAT = float(os.getenv("MYAISKY_LAT", "37.5665"))
DEFAULT_LON = float(os.getenv("MYAISKY_LON", "126.9780"))
BACKEND_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("WEATHER_DB", str(BACKEND_DIR / "weather_logs.db")))
COLLECT_INTERVAL = int(os.getenv("COLLECT_INTERVAL", "600"))
CACHE_TTL = 300  # 같은 격자 재조회 최소 간격(초)
HTTP_TIMEOUT = 8

KMA_BASE = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"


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
    nx: Optional[int] = None
    ny: Optional[int] = None
    temperature: float              # °C
    humidity: Optional[float]       # %
    wind_speed: Optional[float]     # m/s
    precipitation: Optional[float]  # mm (1시간)
    condition: str                  # 맑음 / 구름많음 / 흐림 / 비 ...
    sky: Optional[str] = None       # SKY 코드 기반 하늘상태
    precip_type: Optional[str] = None  # PTY 코드 기반 강수형태
    source: str                     # KMA / Open-Meteo / Sample
    observed_at: str                # 관측 시각 (YYYY-MM-DD HH:MM)
    fetched_at: str
    trend: list[TrendPoint] = []


class LogEntry(BaseModel):
    time: str
    level: str
    agent: str
    message: str


class WeatherLogRow(BaseModel):
    id: int
    timestamp: str
    temperature: float
    condition: str
    humidity: Optional[float]
    wind_speed: Optional[float]
    precipitation: Optional[float]
    source: str
    nx: Optional[int]
    ny: Optional[int]
    created_at: str


# ---------------------------------------------------------------------------
# AI 에이전트 로그 (메모리 저장)
# ---------------------------------------------------------------------------
AGENT_LOGS: deque[LogEntry] = deque(maxlen=100)
STATS = {"sync_count": 0, "report_count": 0, "started_at": datetime.now()}


def add_log(agent: str, message: str, level: str = "INFO") -> None:
    AGENT_LOGS.append(LogEntry(time=datetime.now().strftime("%H:%M:%S"),
                               level=level, agent=agent, message=message))


# ---------------------------------------------------------------------------
# SQLite (weather_logs.db)
# ---------------------------------------------------------------------------
_db_lock = threading.Lock()


def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _db_lock, db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS weather_logs (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp     TEXT    NOT NULL,          -- 관측 시각
                temperature   REAL    NOT NULL,
                condition     TEXT    NOT NULL,
                humidity      REAL,
                wind_speed    REAL,
                precipitation REAL,
                source        TEXT    NOT NULL,
                nx            INTEGER,
                ny            INTEGER,
                created_at    TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),
                UNIQUE (timestamp, source, nx, ny)       -- 같은 관측을 중복 저장하지 않음
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_weather_logs_ts ON weather_logs(timestamp)")


def save_weather_log(w: WeatherData) -> bool:
    """관측값을 weather_logs 에 INSERT. 이미 저장된 관측 시각이면 False."""
    with _db_lock, db_connect() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO weather_logs
               (timestamp, temperature, condition, humidity, wind_speed, precipitation, source, nx, ny)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (w.observed_at, w.temperature, w.condition, w.humidity, w.wind_speed,
             w.precipitation, w.source, w.nx, w.ny))
        return cur.rowcount > 0


def recent_weather_logs(limit: int) -> list[dict]:
    with _db_lock, db_connect() as conn:
        rows = conn.execute("SELECT * FROM weather_logs ORDER BY timestamp DESC, id DESC LIMIT ?",
                            (limit,)).fetchall()
        return [dict(r) for r in rows]


def count_weather_logs() -> int:
    with _db_lock, db_connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM weather_logs").fetchone()[0]


# ---------------------------------------------------------------------------
# 기상청 API 연동 (초단기실황 + 초단기예보)
# ---------------------------------------------------------------------------
PTY_CODE = {"0": "없음", "1": "비", "2": "비/눈", "3": "눈", "4": "소나기", "5": "빗방울",
            "6": "빗방울/눈날림", "7": "눈날림"}
SKY_CODE = {"1": "맑음", "3": "구름많음", "4": "흐림"}


class KMAError(Exception):
    pass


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


def _kma_request(operation: str, base: datetime, base_time: str, nx: int, ny: int,
                 rows: int) -> list[dict]:
    params = {
        "serviceKey": KMA_SERVICE_KEY, "pageNo": 1, "numOfRows": rows, "dataType": "JSON",
        "base_date": base.strftime("%Y%m%d"), "base_time": base_time, "nx": nx, "ny": ny,
    }
    r = requests.get(f"{KMA_BASE}/{operation}", params=params, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    try:
        body = r.json()["response"]
    except ValueError:
        # 인증 실패 등은 XML(OpenAPI_ServiceResponse)로 내려옴
        raise KMAError(f"non-JSON response: {r.text[:120]}") from None
    header = body["header"]
    if header["resultCode"] != "00":
        raise KMAError(f"{header['resultCode']} {header['resultMsg']}")
    return body["body"]["items"]["item"]


def fetch_kma_ultra_ncst(nx: int, ny: int, now: Optional[datetime] = None) -> dict:
    """초단기실황(getUltraSrtNcst): 매시 정각 관측, HH:10 이후 제공.
    최신 시각에 자료가 없으면(03 NO_DATA) 한 시간씩 거슬러 최대 3회 재시도."""
    now = now or datetime.now()
    base = (now - timedelta(minutes=10)).replace(minute=0, second=0, microsecond=0)
    last_err: Exception = KMAError("unknown")
    for _ in range(3):
        try:
            items = _kma_request("getUltraSrtNcst", base, base.strftime("%H00"), nx, ny, 20)
            v = {it["category"]: it["obsrValue"] for it in items}
            return {
                "temperature": float(v["T1H"]),
                "humidity": float(v["REH"]) if "REH" in v else None,
                "wind_speed": float(v["WSD"]) if "WSD" in v else None,
                "precipitation": float(v.get("RN1", 0) or 0),
                "pty": str(v.get("PTY", "0")),
                "observed": base,
            }
        except KMAError as e:
            last_err = e
            base -= timedelta(hours=1)
    raise last_err


def fetch_kma_ultra_fcst(nx: int, ny: int, now: Optional[datetime] = None) -> dict:
    """초단기예보(getUltraSrtFcst): 매시 30분 발표, HH:45 이후 제공.
    실황에는 하늘상태(SKY)가 없으므로 가장 가까운 예보 시각의 SKY 와 6시간 기온(T1H)을 얻는다."""
    now = now or datetime.now()
    base = (now - timedelta(minutes=45)).replace(minute=30, second=0, microsecond=0)
    items = _kma_request("getUltraSrtFcst", base, base.strftime("%H30"), nx, ny, 60)
    sky: dict[str, str] = {}
    temps: dict[str, float] = {}
    for it in items:
        key = it["fcstDate"] + it["fcstTime"]
        if it["category"] == "SKY":
            sky[key] = it["fcstValue"]
        elif it["category"] == "T1H":
            temps[key] = float(it["fcstValue"])
    first = min(sky) if sky else None
    return {
        "sky": SKY_CODE.get(sky[first]) if first else None,
        "forecast": [{"key": k, "time": f"{k[8:10]}:{k[10:12]}", "temperature": temps[k]}
                     for k in sorted(temps)],
    }


def fetch_kma_weather(nx: int, ny: int) -> Optional[dict]:
    """기상청 실시간 기온/날씨 상태. 키가 없거나 실패하면 None."""
    if not KMA_SERVICE_KEY:
        return None
    try:
        ncst = fetch_kma_ultra_ncst(nx, ny)
    except Exception as e:  # noqa: BLE001
        add_log("WeatherAgent", f"KMA 초단기실황 실패: {e}", "WARN")
        return None
    try:
        fcst = fetch_kma_ultra_fcst(nx, ny)
    except Exception as e:  # noqa: BLE001
        add_log("WeatherAgent", f"KMA 초단기예보 실패(하늘상태 생략): {e}", "WARN")
        fcst = {"sky": None, "forecast": []}

    pty = ncst["pty"]
    precip_type = PTY_CODE.get(pty, "알 수 없음")
    # 강수가 있으면 강수형태가 우선, 없으면 하늘상태(맑음/구름많음/흐림)
    condition = precip_type if pty != "0" else (fcst["sky"] or "강수 없음")
    return {
        "temperature": ncst["temperature"],
        "humidity": ncst["humidity"],
        "wind_speed": ncst["wind_speed"],
        "precipitation": ncst["precipitation"],
        "condition": condition,
        "sky": fcst["sky"],
        "precip_type": precip_type,
        "source": "KMA",
        "observed_at": ncst["observed"].strftime("%Y-%m-%d %H:%M"),
        "kma_forecast": fcst["forecast"],
    }


# ---------------------------------------------------------------------------
# Open-Meteo (키 불필요) - 폴백 + 시간별 온도 트렌드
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


def build_trend(kma: Optional[dict], om: Optional[dict]) -> list[dict]:
    """트렌드 차트: DB 에 쌓인 기상청 관측(과거) + 초단기예보(미래). 부족하면 Open-Meteo."""
    if kma:
        observed = kma["observed_at"]  # "YYYY-MM-DD HH:MM"
        since = (datetime.strptime(observed, "%Y-%m-%d %H:%M") - timedelta(hours=12)
                 ).strftime("%Y-%m-%d %H:%M")
        series: dict[str, float] = {}  # 전체 시각(YYYYMMDDHHMM) → 기온, 시각 충돌 방지
        for r in recent_weather_logs(200):
            if r["source"] == "KMA" and since <= r["timestamp"] < observed:
                series[r["timestamp"].replace("-", "").replace(" ", "").replace(":", "")] = r["temperature"]
        series[observed.replace("-", "").replace(" ", "").replace(":", "")] = kma["temperature"]
        for p in kma["kma_forecast"]:
            series.setdefault(p["key"], p["temperature"])
        points = [{"time": f"{k[8:10]}:{k[10:12]}", "temperature": series[k]} for k in sorted(series)]
        if len(points) >= 6:
            return points
    return (om or {}).get("trend") or sample_weather()["trend"]


# ---------------------------------------------------------------------------
# 수집 + 적재
# ---------------------------------------------------------------------------
_cache: dict[tuple, tuple[float, WeatherData]] = {}
_cache_lock = threading.Lock()


def collect_weather(nx: int = KMA_NX, ny: int = KMA_NY, city: str = DEFAULT_CITY,
                    lat: float = DEFAULT_LAT, lon: float = DEFAULT_LON,
                    force: bool = False) -> WeatherData:
    """기상청 → Open-Meteo → 샘플 순으로 조회하고, 실데이터는 weather_logs 에 저장."""
    key = (nx, ny, city)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and not force and time.time() - hit[0] < CACHE_TTL:
            return hit[1]

    kma = fetch_kma_weather(nx, ny)
    om = None if kma and len(kma["kma_forecast"]) >= 3 else fetch_open_meteo(lat, lon)
    data = kma or om or sample_weather()
    data["trend"] = build_trend(kma, om)
    data.pop("kma_forecast", None)

    w = WeatherData(city=city, latitude=lat, longitude=lon,
                    nx=nx if data["source"] == "KMA" else None,
                    ny=ny if data["source"] == "KMA" else None,
                    fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **data)

    if w.source != "Sample":
        try:
            inserted = save_weather_log(w)
            add_log("DBAgent", f"weather_logs {'INSERT' if inserted else 'skip(중복)'} "
                               f"{w.observed_at} {w.temperature}°C {w.condition}")
        except sqlite3.Error as e:
            add_log("DBAgent", f"DB 저장 실패: {e}", "WARN")

    add_log("WeatherAgent", f"{city}: {w.temperature}°C, {w.condition} [{w.source}]")
    with _cache_lock:
        _cache[key] = (time.time(), w)
    return w


async def _collector_loop() -> None:
    """서버가 떠 있는 동안 주기적으로 기상청 데이터를 수집해 DB에 적재."""
    while True:
        try:
            await asyncio.to_thread(collect_weather, force=True)
        except Exception as e:  # noqa: BLE001
            add_log("Scheduler", f"자동 수집 실패: {e}", "WARN")
        await asyncio.sleep(COLLECT_INTERVAL)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    add_log("System", "myAISky sandbox booted")
    add_log("DBAgent", f"SQLite ready: {DB_PATH.name}")
    if KMA_SERVICE_KEY:
        add_log("WeatherAgent", f"KMA 연동 활성 (nx={KMA_NX}, ny={KMA_NY})")
    else:
        add_log("WeatherAgent", "KMA_SERVICE_KEY 미설정 → Open-Meteo 폴백", "WARN")
    task = asyncio.create_task(_collector_loop())
    yield
    task.cancel()


app = FastAPI(title="myAISky", version="0.2.0",
              description="AI Weather & Agent Monitoring Dashboard", lifespan=lifespan)


# ---------------------------------------------------------------------------
# API 엔드포인트
# ---------------------------------------------------------------------------
@app.get("/api/weather", response_model=WeatherData)
def api_weather(nx: Optional[int] = Query(None, description="기상청 격자 X (기본 55)"),
                ny: Optional[int] = Query(None, description="기상청 격자 Y (기본 127)"),
                lat: Optional[float] = Query(None, description="위도 (nx/ny 대신 사용 가능)"),
                lon: Optional[float] = Query(None, description="경도"),
                city: str = Query(DEFAULT_CITY)):
    """기상청 실시간 기온/날씨 상태 (조회할 때마다 weather_logs 에 적재, 5분 캐시)."""
    if nx is None and ny is None and lat is not None and lon is not None:
        nx, ny = latlon_to_kma_grid(lat, lon)
    return collect_weather(nx if nx is not None else KMA_NX, ny if ny is not None else KMA_NY,
                           city, lat if lat is not None else DEFAULT_LAT,
                           lon if lon is not None else DEFAULT_LON)


@app.get("/api/weather/history", response_model=list[WeatherLogRow])
def api_weather_history(limit: int = Query(20, ge=1, le=500)):
    """weather_logs 테이블에 적재된 최근 관측 기록."""
    return recent_weather_logs(limit)


@app.get("/api/logs", response_model=list[LogEntry])
def api_logs(limit: int = Query(30, ge=1, le=100)):
    return list(AGENT_LOGS)[-limit:][::-1]


@app.get("/api/stats")
def api_stats():
    uptime = datetime.now() - STATS["started_at"]
    return {"sync_count": STATS["sync_count"], "report_count": STATS["report_count"],
            "uptime_minutes": int(uptime.total_seconds() // 60), "log_count": len(AGENT_LOGS),
            "db_rows": count_weather_logs(), "kma_enabled": bool(KMA_SERVICE_KEY)}


@app.post("/api/sync", response_model=WeatherData)
def api_sync():
    STATS["sync_count"] += 1
    add_log("SyncAgent", f"Manual data sync #{STATS['sync_count']} requested")
    return collect_weather(force=True)


@app.post("/api/report")
def api_report():
    w = collect_weather()
    temps = [p.temperature for p in w.trend] or [w.temperature]
    STATS["report_count"] += 1
    summary = (f"[{w.city}] 현재 {w.temperature}°C · {w.condition} · 습도 {w.humidity}% · "
               f"풍속 {w.wind_speed}m/s · 트렌드 범위 {min(temps)}~{max(temps)}°C · 출처 {w.source}")
    add_log("ReportAgent", f"Report #{STATS['report_count']} generated")
    return {"generated_at": datetime.now().isoformat(timespec="seconds"), "summary": summary}


@app.get("/health")
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# 프론트엔드 (frontend/)
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def dashboard():
    return FileResponse(FRONTEND_DIR / "index.html")


app.mount("/", StaticFiles(directory=FRONTEND_DIR), name="frontend")


if __name__ == "__main__":
    import uvicorn

    print(" 대시보드  : http://127.0.0.1:8000/")
    print(" 날씨 API  : http://127.0.0.1:8000/api/weather")
    print(" DB 기록   : http://127.0.0.1:8000/api/weather/history")
    uvicorn.run("backend.main:app", host="127.0.0.1", port=8000, reload=True)

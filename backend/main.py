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

기상 데이터 소스: Korea Meteorological Administration (KMA) 단일 소스
    - 초단기실황(getUltraSrtNcst): 기온/습도/풍속/1시간 강수/강수형태  ← 주 데이터
    - 초단기예보(getUltraSrtFcst): 하늘상태(맑음/구름많음/흐림), 6시간 기온 예보 (보조)
    - KMA 호출 실패 시: weather_logs 에 마지막으로 적재된 KMA 관측을 stale=true 로 반환
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import sqlite3
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import quote, unquote

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, JSONResponse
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
KMA_SOURCE = "Korea Meteorological Administration (KMA)"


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
    source: str                     # Korea Meteorological Administration (KMA)
    observed_at: str                # 관측 시각 (YYYY-MM-DD HH:MM)
    fetched_at: str
    stale: bool = False             # True = KMA 실패로 DB 최근 관측을 반환
    stale_reason: Optional[str] = None  # stale 일 때 KMA 실패 사유 (키 마스킹됨)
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
        # 이전 버전에서 'KMA' 로 저장된 행을 새 출처 표기로 통일
        conn.execute("UPDATE OR IGNORE weather_logs SET source = ? WHERE source = 'KMA'", (KMA_SOURCE,))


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
    """code: KMA resultCode/returnReasonCode('03','22','30'...) 또는 'HTTP403', 'NETWORK', 'PARSE'."""

    def __init__(self, message: str, code: Optional[str] = None):
        super().__init__(message)
        self.code = code


# 재시도해도 소용없는 인증/활용신청 오류 → 긴 백오프
KMA_AUTH_CODES = {"20", "30", "31", "32", "HTTP401", "HTTP403", "NOKEY"}
KMA_BACKOFF_AUTH = 900       # 초
KMA_BACKOFF_QUOTA = 1800     # 22 LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS
KMA_BACKOFF_DEFAULT = 60     # 네트워크/일시 오류


def _kma_backoff_seconds(code: Optional[str]) -> int:
    if code in KMA_AUTH_CODES:
        return KMA_BACKOFF_AUTH
    if code == "22":
        return KMA_BACKOFF_QUOTA
    return KMA_BACKOFF_DEFAULT


def _mask_key(text: str) -> str:
    """로그/응답에 serviceKey 가 새지 않도록 마스킹 (requests 예외 메시지에는 전체 URL 이 들어감)."""
    text = re.sub(r"(serviceKey=)[^&\s'\"]+", r"\1***", str(text), flags=re.IGNORECASE)
    if KMA_SERVICE_KEY:
        for k in {KMA_SERVICE_KEY, quote(KMA_SERVICE_KEY, safe=""), quote(KMA_SERVICE_KEY)}:
            text = text.replace(k, "***")
    return text


def _parse_kma_xml_error(text: str) -> tuple[Optional[str], Optional[str]]:
    """OpenAPI_ServiceResponse(XML) 에러 → (returnReasonCode, returnAuthMsg/errMsg)."""
    def tag(name: str) -> Optional[str]:
        m = re.search(rf"<{name}>\s*(.*?)\s*</{name}>", text or "", re.S)
        return m.group(1) if m else None
    code = tag("returnReasonCode") or tag("resultCode")
    msg = tag("returnAuthMsg") or tag("resultMsg") or tag("errMsg")
    return code, msg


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
    try:
        r = requests.get(f"{KMA_BASE}/{operation}", params=params, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        raise KMAError(f"network error {type(e).__name__}: {_mask_key(e)}", "NETWORK") from None
    if r.status_code != 200:
        code, msg = _parse_kma_xml_error(r.text)
        detail = f" {code} {msg}" if code else ""
        raise KMAError(f"HTTP {r.status_code}{detail}",
                       code if code in KMA_AUTH_CODES or code == "22" else f"HTTP{r.status_code}")
    try:
        data = r.json()
    except ValueError:
        # 인증 실패 등은 XML(OpenAPI_ServiceResponse)로 내려옴
        code, msg = _parse_kma_xml_error(r.text)
        if code:
            raise KMAError(f"{code} {msg}", code) from None
        raise KMAError(f"non-JSON response: {_mask_key(r.text[:120])}", "PARSE") from None
    try:
        header = data["response"]["header"]
        result = str(header["resultCode"])
        if result != "00":
            raise KMAError(f"{result} {header.get('resultMsg', '')}", result)
        items = data["response"]["body"]["items"]["item"]
    except (KeyError, TypeError, AttributeError) as e:
        raise KMAError(f"unexpected response structure: {type(e).__name__} {e}", "PARSE") from None
    if not isinstance(items, list) or not items:
        raise KMAError("empty items", "PARSE")
    return items


def fetch_kma_ultra_ncst(nx: int, ny: int, now: Optional[datetime] = None) -> dict:
    """초단기실황(getUltraSrtNcst): 매시 정각 관측, HH:10 이후 제공.
    최신 시각에 자료가 없으면(03 NO_DATA) 한 시간씩 거슬러 최대 3회 재시도."""
    now = now or datetime.now()
    base = (now - timedelta(minutes=10)).replace(minute=0, second=0, microsecond=0)
    last_err: Exception = KMAError("unknown")
    for _ in range(3):
        try:
            items = _kma_request("getUltraSrtNcst", base, base.strftime("%H00"), nx, ny, 20)
        except KMAError as e:
            if e.code != "03":       # NO_DATA 만 과거 시각으로 재시도 (인증/트래픽 오류는 즉시 실패)
                raise
            last_err = e
            base -= timedelta(hours=1)
            continue
        try:
            v = {it["category"]: it["obsrValue"] for it in items}

            def num(cat: str) -> Optional[float]:
                try:
                    return float(v[cat])
                except (KeyError, TypeError, ValueError):
                    return None
            temperature = num("T1H")
            if temperature is None:
                raise KMAError("T1H 누락 또는 숫자 아님", "PARSE")
            return {
                "temperature": temperature,
                "humidity": num("REH"),
                "wind_speed": num("WSD"),
                "precipitation": num("RN1") or 0.0,
                "pty": str(v.get("PTY", "0")),
                "observed": base,
            }
        except (KeyError, TypeError, AttributeError) as e:
            raise KMAError(f"unexpected item structure: {type(e).__name__} {e}", "PARSE") from None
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
    """기상청 실시간 기온/날씨 상태. 키가 없거나 초단기실황이 실패하면 KMAError."""
    if not KMA_SERVICE_KEY:
        raise KMAError("KMA_SERVICE_KEY 미설정", "NOKEY")
    try:
        ncst = fetch_kma_ultra_ncst(nx, ny)
    except KMAError as e:
        add_log("WeatherAgent", f"KMA 초단기실황 실패: {e}", "WARN")
        raise
    except Exception as e:  # noqa: BLE001
        add_log("WeatherAgent", f"KMA 초단기실황 실패: {_mask_key(e)}", "WARN")
        raise KMAError(_mask_key(f"{type(e).__name__}: {e}"), "PARSE") from None
    try:
        fcst = fetch_kma_ultra_fcst(nx, ny)
    except Exception as e:  # noqa: BLE001
        add_log("WeatherAgent", f"KMA 초단기예보 실패(하늘상태 생략): {_mask_key(e)}", "WARN")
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
        "source": KMA_SOURCE,
        "observed_at": ncst["observed"].strftime("%Y-%m-%d %H:%M"),
        "kma_forecast": fcst["forecast"],
    }


# ---------------------------------------------------------------------------
# 트렌드 (DB 에 쌓인 KMA 관측 + KMA 초단기예보)
# ---------------------------------------------------------------------------
def _compact(ts: str) -> str:
    """'YYYY-MM-DD HH:MM' → 'YYYYMMDDHHMM' (날짜가 다른 같은 시각끼리 충돌하지 않도록)."""
    return ts.replace("-", "").replace(" ", "").replace(":", "")


def build_trend(kma: dict) -> list[dict]:
    """과거 12시간 관측(weather_logs) + 현재 실황 + 향후 6시간 초단기예보."""
    observed = kma["observed_at"]  # "YYYY-MM-DD HH:MM"
    since = (datetime.strptime(observed, "%Y-%m-%d %H:%M") - timedelta(hours=12)
             ).strftime("%Y-%m-%d %H:%M")
    series: dict[str, float] = {}
    for r in recent_weather_logs(200):
        if r["source"] == KMA_SOURCE and since <= r["timestamp"] < observed:
            series[_compact(r["timestamp"])] = r["temperature"]
    series[_compact(observed)] = kma["temperature"]
    for p in kma["kma_forecast"]:
        series.setdefault(p["key"], p["temperature"])
    return [{"time": f"{k[8:10]}:{k[10:12]}", "temperature": series[k]} for k in sorted(series)]


# ---------------------------------------------------------------------------
# 수집 + 적재
# ---------------------------------------------------------------------------
_cache: dict[tuple, tuple[float, WeatherData]] = {}
_cache_lock = threading.Lock()
_kma_backoff: dict[tuple, tuple[float, str]] = {}   # (nx, ny) → (재호출 허용 시각, 실패 사유)


class WeatherUnavailable(Exception):
    pass


def _last_stored(nx: int, ny: int, city: str, lat: float, lon: float) -> Optional[WeatherData]:
    """KMA 호출 실패 시 DB 에 마지막으로 적재된 KMA 관측을 stale 표시와 함께 반환."""
    for r in recent_weather_logs(50):
        if r["source"] == KMA_SOURCE and r["nx"] == nx and r["ny"] == ny:
            return WeatherData(city=city, latitude=lat, longitude=lon, nx=nx, ny=ny,
                               temperature=r["temperature"], humidity=r["humidity"],
                               wind_speed=r["wind_speed"], precipitation=r["precipitation"],
                               condition=r["condition"], source=KMA_SOURCE,
                               observed_at=r["timestamp"], stale=True,
                               fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return None


def collect_weather(nx: int = KMA_NX, ny: int = KMA_NY, city: str = DEFAULT_CITY,
                    lat: float = DEFAULT_LAT, lon: float = DEFAULT_LON,
                    force: bool = False) -> WeatherData:
    """기상청 초단기실황을 조회해 weather_logs 에 INSERT 하고 반환.
    실패하면 DB 의 마지막 관측(stale=True), 그것도 없으면 WeatherUnavailable."""
    key = (nx, ny, city)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and not force and time.time() - hit[0] < CACHE_TTL:
            return hit[1]
        backoff = _kma_backoff.get((nx, ny))

    kma = None
    if backoff and time.time() < backoff[0]:
        # 실패 백오프 중: KMA 재호출하지 않음 (22 트래픽 초과 방지)
        reason = f"{backoff[1]} (백오프 {int(backoff[0] - time.time())}s 남음)"
    else:
        try:
            kma = fetch_kma_weather(nx, ny)
            with _cache_lock:
                _kma_backoff.pop((nx, ny), None)
        except KMAError as e:
            delay = _kma_backoff_seconds(e.code)
            reason = _mask_key(e)
            with _cache_lock:
                _kma_backoff[(nx, ny)] = (time.time() + delay, reason)
            add_log("WeatherAgent", f"KMA 실패({e.code}) → {delay}s 동안 재호출 중단", "WARN")

    if kma is None:
        # 폴백: (a) 메모리 캐시의 마지막 정상값 → (b) DB 마지막 관측 → (c) 503
        now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        last = (hit[1].model_copy(update={"stale": True, "stale_reason": reason, "fetched_at": now_s})
                if hit else _last_stored(nx, ny, city, lat, lon))
        if last is None:
            raise WeatherUnavailable(f"KMA API 응답 없음({reason}), 저장된 관측도 없음")
        last.stale_reason = reason
        try:
            age = int((datetime.now() - datetime.strptime(last.observed_at, "%Y-%m-%d %H:%M"))
                      .total_seconds() // 60)
        except ValueError:
            age = -1
        add_log("WeatherAgent", f"{city}: KMA 응답 실패 → {'캐시' if hit else 'DB'} 최근 관측"
                                f"({last.observed_at}, {age}분 전) 사용 [{KMA_SOURCE}]", "WARN")
        return last

    kma["trend"] = build_trend(kma)
    kma.pop("kma_forecast")
    w = WeatherData(city=city, latitude=lat, longitude=lon, nx=nx, ny=ny,
                    fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **kma)

    try:
        inserted = save_weather_log(w)
        add_log("DBAgent", f"weather_logs {'INSERT' if inserted else 'skip(중복)'} "
                           f"{w.observed_at} {w.temperature}°C {w.condition}")
    except sqlite3.Error as e:
        add_log("DBAgent", f"DB 저장 실패: {e}", "WARN")

    add_log("WeatherAgent", f"{city}: {w.temperature}°C, {w.condition} [{KMA_SOURCE}]")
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
        add_log("WeatherAgent", f"Data source: {KMA_SOURCE} · getUltraSrtNcst (nx={KMA_NX}, ny={KMA_NY})")
    else:
        add_log("WeatherAgent", "KMA_SERVICE_KEY 미설정 → 기상청 조회 불가 (.env 확인)", "WARN")
    task = asyncio.create_task(_collector_loop())
    yield
    task.cancel()


app = FastAPI(title="myAISky", version="0.2.0",
              description="AI Weather & Agent Monitoring Dashboard", lifespan=lifespan)


@app.exception_handler(WeatherUnavailable)
async def _weather_unavailable(_, exc: WeatherUnavailable):
    return JSONResponse(status_code=503, content={"detail": str(exc), "source": KMA_SOURCE})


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

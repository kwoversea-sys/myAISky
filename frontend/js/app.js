const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt = (v, unit) => (v === null || v === undefined) ? '--' : `${v}${unit}`;
const getJSON = async (url, opts) => { const r = await fetch(url, opts); if (!r.ok) throw new Error(r.status); return r.json(); };

// 날씨 상태 → 아이콘 / 카드 테마 (밤에는 맑음 아이콘을 달로)
function look(cond) {
  const night = (h => h < 6 || h >= 19)(new Date().getHours());
  if (/뇌우/.test(cond)) return ['⛈️', 'rain'];
  if (/눈/.test(cond) && /비|빗방울/.test(cond)) return ['🌨️', 'snow'];
  if (/눈/.test(cond)) return ['❄️', 'snow'];
  if (/소나기|비|빗방울|이슬비/.test(cond)) return ['🌧️', 'rain'];
  if (/흐림|안개/.test(cond)) return ['☁️', 'cloudy'];
  if (/구름/.test(cond)) return [night ? '☁️' : '⛅', 'partly'];
  if (/맑음/.test(cond)) return [night ? '🌙' : '☀️', 'clear'];
  return ['🌡️', ''];
}

function renderWeather(w) {
  const [icon, theme] = look(w.condition);
  const hero = $('hero');
  hero.dataset.theme = theme;
  hero.classList.remove('flash'); void hero.offsetWidth; hero.classList.add('flash');
  $('w-icon').textContent = icon;
  $('w-temp').innerHTML = `${esc(w.temperature.toFixed(1))}<sup>°C</sup>`;
  $('w-cond').textContent = w.condition;
  $('w-meta').textContent = `${w.city} · 관측 ${w.observed_at} · 갱신 ${w.fetched_at.slice(11, 16)}`;
  $('w-hum').textContent = fmt(w.humidity, '%');
  $('w-wind').textContent = fmt(w.wind_speed, ' m/s');
  $('w-rain').textContent = fmt(w.precipitation, ' mm');
  $('w-grid').textContent = w.nx != null ? `${w.nx}, ${w.ny}` : '--';
  const src = $('w-src');
  src.textContent = w.stale ? `${w.source} · 최근 저장값` : w.source;
  src.title = w.stale ? '기상청 응답 실패로 DB에 마지막으로 적재된 관측을 표시 중' : '기상청 초단기실황(getUltraSrtNcst)';
  src.classList.toggle('fallback', !!w.stale);
  $('s-temp').innerHTML = `${esc(w.temperature)}<small>°C</small>`;
  $('s-hum').innerHTML = `${esc(fmt(w.humidity, ''))}<small>%</small>`;
  drawChart(w.trend || [], w.observed_at.slice(11, 16));
}

function drawChart(pts, nowLabel) {
  const svg = $('chart'); if (pts.length < 2) { svg.innerHTML = ''; return; }
  const W = 640, H = 200, P = 28, t = pts.map(p => p.temperature);
  const min = Math.floor(Math.min(...t)) - 1, max = Math.ceil(Math.max(...t)) + 1;
  const x = i => P + i * (W - 2 * P) / (pts.length - 1), y = v => H - P - (v - min) / (max - min) * (H - 2 * P);
  const line = pts.map((p, i) => `${x(i)},${y(p.temperature)}`).join(' ');
  let mid = pts.findIndex(p => p.time === nowLabel); if (mid < 0) mid = Math.floor(pts.length / 2);
  const step = Math.max(1, Math.ceil(pts.length / 8));
  let g = '';
  for (let k = 0; k <= 3; k++) {
    const v = min + (max - min) * k / 3, yy = y(v);
    g += `<line x1="${P}" x2="${W - P}" y1="${yy}" y2="${yy}" stroke="#EEE8DC"/>
          <text x="4" y="${yy + 4}" font-size="10" fill="#9A9387">${v.toFixed(0)}°</text>`;
  }
  pts.forEach((p, i) => { if (i % step === 0) g += `<text x="${x(i)}" y="${H - 6}" font-size="10" fill="#9A9387" text-anchor="middle">${esc(p.time)}</text>`; });
  svg.innerHTML = `${g}
    <defs><linearGradient id="fill" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#5B8DB8" stop-opacity=".28"/><stop offset="1" stop-color="#5B8DB8" stop-opacity="0"/></linearGradient></defs>
    <polygon points="${x(0)},${H - P} ${line} ${x(pts.length - 1)},${H - P}" fill="url(#fill)"/>
    <polyline points="${line}" fill="none" stroke="#5B8DB8" stroke-width="2.5" stroke-linejoin="round"/>
    <line x1="${x(mid)}" x2="${x(mid)}" y1="${P}" y2="${H - P}" stroke="#C9824A" stroke-dasharray="4 4"/>
    <circle cx="${x(mid)}" cy="${y(pts[mid].temperature)}" r="5" fill="#C9824A"/>
    <text x="${x(mid)}" y="${y(pts[mid].temperature) - 10}" font-size="11" font-weight="700" fill="#C9824A" text-anchor="middle">${pts[mid].temperature}°</text>`;
}

async function loadHistory() {
  const rows = await getJSON('/api/weather/history?limit=10');
  $('history').innerHTML = rows.length ? rows.map(r => `<tr>
      <td>${r.id}</td><td>${esc(r.timestamp)}</td><td><b>${esc(r.temperature)}°C</b></td>
      <td>${look(r.condition)[0]} ${esc(r.condition)}</td><td>${esc(fmt(r.humidity, '%'))}</td>
      <td>${esc(fmt(r.wind_speed, ' m/s'))}</td>
      <td><span class="pill ${/\(KMA\)$/.test(r.source) ? '' : 'alt'}">${/\(KMA\)$/.test(r.source) ? 'KMA' : esc(r.source)}</span></td></tr>`).join('')
    : '<tr><td colspan="7" class="empty">기록 없음</td></tr>';
}
async function loadLogs() {
  const logs = await getJSON('/api/logs?limit=40');
  $('logbox').innerHTML = logs.map(l => `<div class="log"><span class="t">[${esc(l.time)}]</span>
    <span class="${l.level === 'WARN' ? 'w' : 'i'}">${esc(l.level)}</span>
    <span class="a">${esc(l.agent)}</span> ${esc(l.message)}</div>`).join('');
}
async function loadStats() {
  const s = await getJSON('/api/stats');
  $('s-db').innerHTML = `${s.db_rows}<small>건</small>`;
  $('s-up').innerHTML = `${s.uptime_minutes}<small>분</small>`;
}
async function loadWeather() {
  try { renderWeather(await getJSON('/api/weather')); }
  catch (e) {
    $('w-cond').textContent = '기상청(KMA) 데이터를 불러오지 못했습니다';
    $('w-src').textContent = 'Korea Meteorological Administration (KMA) · 응답 없음';
    $('w-src').classList.add('fallback');
  }
}
const refreshSide = () => Promise.allSettled([loadLogs(), loadStats(), loadHistory()]);

async function withBtn(btn, fn) {
  btn.disabled = true;
  try { await fn(); } catch (e) { console.error(e); } finally { btn.disabled = false; await refreshSide(); }
}
$('btn-sync').onclick = e => withBtn(e.currentTarget, async () => renderWeather(await getJSON('/api/sync', { method: 'POST' })));
$('btn-report').onclick = e => withBtn(e.currentTarget, async () => {
  const r = await getJSON('/api/report', { method: 'POST' });
  const box = $('report'); box.style.display = 'block';
  box.innerHTML = `<b>리포트 (${esc(r.generated_at)})</b><br>${esc(r.summary)}`;
});

(async () => { await loadWeather(); await refreshSide(); })();
setInterval(loadLogs, 5000);
setInterval(() => { loadStats(); loadHistory(); }, 30000);
setInterval(loadWeather, 5 * 60 * 1000);   // 백엔드 캐시(5분)와 맞춤

(() => {
  const REFRESH_MS = 60 * 1000;
  const ICON = {
    "맑음": "☀️", "구름많음": "⛅", "흐림": "☁️",
    "비": "🌧️", "비/눈": "🌨️", "눈": "❄️",
    "빗방울": "🌦️", "빗방울/눈날림": "🌨️", "눈날림": "🌨️",
  };

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
  const fmtTime = (iso) => {
    const d = new Date(iso);
    return isNaN(d) ? iso : d.toLocaleString("ko-KR", {
      month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
    });
  };

  function renderCurrent(d) {
    document.getElementById("current").innerHTML = `
      <div class="loc">${esc(d.location)} (격자 ${esc(d.nx)}, ${esc(d.ny)})</div>
      <div class="temp">${esc(d.temperature)}<small>℃</small></div>
      <div class="cond">${ICON[d.condition] ?? "🌡️"} ${esc(d.condition)}</div>
      <div class="meta">관측 ${esc(fmtTime(d.timestamp))} · ${esc(d.source)}</div>`;
  }

  function renderError(msg) {
    document.getElementById("current").innerHTML =
      `<div class="error">날씨 정보를 가져오지 못했습니다</div><div class="meta">${esc(msg)}</div>`;
  }

  function renderHistory(rows) {
    const tbody = document.getElementById("history");
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="3">데이터 없음</td></tr>`;
      return;
    }
    tbody.innerHTML = rows.map((r) => `
      <tr>
        <td>${esc(fmtTime(r.timestamp))}</td>
        <td class="num">${esc(r.temperature)}℃</td>
        <td>${ICON[r.condition] ?? ""} ${esc(r.condition)}</td>
      </tr>`).join("");
  }

  async function load() {
    try {
      const res = await fetch("/api/weather", { cache: "no-store" });
      const body = await res.json();
      if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
      renderCurrent(body);
    } catch (e) {
      renderError(e.message);
    }
    try {
      const res = await fetch("/api/weather/history?limit=12", { cache: "no-store" });
      renderHistory(await res.json());
    } catch (_) { /* 기록 조회 실패는 무시 */ }
    document.getElementById("updated").textContent =
      "갱신 " + new Date().toLocaleTimeString("ko-KR");
  }

  load();
  setInterval(load, REFRESH_MS);
})();

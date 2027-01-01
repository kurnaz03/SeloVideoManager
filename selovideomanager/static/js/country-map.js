(() => {
  const panel = document.getElementById("country-map");
  if (!panel) return;
  const map = panel.querySelector(".cm-map");
  const wrap = panel.querySelector(".cm-map-wrap");
  const tip = panel.querySelector(".cm-tooltip");
  const list = panel.querySelector(".cm-list");
  const status = panel.querySelector(".cm-status");
  const total = panel.querySelector(".cm-total");
  const viewersLink = panel.querySelector(".cm-viewers-link");
  const ns = "http://www.w3.org/2000/svg";
  const shapes = new Map();
  let counts = new Map(), selected = "", busy = false, signature = "";

  function ringPath(ring) {
    return ring.map(([lon, lat], index) =>
      (index ? "L" : "M") + ((lon + 180) * 2).toFixed(2) + "," +
      ((90 - lat) * 2).toFixed(2)).join("") + "Z";
  }
  function flag(code) {
    return /^[A-Z]{2}$/.test(code)
      ? String.fromCodePoint(...[...code].map(c => 127397 + c.charCodeAt(0))) : "🌐";
  }
  function highlight(code) {
    selected = counts.has(code) ? code : "";
    if (viewersLink) {
      viewersLink.hidden = !selected;
      if (selected) {
        const url = new URL(panel.dataset.viewers, window.location.origin);
        url.searchParams.set("country", selected);
        viewersLink.href = url.toString();
        viewersLink.textContent = counts.get(selected).name + " izleyicilerini göster →";
      }
    }
    for (const [key, paths] of shapes) {
      for (const path of paths) path.classList.toggle("is-selected", key === selected);
    }
    for (const button of list.querySelectorAll("button"))
      button.setAttribute("aria-pressed", String(button.dataset.code === selected));
  }
  function showTip(code, event) {
    const item = counts.get(code);
    if (!item) return;
    tip.textContent = item.name + " · " + item.count + " bağlantı";
    tip.hidden = false;
    const box = wrap.getBoundingClientRect();
    const x = event.clientX - box.left + 10, y = event.clientY - box.top + 10;
    tip.style.left = Math.max(0, Math.min(x, box.width - tip.offsetWidth - 4)) + "px";
    tip.style.top = Math.max(0, Math.min(y, box.height - tip.offsetHeight - 4)) + "px";
  }
  async function loadMap() {
    const response = await fetch(panel.dataset.geometry);
    if (!response.ok) throw new Error("map");
    const geo = await response.json();
    for (const feature of geo.features) {
      const code = feature.properties.code;
      const geometry = feature.geometry;
      if (!geometry || !["Polygon", "MultiPolygon"].includes(geometry.type)) continue;
      const polygons = geometry.type === "Polygon" ? [geometry.coordinates] : geometry.coordinates;
      const path = document.createElementNS(ns, "path");
      path.setAttribute("d", polygons.map(poly => poly.map(ringPath).join("")).join(""));
      path.setAttribute("fill-rule", "evenodd");
      path.classList.add("cm-land");
      map.appendChild(path);
      if (!code) continue;
      if (!shapes.has(code)) shapes.set(code, []);
      shapes.get(code).push(path);
      path.addEventListener("pointermove", e => showTip(code, e));
      path.addEventListener("pointerleave", () => { tip.hidden = true; });
      path.addEventListener("click", () => highlight(selected === code ? "" : code));
    }
    paint();
  }
  function paint() {
    for (const [code, paths] of shapes)
      for (const path of paths) path.classList.toggle("is-active", counts.has(code));
    highlight(selected);
  }
  function render(data) {
    counts = new Map((data.countries || []).map(c => [c.code, c]));
    total.textContent = Number(data.total || 0).toLocaleString("tr-TR");
    list.replaceChildren();
    const max = Math.max(1, ...[...counts.values()].map(c => c.count));
    for (const item of counts.values()) {
      const button = document.createElement("button");
      button.type = "button"; button.className = "cm-country"; button.dataset.code = item.code;
      const icon = document.createElement("span"); icon.className = "cm-flag"; icon.textContent = flag(item.code);
      const name = document.createElement("span"); name.textContent = item.name;
      const number = document.createElement("strong"); number.textContent = item.count.toLocaleString("tr-TR");
      const bar = document.createElement("span"); bar.className = "cm-bar";
      const fill = document.createElement("i"); fill.style.width = (100 * item.count / max) + "%";
      bar.appendChild(fill); button.append(icon, name, number, bar);
      button.addEventListener("click", () => highlight(selected === item.code ? "" : item.code));
      list.appendChild(button);
    }
    if (selected && !counts.has(selected)) selected = "";
    paint();
    status.textContent = data.unknown ? data.unknown + " bağlantının ülke bilgisi bekleniyor."
      : counts.size ? "" : "Şu anda ülke bilgisi bulunan bağlantı yok.";
  }
  async function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const response = await fetch(panel.dataset.countries, {cache:"no-store"});
      if (!response.ok) throw new Error("data");
      const data = await response.json();
      const next = JSON.stringify([data.countries, data.unknown, data.total]);
      if (next !== signature) { signature = next; render(data); }
    } catch (_) {
      signature = "";
      status.textContent = "Ülke bilgileri alınamadı. Tekrar denenecek.";
    } finally { busy = false; }
  }
  loadMap().catch(() => { status.textContent = "Harita yüklenemedi. Sayfayı yenileyin."; });
  refresh();
  window.setInterval(refresh, 30000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
})();

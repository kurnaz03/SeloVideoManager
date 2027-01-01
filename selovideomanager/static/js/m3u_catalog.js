(() => {
  const panel = document.querySelector("[data-m3u-import]");
  const browser = document.querySelector("[data-m3u-browser]");
  const status = document.querySelector("[data-m3u-status]");
  const items = document.querySelector("[data-m3u-items]");
  const search = document.querySelector("#m3u-search");
  const kind = document.querySelector("#m3u-kind");
  const prev = document.querySelector("[data-m3u-prev]");
  const next = document.querySelector("[data-m3u-next]");
  const pageLabel = document.querySelector("[data-m3u-page]");
  const form = document.querySelector("[data-download-form]");
  const csrf = form.dataset.csrf;
  const sourceSelect = form.querySelector("[data-download-source]");
  const catalog = document.querySelector(".m3u-catalog");
  let page = 1, total = 0, sequence = 0, timer, poll;

  async function load() {
    if (sourceSelect.value !== "m3u") return;
    const current = ++sequence;
    const params = new URLSearchParams({page: String(page), q: search.value.trim(), kind: kind.value});
    try {
      const response = await fetch("/downloader/m3u/items?" + params, {cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Could not read list.");
      if (current !== sequence) return;
      clearTimeout(poll);
      page = data.page;
      total = data.total;
      browser.hidden = !data.count;
      status.textContent = data.status === "loading"
        ? "Liste yükleniyor… " + data.progress.toLocaleString("tr-TR") + " içerik"
        : data.status === "error" ? data.error
        : data.count ? data.count.toLocaleString("tr-TR") + " içerik yüklendi." +
          (data.truncated ? " İlk 100.000 içerik gösteriliyor." : "") : "M3U bağlantısını girerek başlayın.";
      if (data.status === "loading") poll = setTimeout(load, 3000);
      items.replaceChildren();
      for (const item of data.items) {
        const row = document.createElement("div");
        row.className = "m3u-item";
        const text = document.createElement("span");
        const title = document.createElement("strong");
        title.textContent = item.name;
        const detail = document.createElement("small");
        detail.textContent = ({movie: "Film", series: "Dizi", unknown: "Unknown type"})[item.kind] +
          (item.group_name ? " · " + item.group_name : "");
        text.append(title, detail);
        const button = document.createElement("button");
        button.type = "button";
        button.className = "button button-light";
        button.textContent = "Select";
        button.addEventListener("click", async () => {
          button.disabled = true;
          try {
            const response = await fetch("/downloader/m3u/items/" + item.id, {cache: "no-store"});
            const selected = await response.json();
            if (!response.ok) throw new Error(selected.error || "Could not select content.");
            const source = form.querySelector("[data-download-source]");
            const target = form.querySelector("[data-download-target]");
            source.value = selected.source_type;
            source.dispatchEvent(new Event("change"));
            if (selected.kind !== "unknown") {
              target.value = selected.kind;
              target.dispatchEvent(new Event("change"));
            }
            form.elements.url.value = selected.url;
            form.elements.url.dispatchEvent(new Event("input"));
            const titleInput = form.querySelector("[data-movie-title]");
            titleInput.value = selected.name;
            titleInput.dispatchEvent(new Event("input"));
            form.dataset.playlistItemId = String(selected.id);
            status.textContent = selected.name + " seçildi. Hedef kategori ve gerekiyorsa sezonu seçip kuyruğa ekleyin.";
            form.scrollIntoView({behavior: "smooth", block: "start"});
          } catch (error) {
            status.textContent = error.message;
          } finally {
            button.disabled = false;
          }
        });
        row.append(text, button);
        items.append(row);
      }
      const pages = Math.max(1, Math.ceil(total / 50));
      pageLabel.textContent = page + " / " + pages + " · " + total.toLocaleString("tr-TR") + " sonuç";
      prev.disabled = page <= 1;
      next.disabled = page >= pages;
    } catch (error) {
      if (current === sequence) {
        status.textContent = error.message || "Could not read list.";
        poll = setTimeout(load, 5000);
      }
    }
  }

  panel.addEventListener("submit", async event => {
    event.preventDefault();
    const button = panel.querySelector("button");
    button.disabled = true;
    try {
      const response = await fetch("/downloader/m3u/import", {
        method: "POST", headers: {"Content-Type": "application/json", "X-CSRFToken": csrf},
        body: JSON.stringify({url: panel.querySelector("input").value.trim()})
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Could not load list.");
      page = 1;
      status.textContent = "Loading list…";
      await load();
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  search.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => { page = 1; load(); }, 350);
  });
  kind.addEventListener("change", () => { page = 1; load(); });
  prev.addEventListener("click", () => { if (page > 1) { page--; load(); } });
  next.addEventListener("click", () => { if (page * 50 < total) { page++; load(); } });
  function updateCatalog() {
    catalog.hidden = sourceSelect.value !== "m3u";
    if (catalog.hidden) {
      clearTimeout(poll);
      sequence++;
    } else {
      load();
    }
  }
  sourceSelect.addEventListener("change", updateCatalog);
  updateCatalog();
})();

(() => {
  const form = document.querySelector("[data-download-form]");
  const body = document.querySelector("[data-download-jobs]");
  const message = document.querySelector("[data-download-message]");
  const sourceSelect = document.querySelector("[data-download-source]");
  const targetSelect = document.querySelector("[data-download-target]");
  const qualityField = document.querySelector("[data-quality-field]");
  const qualitySelect = document.querySelector("#download-quality");
  const categoryBlocks = [...document.querySelectorAll("[data-category-for]")];
  const csrf = form.dataset.csrf || "";
  const escapeHtml = value => String(value).replace(/[&<>"']/g, char => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[char]);
  const labels = {
    queued: "Sırada", downloading: "İndiriliyor", completed: "Tamamlandı", failed: "Hata"
  };
  const qualityLabels = {
    best: "En yüksek", "1080": "1080p", "720": "720p", "480": "480p"
  };
  function updateFormOptions() {
    const source = sourceSelect.value;
    const target = targetSelect.value;
    qualityField.hidden = source !== "youtube";
    qualitySelect.disabled = source !== "youtube";
    for (const block of categoryBlocks) {
      const visible = block.dataset.categoryFor === target;
      block.hidden = !visible;
      const select = block.querySelector("select");
      select.disabled = !visible;
      select.required = visible;
    }
  }
  async function refresh() {
    try {
      const response = await fetch("/downloader/jobs", {cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error("Kuyruk alınamadı.");
      if (!data.jobs.length) {
        body.innerHTML = '<tr><td colspan="7" class="empty-state">Henüz indirme eklenmedi.</td></tr>';
        return;
      }
      body.innerHTML = data.jobs.map(job => {
        const name = job.file_name || job.url;
        const percent = Math.max(0, Math.min(100, Number(job.progress) || 0));
        const source = job.source_type === "direct" ? "Doğrudan" : "YouTube";
        const target = (job.target_type === "series" ? "Dizi" : "Film") +
          (job.category_name ? " · " + job.category_name : "");
        return '<tr><td class="download-name">' + escapeHtml(name) +
          (job.error ? '<small class="error">' + escapeHtml(job.error) + '</small>' : '') +
          '</td><td>' + source + '</td><td>' + escapeHtml(target) +
          '</td><td>' + escapeHtml(qualityLabels[job.quality] || job.quality) +
          '</td><td>' + escapeHtml(labels[job.status] || job.status) +
          '</td><td class="download-progress"><progress max="100" value="' + percent + '"></progress><small>' +
          percent.toFixed(1) + '%</small></td><td>' +
          (job.file_name ? escapeHtml(job.file_name) : '—') + '</td></tr>';
      }).join("");
    } catch (error) {
      body.innerHTML = '<tr><td colspan="7" class="empty-state">İndirme durumu alınamadı.</td></tr>';
    }
  }
  sourceSelect.addEventListener("change", () => {
    const url = form.elements.url;
    url.placeholder = sourceSelect.value === "youtube"
      ? "https://www.youtube.com/watch?v=..."
      : "https://site.com/video.mp4";
    updateFormOptions();
  });
  targetSelect.addEventListener("change", updateFormOptions);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    message.hidden = false;
    message.className = "notice";
    message.textContent = "İndirme kuyruğa ekleniyor…";
    const categorySelect = document.querySelector('[data-category-select="' + targetSelect.value + '"]');
    const payload = {
      url: form.elements.url.value.trim(),
      source_type: sourceSelect.value,
      target_type: targetSelect.value,
      category_id: categorySelect.value,
      quality: qualitySelect.value
    };
    try {
      const response = await fetch("/downloader/jobs", {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-CSRFToken": csrf},
        body: JSON.stringify(payload)
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "İndirme eklenemedi.");
      message.className = "notice success";
      message.textContent = "İndirme kuyruğa eklendi. Önceki işler tamamlanınca başlayacak.";
      form.elements.url.value = "";
      refresh();
    } catch (error) {
      message.className = "notice error";
      message.textContent = error.message;
    }
  });
  document.querySelector("[data-download-refresh]").addEventListener("click", refresh);
  updateFormOptions();
  refresh();
  setInterval(refresh, 3000);
})();

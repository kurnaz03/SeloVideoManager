(() => {
  const form = document.querySelector("[data-download-form]");
  const body = document.querySelector("[data-download-jobs]");
  const message = document.querySelector("[data-download-message]");
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const escapeHtml = value => String(value).replace(/[&<>"']/g, char => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[char]);
  const labels = {
    queued: "Sırada", downloading: "İndiriliyor", completed: "Tamamlandı", failed: "Hata"
  };
  async function refresh() {
    try {
      const response = await fetch("/downloader/jobs", {cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error("Kuyruk alınamadı.");
      if (!data.jobs.length) {
        body.innerHTML = '<tr><td colspan="5" class="empty-state">Henüz indirme eklenmedi.</td></tr>';
        return;
      }
      body.innerHTML = data.jobs.map(job => {
        const name = job.file_name || job.url;
        const percent = Math.max(0, Math.min(100, Number(job.progress) || 0));
        return '<tr><td class="download-name">' + escapeHtml(name) +
          (job.error ? '<small class="error">' + escapeHtml(job.error) + '</small>' : '') +
          '</td><td>' + escapeHtml(job.quality) + '</td><td>' + escapeHtml(labels[job.status] || job.status) +
          '</td><td><progress max="100" value="' + percent + '"></progress><small>' + percent.toFixed(1) + '%</small></td><td>' +
          (job.file_name ? escapeHtml(job.file_name) : '—') + '</td></tr>';
      }).join("");
    } catch (error) {
      body.innerHTML = '<tr><td colspan="5" class="empty-state">İndirme durumu alınamadı.</td></tr>';
    }
  }
  form.addEventListener("submit", async event => {
    event.preventDefault();
    message.hidden = false;
    message.className = "notice";
    message.textContent = "İndirme kuyruğa ekleniyor…";
    const payload = {
      url: form.elements.url.value.trim(),
      quality: form.elements.quality.value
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
      message.textContent = "İndirme kuyruğa eklendi.";
      form.elements.url.value = "";
      refresh();
    } catch (error) {
      message.className = "notice error";
      message.textContent = error.message;
    }
  });
  document.querySelector("[data-download-refresh]").addEventListener("click", refresh);
  refresh();
  setInterval(refresh, 4000);
})();

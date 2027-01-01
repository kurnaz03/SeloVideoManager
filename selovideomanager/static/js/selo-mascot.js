(() => {
  const mascot = document.getElementById("selo-mascot");
  if (!mascot) return;
  const title = mascot.querySelector(".selo-mascot-title"), message = mascot.querySelector(".selo-mascot-message");
  let timer, state = "", lastUpdate = "", errorText = "";
  const dialog = document.getElementById("selo-error-dialog"), bubble = mascot.querySelector(".selo-mascot-bubble");
  const detail = mascot.querySelector(".selo-mascot-detail");
  const mascotLink = document.createElement("a");
  mascotLink.className = "selo-mascot-home";
  mascotLink.href = document.getElementById("selo-notification-link")?.href || "#";
  mascotLink.setAttribute("aria-label", "Selo Bildirim Merkezi");
  mascotLink.title = "Bildirim Merkezi";
  const character = mascot.querySelector(".selo-character");
  if (character && document.getElementById("selo-notification-link")) {
    character.replaceWith(mascotLink);
    mascotLink.appendChild(character);
  }
  let previousFocus, retryAction = null;
  function hintFor(text) {
    if (/unsupported channel layout|aac.*encoder|opening encoder/i.test(text))
      return "Ses kanal düzenini ve seçilen ses kodlayıcısını kontrol edin. Gerekirse uyumlu bir ses profili seçin.";
    if (/database is locked|sqlite.*locked/i.test(text))
      return "Veritabanında eşzamanlı işlem olabilir. Biraz bekleyip yeniden deneyin ve servis günlüğünü kontrol edin.";
    if (/permission denied|erişim izni/i.test(text))
      return "Servis kullanıcısının ilgili dosya ve dizin izinlerini kontrol edin.";
    if (/403|forbidden/i.test(text))
      return "Erişim yetkisini ve varsa oturum bilgilerini kontrol edin.";
    if (/404|not found|bulunamadı/i.test(text))
      return "Dosya veya bağlantı yolunun mevcut ve erişilebilir olduğunu kontrol edin.";
    if (/429|too many requests/i.test(text))
      return "İstek sınırına ulaşılmış olabilir. Bir süre bekleyip tekrar deneyin.";
    if (/ffmpeg|codec|encoder/i.test(text))
      return "FFmpeg hata çıktısını ve seçilen video ile ses profilini kontrol edin.";
    return "İşlemin ayrıntılı günlüğünü kontrol edin. Bu mesaj tek başına kesin nedeni belirlemeye yetmeyebilir.";
  }
  function openDetails(text, options = {}) {
    if (!dialog) return;
    const value = String(text || errorText || "Ayrıntılı hata mesajı sağlanmadı.");
    dialog.querySelector(".selo-error-text").textContent = value;
    dialog.querySelector(".selo-error-hint p").textContent = hintFor(value);
    retryAction = typeof options.retry === "function" ? options.retry : null;
    dialog.querySelector(".selo-error-retry").hidden = !retryAction;
    dialog.querySelector(".selo-error-feedback").textContent = "";
    if (!dialog.open) { previousFocus = document.activeElement; dialog.showModal(); }
  }
  if (dialog) {
    dialog.querySelector(".selo-error-close").onclick = dialog.querySelector(".selo-error-done").onclick = () => dialog.close();
    dialog.querySelector(".selo-error-retry").onclick = () => {
      const action = retryAction;
      dialog.close();
      if (action) action();
    };
    dialog.querySelector(".selo-error-copy").onclick = async () => {
      const feedback = dialog.querySelector(".selo-error-feedback");
      const report = (dialog.querySelector(".selo-error-text").textContent + "\n\nKontrol önerisi: " +
        dialog.querySelector(".selo-error-hint p").textContent)
        .replace(/([?&](?:password|passwd|token|api_key|apikey|key|secret|username|user)=)[^&\s]+/gi, "$1[redacted]")
        .replace(/(https?:\/\/)[^/\s@]+@/gi, "$1[redacted]@")
        .replace(/(\/(?:live|movie|series)\/)[^/\s]+\/[^/\s]+\//gi, "$1[redacted]/[redacted]/");
      try {
        if (!navigator.clipboard?.writeText) throw new Error("clipboard unavailable");
        await navigator.clipboard.writeText(report);
        feedback.textContent = "Rapor kopyalandı.";
      } catch (_) {
        const field = document.createElement("textarea");
        field.value = report; field.setAttribute("readonly", "");
        field.style.position = "fixed"; field.style.opacity = "0";
        dialog.appendChild(field); field.select();
        let copied = false;
        try { copied = document.execCommand("copy"); } catch (_) {}
        field.remove();
        feedback.textContent = copied ? "Rapor kopyalandı." : "Kopyalama izni yok. Hata metnini seçerek kopyalayabilirsiniz.";
      }
    };
    dialog.addEventListener("close", () => { retryAction = null; if (previousFocus?.isConnected) previousFocus.focus(); });
    dialog.addEventListener("click", event => { if (event.target === dialog) dialog.close(); });
  }
  bubble.addEventListener("click", () => { if (state === "error") openDetails(errorText); });
  const updateLink = document.createElement("a");
  updateLink.className = "selo-mascot-update-link";
  updateLink.textContent = "Güncellemeleri aç →";
  updateLink.hidden = true;
  bubble.appendChild(updateLink);
  const titles = {update:"Selo’dan güncelleme",welcome:"Selo",loading:"Selo bekliyor",success:"Selo sevindi!",error:"Selo uyarıyor"};
  function hide() { clearTimeout(timer); mascot.hidden = true; state = ""; }
  function show(next, text, duration) {
    if (!Object.hasOwn(titles, next)) return;
    clearTimeout(timer);
    mascot.dataset.state = next;
    title.textContent = titles[next];
    errorText = next === "error" ? String(text || "") : "";
    detail.hidden = next !== "error";
    updateLink.hidden = next !== "update";
    message.textContent = String(text || "").slice(0, 180);
    mascot.hidden = false;
    state = next;
    if (duration !== 0) timer = setTimeout(hide, duration || (next === "error" ? 8500 : 5500));
  }
  mascot.querySelector(".selo-mascot-close").addEventListener("click", hide);
  window.SeloMascot = {show, hide, openDetails};
  function notice() {
    const notices = [...document.querySelectorAll(".notice")];
    const error = notices.find(n => n.matches(".error,.danger,.alert-danger"));
    const firstErrorText = error?.textContent.trim();
    const success = notices.find(n => n.matches(".success"));
    for (const node of notices.filter(n => n.matches(".error,.danger,.alert-danger"))) {
      const text = node.textContent.trim(), button = document.createElement("button");
      button.type = "button"; button.className = "selo-notice-detail"; button.textContent = "Hata ayrıntıları →";
      button.onclick = () => openDetails(text);
      node.appendChild(button);
      node.addEventListener("click", event => { if (!event.target.closest("button,a")) openDetails(text); });
    }
    if (error) { show("error", firstErrorText); return true; }
    if (success) { show("success", success.textContent.trim()); return true; }
    return false;
  }
  const hadNotice = notice();
  const update = document.getElementById("update-available-notice");
  if (update) {
    const updateDetail = document.createElement("button");
    updateDetail.type = "button"; updateDetail.className = "selo-notice-detail"; updateDetail.hidden = true;
    updateDetail.textContent = "Hata ayrıntıları →";
    updateDetail.onclick = () => openDetails(update.querySelector("#update-card-description")?.textContent.trim());
    update.querySelector(".update-card-content")?.appendChild(updateDetail);
    update.addEventListener("click", event => {
      if (update.dataset.state === "failed" && !event.target.closest("button,a"))
        openDetails(update.querySelector("#update-card-description")?.textContent.trim());
    });
    function updateState() {
      updateDetail.hidden = update.hidden || update.dataset.state !== "failed";
      if (update.hidden) { if (state === "update") hide(); return; }
      const stage = update.dataset.state;
      const key = stage + ":" + (update.querySelector("#update-available-version")?.textContent || "").trim();
      if (key === lastUpdate) return;
      lastUpdate = key;
      if (stage === "available" && update.dataset.mascotOnly === "1") {
        const link = update.querySelector(".update-card-link");
        if (link) updateLink.href = link.href;
        const version = (update.querySelector("#update-available-version")?.textContent || "").trim();
        show("update", (version ? version + " " : "Yeni ") + "sürüm mevcut. Güncellemeleri açabilirsin.", 0);
      }
      else if (["downloading","installing","restarting"].includes(stage)) show("loading","Güncelleme devam ediyor…",0);
      else if (stage === "complete" && update.dataset.hideComplete !== "1") show("success","Güncelleme tamamlandı!");
      else if (stage === "failed") {
        const reason = update.querySelector("#update-card-description")?.textContent.trim();
        show("error", reason || "Güncelleme başarısız oldu.");
      }
      else if (state === "loading") hide();
    }
    new MutationObserver(updateState).observe(update,{attributes:true,attributeFilter:["data-state","hidden"]});
    updateState();
  }
  if (!hadNotice && !state && document.querySelector(".topbar-title")?.textContent.trim() === "Dashboard") {
    try {
      if (!sessionStorage.getItem("selo-welcomed")) {
        sessionStorage.setItem("selo-welcomed","1");
        show("welcome","Hoş geldin kral!");
      }
    } catch (_) { show("welcome","Hoş geldin!"); }
  }
  document.addEventListener("submit", event => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form.method.toLowerCase() !== "post" ||
        form.target === "_blank") return;
    setTimeout(() => {
      if (!event.defaultPrevented) show("loading","İşlem sürüyor…",12000);
    }, 0);
  });
})();

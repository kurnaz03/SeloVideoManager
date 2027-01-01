(() => {
  const mascot = document.getElementById("selo-mascot");
  if (!mascot) return;
  const title = mascot.querySelector(".selo-mascot-title"), message = mascot.querySelector(".selo-mascot-message");
  let timer, state = "", lastUpdate = "";
  const titles = {welcome:"Selo",loading:"Selo bekliyor",success:"Selo sevindi!",error:"Selo uyarıyor"};
  function hide() { clearTimeout(timer); mascot.hidden = true; state = ""; }
  function show(next, text, duration) {
    if (!Object.hasOwn(titles, next)) return;
    clearTimeout(timer);
    mascot.dataset.state = next;
    title.textContent = titles[next];
    message.textContent = String(text || "").slice(0, 180);
    mascot.hidden = false;
    state = next;
    if (duration !== 0) timer = setTimeout(hide, duration || (next === "error" ? 8500 : 5500));
  }
  mascot.querySelector(".selo-mascot-close").addEventListener("click", hide);
  window.SeloMascot = {show, hide};
  function notice() {
    const notices = [...document.querySelectorAll(".notice")];
    const error = notices.find(n => n.matches(".error,.danger,.alert-danger"));
    const success = notices.find(n => n.matches(".success"));
    if (error) { show("error", error.textContent.trim()); return true; }
    if (success) { show("success", success.textContent.trim()); return true; }
    return false;
  }
  const hadNotice = notice();
  const update = document.getElementById("update-available-notice");
  if (update) {
    function updateState() {
      if (update.hidden) return;
      const stage = update.dataset.state;
      const key = stage + ":" + (update.querySelector("#update-available-version")?.textContent || "").trim();
      if (key === lastUpdate) return;
      lastUpdate = key;
      if (["downloading","installing","restarting"].includes(stage)) show("loading","Güncelleme devam ediyor…",0);
      else if (stage === "complete" && update.dataset.hideComplete !== "1") show("success","Güncelleme tamamlandı!");
      else if (stage === "failed") show("error","Güncelleme başarısız oldu.");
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

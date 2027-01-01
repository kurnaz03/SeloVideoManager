(() => {
  const root = document.querySelector("[data-youtube-session]");
  if (!root) return;
  const base = root.dataset.base;
  const csrf = root.dataset.csrf;
  const message = root.querySelector("[data-session-message]");
  const browserMessage = root.querySelector("[data-browser-message]");
  const openButton = root.querySelector("[data-session-open]");
  const image = root.querySelector("[data-session-screen]");
  const controls = root.querySelector("[data-session-controls]");
  const tag = root.querySelector("[data-session-tag]");
  const syncButton = root.querySelector("[data-session-sync]");
  const progress = root.querySelector("[data-sync-progress]");
  const percent = root.querySelector("[data-sync-percent]");
  const syncMessage = root.querySelector("[data-sync-message]");
  const lastSync = root.querySelector("[data-last-sync]");
  let opened = false, syncing = false, remoteSync = false, checkingStatus = false,
      refreshing = false, acting = false, opening = false, closed = false;
  const dateFormat = new Intl.DateTimeFormat("tr-TR", {
    timeZone:"Europe/Berlin", day:"2-digit", month:"2-digit", year:"numeric",
    hour:"2-digit", minute:"2-digit", second:"2-digit", hourCycle:"h23"
  });
  function showTransfer(result) {
    const state = result.sync || {};
    remoteSync = state.state === "running";
    const value = Math.max(0, Math.min(100, Number(state.progress) || 0));
    progress.value = value;
    percent.textContent = value + "%";
    syncMessage.textContent = state.message || "Waiting for transfer.";
    progress.closest(".cookie-transfer").dataset.state = state.state || "idle";
    syncButton.disabled = syncing || remoteSync;
    if (result.last_sync) {
      const date = new Date(result.last_sync);
      if (!Number.isNaN(date.getTime())) {
        lastSync.dateTime = result.last_sync;
        lastSync.textContent = dateFormat.format(date) + " (Almanya saati)";
      }
    } else {
      lastSync.removeAttribute("datetime");
      lastSync.textContent = "Not transferred yet";
    }
  }
  const api = async (path, data) => {
    const response = await fetch(base + path, {
      method: data === undefined ? "GET" : "POST",
      headers: {"Content-Type": "application/json", "X-CSRFToken": csrf},
      body: data === undefined ? undefined : JSON.stringify(data),
      cache: "no-store"
    });
    let result;
    try { result = await response.json(); }
    catch (_) { throw new Error("Check your panel session and refresh the page."); }
    if (!response.ok) throw new Error(result.message || result.error || "Could not complete operation.");
    return result;
  };
  async function status() {
    if (checkingStatus) return;
    checkingStatus = true;
    try {
      const result = await api("status");
      message.textContent = result.message;
      tag.textContent = result.has_cookies ? "Session saved" : "Waiting for login";
      tag.classList.toggle("success", result.has_cookies);
      showTransfer(result);
    } catch (error) {
      message.textContent = error.message;
    } finally { checkingStatus = false; }
  }
  async function sync() {
    if (syncing || remoteSync || document.hidden) return;
    syncing = true;
    syncButton.disabled = true;
    progress.value = 5;
    percent.textContent = "5%";
    syncMessage.textContent = "Starting transfer…";
    try {
      const result = await api("sync", {});
      if (!result.ok) message.textContent = result.message;
    } catch (error) {
      message.textContent = error.message;
    } finally { syncing = false; syncButton.disabled = remoteSync; await status(); }
  }
  async function screen() {
    if (!opened || refreshing || acting || document.hidden) return;
    refreshing = true;
    try {
      const result = await api("screen", {});
      image.src = result.image;
    } catch (error) {
      browserMessage.textContent = error.message;
    } finally { refreshing = false; }
  }
  async function action(payload) {
    if (acting) return;
    acting = true;
    try { await api("action", payload); }
    catch (error) { browserMessage.textContent = error.message; }
    finally { acting = false; screen(); }
  }
  async function openBrowser() {
    if (opening) return false;
    opening = true;
    openButton.disabled = true;
    browserMessage.textContent = "Starting browser…";
    try {
      let state = await api("start", {});
      for (let attempt = 0; !state.ready && attempt < 30 && !closed; attempt++) {
        await new Promise(resolve => setTimeout(resolve, 1500));
        state = await api("browser-status");
      }
      if (!state.ready) throw new Error("Could not connect to browser. Check installation and logs.");
      if (closed) return false;
      opened = true;
      controls.hidden = false;
      browserMessage.textContent = "";
      await screen();
      return true;
    } catch (error) {
      browserMessage.textContent = error.message;
      return false;
    } finally { opening = false; openButton.disabled = false; }
  }
  openButton.addEventListener("click", openBrowser);
  root.querySelector("[data-session-youtube]").addEventListener("click", async () => {
    if (await openBrowser()) await action({kind: "youtube"});
  });
  syncButton.addEventListener("click", sync);
  root.querySelector("[data-session-clear]").addEventListener("click", async () => {
    if (!window.confirm("Delete the YouTube session cookies stored on the server?")) return;
    try {
      await api("clear", {});
      await status();
    } catch (error) { message.textContent = error.message; }
  });
  root.querySelectorAll("[data-session-key]").forEach(button => button.addEventListener("click", () =>
    action({kind: "key", key: button.dataset.sessionKey})
  ));
  root.querySelectorAll("[data-session-scroll]").forEach(button => button.addEventListener("click", () =>
    action({kind: "scroll", direction: button.dataset.sessionScroll})
  ));
  root.querySelector("[data-session-text-form]").addEventListener("submit", event => {
    event.preventDefault();
    const input = root.querySelector("#session-text");
    const text = input.value;
    input.value = "";
    if (text) action({kind: "text", text});
  });
  image.addEventListener("click", event => {
    const rect = image.getBoundingClientRect();
    action({kind: "click",
      x: Math.round((event.clientX - rect.left) * image.naturalWidth / rect.width),
      y: Math.round((event.clientY - rect.top) * image.naturalHeight / rect.height)
    });
  });
  status();
  const statusTimer = setInterval(status, 10000);
  const transferTimer = setInterval(() => { if (syncing || remoteSync) status(); }, 1000);
  const screenTimer = setInterval(screen, 2500);
  window.addEventListener("pagehide", () => {
    closed = true;
    opened = false;
    clearInterval(statusTimer);
    clearInterval(transferTimer);
    clearInterval(screenTimer);
  });
})();



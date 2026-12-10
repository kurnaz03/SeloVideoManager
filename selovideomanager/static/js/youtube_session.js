(() => {
  const root = document.querySelector("[data-youtube-session]");
  if (!root) return;
  const base = root.dataset.base;
  const csrf = root.dataset.csrf;
  const message = root.querySelector("[data-session-message]");
  const image = root.querySelector("[data-session-screen]");
  const controls = root.querySelector("[data-session-controls]");
  const tag = root.querySelector("[data-session-tag]");
  let opened = false, syncing = false, refreshing = false, acting = false;
  const api = async (path, data) => {
    const response = await fetch(base + path, {
      method: data === undefined ? "GET" : "POST",
      headers: {"Content-Type": "application/json", "X-CSRFToken": csrf},
      body: data === undefined ? undefined : JSON.stringify(data),
      cache: "no-store"
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.message || result.error || "İşlem tamamlanamadı.");
    return result;
  };
  async function status() {
    try {
      const result = await api("status");
      message.textContent = result.message;
      tag.textContent = result.has_cookies ? "Oturum kayıtlı" : "Giriş bekleniyor";
      tag.classList.toggle("success", result.has_cookies);
    } catch (error) {
      message.textContent = error.message;
    }
  }
  async function sync() {
    if (syncing || document.hidden) return;
    syncing = true;
    try {
      const result = await api("sync", {});
      if (result.ok) await status();
      else message.textContent = result.message;
    } catch (error) {
      message.textContent = error.message;
    } finally { syncing = false; }
  }
  async function screen() {
    if (!opened || refreshing || acting || document.hidden) return;
    refreshing = true;
    try {
      const result = await api("screen", {});
      image.src = result.image;
    } catch (error) {
      message.textContent = error.message;
    } finally { refreshing = false; }
  }
  async function action(payload) {
    if (acting) return;
    acting = true;
    try { await api("action", payload); }
    catch (error) { message.textContent = error.message; }
    finally { acting = false; screen(); }
  }
  root.querySelector("[data-session-open]").addEventListener("click", () => {
    opened = true;
    controls.hidden = false;
    screen();
  });
  root.querySelector("[data-session-youtube]").addEventListener("click", () => action({kind: "youtube"}));
  root.querySelector("[data-session-sync]").addEventListener("click", sync);
  root.querySelector("[data-session-clear]").addEventListener("click", async () => {
    if (!window.confirm("Sunucuda kayıtlı YouTube oturum çerezleri silinsin mi?")) return;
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
  sync();
  const statusTimer = setInterval(status, 10000);
  const syncTimer = setInterval(sync, 15000);
  const screenTimer = setInterval(screen, 2500);
  window.addEventListener("pagehide", () => {
    opened = false;
    clearInterval(statusTimer);
    clearInterval(syncTimer);
    clearInterval(screenTimer);
  });
})();

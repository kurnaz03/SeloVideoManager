(() => {
  const shell = document.querySelector(".app-shell");
  const toggle = document.getElementById("menu-toggle");
  const backdrop = document.getElementById("sidebar-backdrop");
  const sidebar = document.getElementById("app-sidebar");
  if (!shell || !toggle || !backdrop || !sidebar) return;

  const mobile = window.matchMedia("(max-width: 760px)");
  const key = "svm.sidebar.compact";
  let compact = false;
  try { compact = localStorage.getItem(key) === "1"; } catch {}

  sidebar.querySelectorAll(".nav-link, .sidebar-status").forEach((item) => {
    item.title = item.textContent.trim();
    if (item.matches(".nav-link")) item.setAttribute("aria-label", item.title);
  });

  function render(open = false) {
    const expanded = mobile.matches ? open : !compact;
    shell.classList.toggle("menu-compact", !mobile.matches && compact);
    shell.classList.toggle("menu-open", mobile.matches && open);
    sidebar.inert = mobile.matches && !open;
    toggle.setAttribute("aria-expanded", String(expanded));
    toggle.title = mobile.matches
      ? (open ? "Menüyü kapat" : "Menüyü aç")
      : (compact ? "Menüyü genişlet" : "Menüyü daralt");
    toggle.setAttribute("aria-label", toggle.title);
  }

  toggle.addEventListener("click", () => {
    if (mobile.matches) return render(!shell.classList.contains("menu-open"));
    compact = !compact;
    try { localStorage.setItem(key, compact ? "1" : "0"); } catch {}
    render();
  });
  backdrop.addEventListener("click", () => render());
  sidebar.addEventListener("click", (event) => {
    if (mobile.matches && event.target.closest("a")) render();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && shell.classList.contains("menu-open")) {
      render();
      toggle.focus();
    }
  });
  mobile.addEventListener("change", () => render());
  render();
})();

(() => {
  const root = document.querySelector("[data-settings-tabs]");
  if (!root) return;
  const tabs = Array.from(root.querySelectorAll('[role="tab"]'));
  const panels = Array.from(root.parentElement.querySelectorAll("[data-settings-panel]"));
  if (!tabs.length || !panels.length) return;

  function activate(tab, updateHash = false) {
    tabs.forEach((item) => {
      const selected = item === tab;
      item.setAttribute("aria-selected", String(selected));
      item.tabIndex = selected ? 0 : -1;
    });
    panels.forEach((panel) => {
      panel.hidden = panel.dataset.settingsPanel !== tab.dataset.settingsTab;
    });
    if (updateHash) history.replaceState(null, "", `${location.pathname}${location.search}#${tab.dataset.settingsTab}`);
  }

  const initialKey = location.hash.slice(1);
  activate(tabs.find((tab) => tab.dataset.settingsTab === initialKey) || tabs[0]);

  root.addEventListener("click", (event) => {
    const tab = event.target.closest('[role="tab"]');
    if (tab && tabs.includes(tab)) activate(tab, true);
  });
  root.addEventListener("keydown", (event) => {
    const current = tabs.indexOf(event.target.closest('[role="tab"]'));
    if (current < 0) return;
    let next = current;
    if (event.key === "ArrowRight") next = (current + 1) % tabs.length;
    else if (event.key === "ArrowLeft") next = (current - 1 + tabs.length) % tabs.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = tabs.length - 1;
    else return;
    event.preventDefault();
    tabs[next].focus();
    activate(tabs[next], true);
  });
})();

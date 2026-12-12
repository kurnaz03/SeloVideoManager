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

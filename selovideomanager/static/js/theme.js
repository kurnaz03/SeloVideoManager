(() => {
  const shell = document.querySelector(".app-shell");
  const toggle = document.getElementById("menu-toggle");
  const backdrop = document.getElementById("sidebar-backdrop");
  const sidebar = document.getElementById("app-sidebar");
  if (!shell || !toggle || !backdrop || !sidebar) return;

  const closeMenu = () => {
    shell.classList.remove("menu-open");
    toggle.setAttribute("aria-expanded", "false");
    toggle.setAttribute("aria-label", "Menüyü aç");
  };
  const openMenu = () => {
    shell.classList.add("menu-open");
    toggle.setAttribute("aria-expanded", "true");
    toggle.setAttribute("aria-label", "Menüyü kapat");
  };

  toggle.addEventListener("click", () => {
    shell.classList.contains("menu-open") ? closeMenu() : openMenu();
  });
  backdrop.addEventListener("click", closeMenu);
  sidebar.querySelectorAll("a").forEach((link) => link.addEventListener("click", closeMenu));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      closeMenu();
      toggle.focus();
    }
  });
  window.addEventListener("resize", () => {
    if (window.innerWidth > 760) closeMenu();
  });
})();

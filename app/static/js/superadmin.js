(() => {
  const sidebar = document.querySelector("#admin-sidebar");
  const toggle = document.querySelector(".admin-menu-toggle");
  const backdrop = document.querySelector(".admin-sidebar-backdrop");

  if (!sidebar || !toggle || !backdrop) return;

  const mobileQuery = window.matchMedia("(max-width: 760px)");
  document.body.classList.add("admin-nav-ready");

  const setOpen = (open) => {
    sidebar.classList.toggle("is-open", open);
    backdrop.classList.toggle("is-visible", open);
    toggle.setAttribute("aria-expanded", String(open));
    sidebar.inert = mobileQuery.matches && !open;
    sidebar.setAttribute("aria-hidden", String(mobileQuery.matches && !open));
    backdrop.inert = !open;
    backdrop.setAttribute("aria-hidden", String(!open));
    toggle.querySelector(".sr-only").textContent = open ? "Close navigation" : "Open navigation";
  };

  setOpen(false);
  mobileQuery.addEventListener("change", () => setOpen(false));

  toggle.addEventListener("click", () => {
    const open = toggle.getAttribute("aria-expanded") !== "true";
    setOpen(open);
    if (open) sidebar.querySelector(".admin-nav-link")?.focus();
    else toggle.focus();
  });

  backdrop.addEventListener("click", () => {
    setOpen(false);
    toggle.focus();
  });

  sidebar.querySelectorAll(".admin-nav-link").forEach((link) => {
    link.addEventListener("click", () => setOpen(false));
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && toggle.getAttribute("aria-expanded") === "true") {
      setOpen(false);
      toggle.focus();
    }
  });
})();

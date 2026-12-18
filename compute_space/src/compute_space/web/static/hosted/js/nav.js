// The nav carries the same bottle as the hero. While the hero's is on screen the nav's is
// collapsed away (the server renders the page in that state); it pops into the header once the
// hero's bottle passes under the nav bar.
(() => {
  const heroBottle = document.querySelector(".hero-art .bottle");
  if (!heroBottle) {
    document.body.classList.remove("hero-bottle-visible");
    return;
  }

  const navHeight = document.querySelector(".nav")?.offsetHeight ?? 56;
  new IntersectionObserver(
    ([entry]) => document.body.classList.toggle("hero-bottle-visible", entry.isIntersecting),
    { rootMargin: `-${navHeight}px 0px 0px 0px` },
  ).observe(heroBottle);
})();

// Narrow layouts fold the links into a panel behind the menu button. The width here matches the
// media query in base.css.
(() => {
  const nav = document.querySelector(".nav");
  const toggle = nav?.querySelector(".nav-toggle");
  if (!toggle) return;

  const setOpen = (open) => {
    nav.classList.toggle("nav-open", open);
    toggle.setAttribute("aria-expanded", String(open));
  };

  toggle.addEventListener("click", () => setOpen(!nav.classList.contains("nav-open")));

  // Anywhere else is a dismissal: another link, the page behind, Escape, or growing past the
  // width where the panel exists at all.
  nav.querySelectorAll(".nav-links a").forEach((link) =>
    link.addEventListener("click", () => setOpen(false)),
  );

  document.addEventListener("click", (event) => {
    if (!nav.contains(event.target)) setOpen(false);
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !nav.classList.contains("nav-open")) return;
    setOpen(false);
    toggle.focus();
  });

  window.matchMedia("(min-width: 821px)").addEventListener("change", (event) => {
    if (event.matches) setOpen(false);
  });
})();

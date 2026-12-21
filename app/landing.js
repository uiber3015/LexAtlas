/* Progressive enhancement: without JavaScript every navigation link is visible. */
(() => {
  "use strict";
  const button = document.querySelector(".lg-menu-toggle");
  const nav = document.getElementById("landing-nav");
  if (!button || !nav) return;

  const compact = window.matchMedia("(max-width: 760px)");
  let open = false;
  const render = () => {
    button.hidden = !compact.matches;
    button.setAttribute("aria-expanded", String(open));
    nav.hidden = compact.matches && !open;
  };
  render();

  button.addEventListener("click", () => {
    open = !open;
    render();
  });
  nav.addEventListener("click", (event) => {
    const link = event.target.closest("a");
    if (!compact.matches || !open || !link || !nav.contains(link)) return;
    open = false;
    render();
    const href = link.getAttribute("href") || "";
    const target = href.startsWith("#") ? document.getElementById(href.slice(1)) : null;
    (target || button).focus({ preventScroll: true });
  });
  document.addEventListener("focusin", (event) => {
    if (!compact.matches || !open || event.target === button || nav.contains(event.target)) return;
    open = false;
    render();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !compact.matches || !open) return;
    event.preventDefault();
    open = false;
    render();
    button.focus();
  });
  compact.addEventListener("change", () => {
    const focusedInNav = nav.contains(document.activeElement);
    const focusedOnButton = document.activeElement === button;
    open = false;
    render();
    if (compact.matches && focusedInNav) button.focus();
    else if (!compact.matches && focusedOnButton) nav.querySelector("a").focus();
  });
})();

(() => {
  "use strict";
  const carousel = document.getElementById("scene-preview");
  if (!carousel) return;
  const stage = carousel.querySelector(".lg-slides");
  const slides = [...stage.children];
  const controls = carousel.querySelector(".lg-scene-controls");
  const pages = [...controls.querySelectorAll("[aria-controls]")];
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
  let current = 0;
  let playing = !reduced.matches;
  let hovering = false;
  let timer;

  async function preview(slide) {
    const frame = slide.querySelector(".lg-screen-frame");
    try {
      const response = await fetch(slide.querySelector("a").href, {mode: "same-origin", redirect: "error"});
      if (!response.ok) throw new Error("preview unavailable");
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      page.querySelectorAll("script").forEach(script => script.remove());
      page.documentElement.style.overflow = "hidden";
      const view = document.createElement("iframe");
      // Same origin keeps local styles and icons available; scripts and forms stay disabled.
      view.setAttribute("sandbox", "allow-same-origin");
      view.tabIndex = -1;
      view.title = page.title;
      view.srcdoc = "<!doctype html>" + page.documentElement.outerHTML;
      frame.replaceChildren(view);
    } catch {
      frame.textContent = carousel.dataset?.previewError || "暂时无法加载预览，可点击打开页面";
    }
  }

  const screen = stage.querySelector(".lg-screen-frame");
  function fitPreview() {
    const {width, height} = screen.getBoundingClientRect();
    if (!width) return;
    const viewport = width < 410 ? 680 : 1000;
    const scale = width / viewport;
    carousel.style.setProperty("--screen-scale", scale);
    carousel.style.setProperty("--screen-width", `${viewport}px`);
    carousel.style.setProperty("--screen-height", `${height / scale}px`);
  }
  carousel.classList.add("is-ready");
  fitPreview();
  new ResizeObserver(fitPreview).observe(screen);
  slides.forEach((slide, i) => {
    slide.inert = i !== current;
    preview(slide);
  });
  if (slides.length < 2) return;
  controls.hidden = false;
  pages[0].setAttribute("aria-current", "true");

  function schedule() {
    clearTimeout(timer);
    if (playing && !hovering && !document.hidden) {
      timer = setTimeout(() => show(current + 1), 6000);
    }
  }
  function setPlaying(value) {
    playing = value;
    stage.setAttribute("aria-live", playing ? "off" : "polite");
    schedule();
  }
  function show(index) {
    const next = (index + slides.length) % slides.length;
    if (next === current) return;
    stage.dataset.direction = index < current ? "back" : "forward";
    slides.forEach((slide, i) => {
      slide.classList.toggle("is-leaving", i === current);
      slide.inert = i !== next;
    });
    pages[current].removeAttribute("aria-current");
    pages[next].setAttribute("aria-current", "true");
    current = next;
    schedule();
  }
  function select(index) {
    setPlaying(false);
    show(index);
  }
  pages.forEach((button, i) => button.addEventListener("click", () => select(i)));
  carousel.addEventListener("keydown", event => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    select(current + (event.key === "ArrowRight" ? 1 : -1));
    pages[current].focus({preventScroll: true});
  });
  stage.addEventListener("focusin", () => setPlaying(false));
  stage.addEventListener("mouseenter", () => { hovering = true; schedule(); });
  stage.addEventListener("mouseleave", () => { hovering = false; schedule(); });
  let start;
  let swiped = false;
  stage.addEventListener("pointerdown", event => {
    swiped = false;
    start = event;
    clearTimeout(timer);
  });
  stage.addEventListener("pointercancel", () => { start = null; schedule(); });
  stage.addEventListener("pointerup", event => {
    if (!start || event.pointerId !== start.pointerId) return;
    const dx = event.clientX - start.clientX;
    swiped = Math.abs(dx) > 40 && Math.abs(dx) > Math.abs(event.clientY - start.clientY);
    start = null;
    if (swiped) select(current - Math.sign(dx));
    else schedule();
  });
  stage.addEventListener("click", event => {
    if (swiped && event.detail) event.preventDefault();
  });
  document.addEventListener("visibilitychange", schedule);
  reduced.addEventListener("change", () => setPlaying(!reduced.matches));
  setPlaying(playing);
})();

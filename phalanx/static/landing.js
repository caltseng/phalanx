(() => {
  "use strict";
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");

  // Existing users go straight to their dashboard. Only presence is checked; no credential is read or sent.
  async function dashboardLabel() {
    let signedIn = false;
    try { signedIn = Boolean(localStorage.getItem("phalanx-scribe-owner-token")); } catch { /* Storage may be unavailable. */ }
    if (!signedIn) {
      try {
        const response = await fetch("/operator/auth/session", { credentials: "same-origin", headers: { Accept: "application/json" } });
        if (response.ok) signedIn = Boolean((await response.json()).email);
      } catch { /* Keep the signed-out label. */ }
    }
    if (!signedIn) return;
    for (const link of document.querySelectorAll("[data-dashboard]")) link.textContent = "Open my dashboard";
    for (const hint of document.querySelectorAll("[data-dashboard-hint]")) hint.textContent = "You're signed in on this browser.";
  }

  function flow() {
    const root = document.querySelector("[data-flow]");
    if (!root) return;
    const svg = root.querySelector("svg");
    const steps = [...root.querySelectorAll("[data-step]")];
    const toggle = document.querySelector("[data-flow-toggle]");
    let current = 0;
    let timer = null;
    let paused = reduced.matches;
    let visible = false;
    function show(index) {
      current = (index + steps.length) % steps.length;
      steps.forEach((step, i) => {
        step.classList.toggle("is-active", i === current);
        step.querySelector("button").setAttribute("aria-pressed", String(i === current));
      });
      for (const node of root.querySelectorAll("[data-node]")) {
        node.classList.toggle("is-active", node.dataset.node === steps[current].dataset.step);
      }
    }
    function schedule() {
      clearInterval(timer);
      timer = !paused && visible ? setInterval(() => show(current + 1), 3600) : null;
    }
    function setPaused(value) {
      paused = value;
      root.classList.toggle("is-paused", paused);
      document.body.classList.toggle("motion-paused", paused);
      if (paused) svg.pauseAnimations?.(); else svg.unpauseAnimations?.();
      toggle.textContent = paused ? "Play animations" : "Pause animations";
      toggle.setAttribute("aria-pressed", String(paused));
      schedule();
    }
    steps.forEach((step, i) => step.querySelector("button").addEventListener("click", () => {
      show(i);
      setPaused(true);
    }));
    toggle.addEventListener("click", () => setPaused(!paused));
    reduced.addEventListener?.("change", event => event.matches && setPaused(true));
    new IntersectionObserver(entries => {
      visible = entries.some(entry => entry.isIntersecting);
      schedule();
    }, { threshold: 0.25 }).observe(root);
    show(0);
    setPaused(paused);
  }

  // Videos load nothing until near the viewport, then play muted while visible.
  function videos() {
    const all = [...document.querySelectorAll(".demo video")];
    const observer = new IntersectionObserver(entries => {
      for (const { target, isIntersecting } of entries) {
        if (isIntersecting) {
          if (target.preload === "none") { target.preload = "auto"; target.load(); }
          if (!reduced.matches && !target.dataset.userPaused) target.play().catch(() => { /* Autoplay may be blocked. */ });
        } else if (!target.paused) {
          target.dataset.autoPaused = "1";
          target.pause();
        }
      }
    }, { rootMargin: "200px 0px", threshold: 0.35 });
    for (const video of all) {
      video.addEventListener("pause", () => {
        if (video.dataset.autoPaused) delete video.dataset.autoPaused;
        else if (!video.ended) video.dataset.userPaused = "1";
      });
      video.addEventListener("play", () => delete video.dataset.userPaused);
      observer.observe(video);
    }
  }

  function reveal() {
    if (reduced.matches) return;
    const targets = document.querySelectorAll(".feature, .target, .demo, .proof li");
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (entry.isIntersecting) {
          entry.target.classList.add("is-visible");
          observer.unobserve(entry.target);
        }
      }
    }, { threshold: 0.15 });
    for (const target of targets) {
      target.classList.add("reveal");
      observer.observe(target);
    }
  }

  dashboardLabel();
  flow();
  videos();
  reveal();
})();

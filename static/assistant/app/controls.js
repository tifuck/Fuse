// Touch and pointer controls for the assistant page: swipe a card for its
// tray, hold to confirm, pull down for the brief, haptics, the toast, the
// keyboard-aware viewport and the brief/thread view transition.

export const reducedMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

export function buzz(ms = 10) {
  try {
    navigator.vibrate && navigator.vibrate(ms);
  } catch (_) {}
}

// Swipe left to show the tray behind a card (Open, Later); swipe back or
// tap elsewhere to close it. Vertical drags scroll as usual.
export function swipeable(card, tray = 152) {
  let x0 = 0, y0 = 0, x = 0, base = 0, drag = false, down = false;
  const set = (open) => {
    card.classList.toggle("is-open", open);
    card.style.transform = open ? "translateX(" + -tray + "px)" : "";
    card.closest(".as-row")?.querySelectorAll(".as-tray [data-act]").forEach((b) => (b.tabIndex = open ? 0 : -1));
  };
  card.addEventListener("pointerdown", (e) => {
    if (e.pointerType === "mouse" || e.target.closest("button, a, input")) return;
    down = true;
    drag = false;
    x0 = e.clientX;
    y0 = e.clientY;
    base = card.classList.contains("is-open") ? -tray : 0;
  });
  card.addEventListener("pointermove", (e) => {
    if (!down) return;
    const dx = e.clientX - x0, dy = e.clientY - y0;
    if (!drag && Math.abs(dx) > 8 && Math.abs(dx) > Math.abs(dy) * 1.2) {
      drag = true;
      card.classList.add("is-drag");
      try { card.setPointerCapture(e.pointerId); } catch (_) {}
    }
    if (drag) {
      const raw = base + dx;
      x = raw < -tray ? -tray + (raw + tray) * 0.25 : Math.min(0, raw);
      card.style.transform = "translateX(" + x + "px)";
    }
  });
  const up = () => {
    if (!down) return;
    down = false;
    if (!drag) return;
    card.classList.remove("is-drag");
    const open = x < -tray * 0.4;
    if (open && !card.classList.contains("is-open")) buzz(8);
    set(open);
  };
  card.addEventListener("pointerup", up);
  card.addEventListener("pointercancel", up);
  card.addEventListener("keydown", (e) => {
    if (e.target !== card) return;
    if (e.key === "ArrowLeft") set(true);
    else if (e.key === "ArrowRight" || e.key === "Escape") set(false);
  });
  return { close: () => set(false) };
}

// Hold to confirm: the fill runs for ms while a pointer or Space/Enter is
// held; letting go early cancels. A plain click says to hold.
export function holdable(btn, { ms = 900, onDone, onTap }) {
  let t0 = 0, raf = 0, done = false, active = false;
  const step = () => {
    const p = Math.min(1, (performance.now() - t0) / ms);
    btn.style.setProperty("--p", String(p));
    if (p >= 1) {
      done = true;
      active = false;
      btn.classList.remove("is-holding");
      buzz(18);
      onDone();
      return;
    }
    raf = requestAnimationFrame(step);
  };
  const start = () => {
    if (active || btn.disabled) return;
    active = true;
    done = false;
    t0 = performance.now();
    btn.classList.add("is-holding");
    buzz(6);
    raf = requestAnimationFrame(step);
  };
  const stop = () => {
    if (!active) return;
    active = false;
    cancelAnimationFrame(raf);
    btn.classList.remove("is-holding");
    if (!done) btn.style.setProperty("--p", "0");
  };
  btn.addEventListener("pointerdown", (e) => {
    if (e.button > 0) return;
    e.preventDefault();
    start();
  });
  btn.addEventListener("pointerup", stop);
  btn.addEventListener("pointerleave", stop);
  btn.addEventListener("pointercancel", stop);
  btn.addEventListener("contextmenu", (e) => e.preventDefault());
  btn.addEventListener("keydown", (e) => {
    if ((e.key === " " || e.key === "Enter") && !e.repeat) {
      e.preventDefault();
      start();
    }
  });
  btn.addEventListener("keyup", (e) => {
    if (e.key === " " || e.key === "Enter") stop();
  });
  btn.addEventListener("click", (e) => {
    e.preventDefault();
    if (!done) onTap && onTap();
  });
}

// Pull down at the top of the scroller (touch), or keep scrolling up past
// it (wheel), to call onPull.
export function pullable(scroller, hint, { enabled, onPull }) {
  let y0 = null, dy = 0, wheel = 0, wheelTimer = 0;
  const show = (p) => {
    hint.style.setProperty("--pull", String(Math.min(1, p)));
    hint.classList.toggle("is-on", p > 0.05);
    hint.classList.toggle("is-ready", p >= 1);
  };
  scroller.addEventListener("touchstart", (e) => {
    if (enabled() && scroller.scrollTop <= 0) {
      y0 = e.touches[0].clientY;
      dy = 0;
    }
  }, { passive: true });
  scroller.addEventListener("touchmove", (e) => {
    if (y0 === null) return;
    dy = e.touches[0].clientY - y0;
    if (dy < 0 || scroller.scrollTop > 0) {
      show(0);
      return;
    }
    const was = dy >= 80;
    show(dy / 80);
    if (!was && dy >= 80) buzz(6);
  }, { passive: true });
  scroller.addEventListener("touchend", () => {
    if (y0 !== null && dy >= 80 && scroller.scrollTop <= 0) onPull();
    y0 = null;
    dy = 0;
    show(0);
  });
  scroller.addEventListener("wheel", (e) => {
    if (!enabled() || scroller.scrollTop > 0 || e.deltaY >= 0) return;
    wheel += -e.deltaY;
    show(wheel / 420);
    clearTimeout(wheelTimer);
    wheelTimer = setTimeout(() => {
      if (wheel >= 420) onPull();
      wheel = 0;
      show(0);
    }, 220);
  }, { passive: true });
}

// The toast: one line, an optional action, gone after a moment.
export function createToast(el) {
  let timer = 0;
  return function toast(text, action) {
    clearTimeout(timer);
    el.innerHTML = "";
    const span = document.createElement("span");
    span.textContent = text;
    el.append(span);
    if (action) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = action.label;
      b.addEventListener("click", () => {
        clearTimeout(timer);
        el.classList.remove("is-on");
        action.run();
      });
      el.append(b);
    }
    el.classList.add("is-on");
    timer = setTimeout(() => el.classList.remove("is-on"), action ? 4500 : 2200);
  };
}

// The page fills the visual viewport, so the composer rides above an
// on-screen keyboard (iOS keeps the layout viewport and scrolls it).
export function fitViewport(root) {
  const vv = window.visualViewport;
  if (!vv) return;
  const fit = () => {
    root.style.setProperty("--app-h", Math.round(vv.height) + "px");
    root.style.transform = vv.offsetTop > 0 ? "translateY(" + Math.round(vv.offsetTop) + "px)" : "";
    root.classList.toggle("is-keyboard", window.innerHeight - vv.height > 120);
  };
  vv.addEventListener("resize", fit);
  vv.addEventListener("scroll", fit);
  fit();
}

// The brief/thread morph: elements named before change into those named
// after (apply returns their pairs). A crossfade without the API, nothing
// with reduced motion.
const named = new Set();
function name(pairs) {
  for (const [el, n] of pairs) {
    if (!el) continue;
    el.style.viewTransitionName = n;
    named.add(el);
  }
}
function unname() {
  for (const el of named) el.style.viewTransitionName = "";
  named.clear();
}

export function morph(root, before, apply) {
  if (reducedMotion()) {
    apply();
    return Promise.resolve();
  }
  if (!document.startViewTransition) {
    root.classList.remove("is-fading");
    void root.offsetWidth;
    root.classList.add("is-fading");
    return new Promise((resolve) => setTimeout(() => {
      apply();
      setTimeout(() => root.classList.remove("is-fading"), 260);
      resolve();
    }, 150));
  }
  unname();
  name(before);
  root.classList.add("is-morphing");
  const vt = document.startViewTransition(() => {
    unname();
    name(apply() || []);
  });
  return vt.finished.catch(() => {}).finally(() => {
    unname();
    root.classList.remove("is-morphing");
  });
}

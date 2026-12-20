// Touch and pointer controls for the assistant page: hold to confirm,
// haptics, the toast and the keyboard-aware viewport.

export const reducedMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

// Interaction never changes the assistant's work state or saved appearance.
export function portrait(button) {
  let timer, turn = 0;
  button.addEventListener('pointermove', e => {
    if (e.pointerType === 'touch' || reducedMotion() || !button.querySelector('.st-idle:not(.mo-still)')) return;
    const box = button.getBoundingClientRect();
    button.style.setProperty('--gaze-x', ((e.clientX - box.left) / box.width - .5) * 6 + 'px');
    button.style.setProperty('--gaze-y', ((e.clientY - box.top) / box.height - .5) * 4 + 'px');
  });
  button.addEventListener('pointerleave', () => {
    button.style.removeProperty('--gaze-x');
    button.style.removeProperty('--gaze-y');
  });
  const perform = () => {
    button.removeAttribute('data-pet');
    const svg = button.querySelector('.st-idle');
    const loop = svg?.querySelector('.show')?.getAnimations().find(a => a.animationName === 'av-show');
    if (!loop) return;
    // Cue the prop and its partner tracks, never rewind blinks or ear motion.
    const duration = loop.effect.getTiming().duration;
    for (const animation of svg.getAnimations({ subtree: true })) {
      if (animation.effect.getTiming().duration === duration) animation.currentTime = duration * .36;
    }
  };
  button.addEventListener('click', () => {
    clearTimeout(timer);
    button.removeAttribute('data-pet');
    const moves = !reducedMotion() && button.querySelector('.st-idle:not(.mo-still)');
    if (moves && ++turn % 3 === 0) return perform();
    button.dataset.pet = moves && turn % 3 === 2 ? 'cheer' : 'love';
    timer = setTimeout(() => button.removeAttribute('data-pet'), 1250);
  });
  return perform;
}

export function buzz(ms = 10) {
  try {
    navigator.vibrate && navigator.vibrate(ms);
  } catch (_) {}
}

// Hold to confirm: the fill runs for ms while a pointer or Space/Enter is
// held; letting go early cancels. A plain click says to hold.
export function holdable(btn, { ms = 900, onDone, onTap }) {
  let t0 = 0, raf = 0, done = false, active = false;
  const step = () => {
    if (!btn.isConnected) {
      stop();
      return;
    }
    const p = Math.min(1, (performance.now() - t0) / ms);
    btn.style.setProperty("--p", String(p));
    if (p >= 1) {
      done = true;
      active = false;
      btn.classList.remove("is-holding");
      buzz(18);
      if (btn.isConnected) onDone();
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
  btn.addEventListener("blur", stop);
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

// The page fills the visual viewport (iOS keeps the layout viewport and
// scrolls it under an on-screen keyboard).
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

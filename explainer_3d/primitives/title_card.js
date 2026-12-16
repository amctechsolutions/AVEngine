// Primitive 5: Two-tier editorial title card + optional 2-clock comparison panel
window.ExplainerPrimitives = window.ExplainerPrimitives || {};

window.ExplainerPrimitives.renderTitleCard = function renderTitleCard(hudEl, cfg, t, brand) {
  if (!hudEl) return;
  const primary = (brand && brand.palette && brand.palette.primary) || "#FACC15";
  const accent = (brand && brand.palette && brand.palette.accent) || "#38BDF8";

  const titleEl = hudEl.querySelector("#titleBlock");
  if (titleEl && cfg && cfg.title) {
    const enter = Math.max(0, Math.min(1, (t - 0.15) / 0.45));
    titleEl.style.opacity = enter.toFixed(3);
    titleEl.style.transform = `translateY(${((1 - enter) * 18).toFixed(1)}px)`;
    const pill = titleEl.querySelector(".pill");
    const head = titleEl.querySelector(".headline");
    const sub = titleEl.querySelector(".subhead");
    if (pill) {
      pill.textContent = cfg.title.pill || "";
      pill.style.display = cfg.title.pill ? "inline-block" : "none";
      pill.style.background = primary;
    }
    if (head) {
      head.textContent = cfg.title.headline || "";
      head.style.color = primary;
    }
    if (sub) {
      sub.textContent = cfg.title.subhead || "";
    }
  } else if (titleEl) {
    titleEl.style.opacity = "0";
  }

  const clockBox = hudEl.querySelector("#clockCompare");
  if (clockBox && cfg && cfg.clocks) {
    const c = cfg.clocks;
    const enter = Math.max(0, Math.min(1, (t - 0.08) / 0.25));
    clockBox.style.display = "flex";
    clockBox.style.opacity = enter.toFixed(3);
    // Complete counter by 0.65s so both video and 0.8s contact sheet show exact final NIST values
    const prog = Math.max(0, Math.min(1, (t - 0.10) / 0.55));
    const gravityVal = (c.gravityUs || 45) * prog;
    const speedVal = (c.speedUs || 7) * prog;
    const netVal = (c.netUs || 38) * prog;

    clockBox.querySelector("#clkGravity").textContent = `+${Math.round(gravityVal)} µs/day`;
    clockBox.querySelector("#clkSpeed").textContent = `−${Math.round(speedVal)} µs/day`;
    clockBox.querySelector("#clkNet").textContent = `NET +${Math.round(netVal)} µs/day`;
    clockBox.querySelector("#clkNet").style.color = primary;
    clockBox.querySelector("#clkGravity").style.color = accent;
  } else if (clockBox) {
    clockBox.style.display = "none";
  }
};

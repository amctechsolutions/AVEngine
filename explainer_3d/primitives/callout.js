// Primitive 4: Animated callout pointer + label pill (colours from brand.json)
window.ExplainerPrimitives = window.ExplainerPrimitives || {};

window.ExplainerPrimitives.formatCalloutLabel = function formatCalloutLabel(raw) {
  // Preserve SI micro-prefix 'µs' (toUpperCase() turns 'µ' into Greek 'Μ', reading as 'MS' = 1000x error)
  return String(raw || "").replace(/µs/gi, "__MICRO_S__").toUpperCase().replace(/__MICRO_S__/g, "µs");
};

window.ExplainerPrimitives.renderCallouts = function renderCallouts(svgEl, callouts, t, brand, anchors) {
  if (!svgEl) return;
  while (svgEl.firstChild) svgEl.removeChild(svgEl.firstChild);
  if (!Array.isArray(callouts) || !callouts.length) return;

  const primary = (brand && brand.palette && brand.palette.primary) || "#FACC15";
  const accent = (brand && brand.palette && brand.palette.accent) || "#38BDF8";
  const NS = "http://www.w3.org/2000/svg";

  for (const c of callouts) {
    const enter = Math.max(0, Math.min(1, (t - (c.delay || 0.25)) / 0.35));
    if (enter <= 0) continue;
    const anchor = (c.anchor && anchors && anchors[c.anchor]) ? anchors[c.anchor] : null;
    const x1 = anchor ? anchor.x : (c.targetX || 540);
    const y1 = anchor ? anchor.y : (c.targetY || 960);
    const x2 = c.x || 720, y2 = c.y || 760;
    const fill = c.tone === "accent" ? accent : primary;

    const g = document.createElementNS(NS, "g");
    g.setAttribute("opacity", enter.toFixed(3));

    const line = document.createElementNS(NS, "line");
    line.setAttribute("x1", String(x1));
    line.setAttribute("y1", String(y1));
    line.setAttribute("x2", String(x1 + (x2 - x1) * enter));
    line.setAttribute("y2", String(y1 + (y2 - y1) * enter));
    line.setAttribute("stroke", "#FFFFFF");
    line.setAttribute("stroke-width", "3.5");
    g.appendChild(line);

    const dot = document.createElementNS(NS, "circle");
    dot.setAttribute("cx", String(x1));
    dot.setAttribute("cy", String(y1));
    dot.setAttribute("r", "7");
    dot.setAttribute("fill", fill);
    g.appendChild(dot);

    const label = window.ExplainerPrimitives.formatCalloutLabel(c.label);
    const w = Math.max(180, label.length * 19 + 44);
    const h = 54;
    const rx = Math.max(40, Math.min(1040 - w, x2 - w / 2));
    const ry = y2 - h / 2;

    const rect = document.createElementNS(NS, "rect");
    rect.setAttribute("x", String(rx));
    rect.setAttribute("y", String(ry));
    rect.setAttribute("width", String(w));
    rect.setAttribute("height", String(h));
    rect.setAttribute("rx", "10");
    rect.setAttribute("fill", fill);
    g.appendChild(rect);

    const txt = document.createElementNS(NS, "text");
    txt.setAttribute("x", String(rx + w / 2));
    txt.setAttribute("y", String(ry + 36));
    txt.setAttribute("text-anchor", "middle");
    txt.setAttribute("fill", "#070B16");
    txt.setAttribute("font-size", "26");
    txt.setAttribute("font-weight", "800");
    txt.setAttribute("letter-spacing", "1.5");
    txt.textContent = label;
    g.appendChild(txt);

    svgEl.appendChild(g);
  }
};

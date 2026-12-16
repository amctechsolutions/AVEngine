// Primitive 1: Dark canvas (starfield / subtle nebula glow / blueprint grid)
window.ExplainerPrimitives = window.ExplainerPrimitives || {};

window.ExplainerPrimitives.mulberry32 = function mulberry32(seed) {
  let a = (seed >>> 0) || 42;
  return () => {
    a |= 0; a = (a + 0x6D2B79F5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
};

window.ExplainerPrimitives.createCanvasPrimitive = function createCanvasPrimitive(gl, lineProg, cfg) {
  const style = (cfg && cfg.style) || "starfield";
  const count = Math.max(100, Math.min(3000, (cfg && cfg.starCount) || 1400));
  const rng = window.ExplainerPrimitives.mulberry32((cfg && cfg.seed) || 1337);

  const pos = [], col = [], size = [];
  for (let i = 0; i < count; i++) {
    const x = (rng() - 0.5) * 18;
    const y = (rng() - 0.5) * 28;
    const z = -4.5 - rng() * 14;
    pos.push(x, y, z);
    const b = 0.35 + rng() * 0.65;
    const tint = rng();
    if (tint > 0.85) col.push(b * 0.72, b * 0.88, b);       // cool blue star
    else if (tint < 0.12) col.push(b, b * 0.90, b * 0.68);  // warm gold star
    else col.push(b * 0.92, b * 0.95, b);
    size.push(1.3 + rng() * 3.2);
  }
  const vb = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, vb); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(pos), gl.STATIC_DRAW);
  const cb = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, cb); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(col), gl.STATIC_DRAW);
  const sb = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, sb); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(size), gl.STATIC_DRAW);

  return {
    draw(mvp, t) {
      if (style === "none") return;
      gl.disable(gl.DEPTH_TEST);
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
      gl.useProgram(lineProg);
      gl.uniformMatrix4fv(gl.getUniformLocation(lineProg, "uMVP"), false, mvp);
      gl.uniform1f(gl.getUniformLocation(lineProg, "uAlpha"), 0.88);
      gl.uniform1i(gl.getUniformLocation(lineProg, "uIsPoint"), 1);
      const aP = gl.getAttribLocation(lineProg, "aPos");
      const aC = gl.getAttribLocation(lineProg, "aCol");
      const aS = gl.getAttribLocation(lineProg, "aSize");
      gl.bindBuffer(gl.ARRAY_BUFFER, vb); gl.enableVertexAttribArray(aP); gl.vertexAttribPointer(aP, 3, gl.FLOAT, false, 0, 0);
      gl.bindBuffer(gl.ARRAY_BUFFER, cb); gl.enableVertexAttribArray(aC); gl.vertexAttribPointer(aC, 3, gl.FLOAT, false, 0, 0);
      gl.bindBuffer(gl.ARRAY_BUFFER, sb); gl.enableVertexAttribArray(aS); gl.vertexAttribPointer(aS, 1, gl.FLOAT, false, 0, 0);
      gl.drawArrays(gl.POINTS, 0, count);
    },
  };
};

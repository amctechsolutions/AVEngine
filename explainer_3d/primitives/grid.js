// Primitive 3: 64x64 3D warped spacetime gravity well / stress-concentration mesh
window.ExplainerPrimitives = window.ExplainerPrimitives || {};

window.ExplainerPrimitives.createGridPrimitive = function createGridPrimitive(gl, lineProg, cfg) {
  const n = Math.max(12, Math.min(64, (cfg && cfg.divisions) || 48));
  const baseDepth = (cfg && cfg.depth) || 1.65;
  const vb = gl.createBuffer(), cb = gl.createBuffer();

  return {
    draw(proj, view, mat4Mul, mat4Translate, mat4RotX, mat4RotY, t, yOffset) {
      const depth = baseDepth + 0.25 * Math.sin(t * 1.1);
      const half = 4.2;
      const pos = [], col = [];
      const zOf = (x, y) => -depth / (0.32 + (x * x + y * y) * 0.85);

      for (let i = 0; i <= n; i++) {
        const u = -half + (i / n) * half * 2;
        for (let j = 0; j < n; j++) {
          const v0 = -half + (j / n) * half * 2;
          const v1 = -half + ((j + 1) / n) * half * 2;
          const y0 = zOf(v0, u), y1 = zOf(v1, u);
          pos.push(v0, y0, u, v1, y1, u);
          const g0 = Math.min(1.0, Math.abs(y0) * 0.42);
          col.push(0.15 + g0 * 0.83, 0.55 + g0 * 0.28, 0.82 - g0 * 0.55,
                   0.15 + g0 * 0.83, 0.55 + g0 * 0.28, 0.82 - g0 * 0.55);

          const z0 = zOf(u, v0), z1 = zOf(u, v1);
          pos.push(u, z0, v0, u, z1, v1);
          const g1 = Math.min(1.0, Math.abs(z0) * 0.42);
          col.push(0.15 + g1 * 0.83, 0.55 + g1 * 0.28, 0.82 - g1 * 0.55,
                   0.15 + g1 * 0.83, 0.55 + g1 * 0.28, 0.82 - g1 * 0.55);
        }
      }

      gl.disable(gl.DEPTH_TEST);
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
      gl.useProgram(lineProg);
      const model = mat4Mul(mat4Translate(0, yOffset !== undefined ? yOffset : -1.35, -0.35), mat4Mul(mat4RotX(0.54), mat4RotY(t * 0.14)));
      gl.uniformMatrix4fv(gl.getUniformLocation(lineProg, "uMVP"), false, mat4Mul(proj, mat4Mul(view, model)));
      gl.uniform1f(gl.getUniformLocation(lineProg, "uAlpha"), 0.58);
      gl.uniform1i(gl.getUniformLocation(lineProg, "uIsPoint"), 0);
      const lP = gl.getAttribLocation(lineProg, "aPos");
      const lC = gl.getAttribLocation(lineProg, "aCol");
      const lS = gl.getAttribLocation(lineProg, "aSize");
      gl.disableVertexAttribArray(lS);
      gl.bindBuffer(gl.ARRAY_BUFFER, vb); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(pos), gl.DYNAMIC_DRAW); gl.enableVertexAttribArray(lP); gl.vertexAttribPointer(lP, 3, gl.FLOAT, false, 0, 0);
      gl.bindBuffer(gl.ARRAY_BUFFER, cb); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(col), gl.DYNAMIC_DRAW); gl.enableVertexAttribArray(lC); gl.vertexAttribPointer(lC, 3, gl.FLOAT, false, 0, 0);
      gl.drawArrays(gl.LINES, 0, pos.length / 3);
    },
  };
};

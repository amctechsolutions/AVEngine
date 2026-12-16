// Primitive 2: Lit 3D Earth / Cutaway Sphere with concentric shells, orbit ring, satellite & bold chevrons
window.ExplainerPrimitives = window.ExplainerPrimitives || {};

window.ExplainerPrimitives.createSpherePrimitive = function createSpherePrimitive(gl, sphereProg, lineProg, cfg) {
  const mode = (cfg && cfg.mode) || "earth"; // "earth" | "cutaway"
  const radius = (cfg && cfg.radius) || 1.15;
  const showOrbit = Boolean(cfg && cfg.orbit);
  const showChevrons = Boolean(cfg && cfg.chevrons);

  function buildShell(r, latSteps, lonSteps, cutFrontOctant) {
    const pos = [], norm = [], idx = [];
    for (let i = 0; i <= latSteps; i++) {
      const th = (i / latSteps) * Math.PI;
      const st = Math.sin(th), ct = Math.cos(th);
      for (let j = 0; j <= lonSteps; j++) {
        const ph = (j / lonSteps) * Math.PI * 2;
        const sp = Math.sin(ph), cp = Math.cos(ph);
        const nx = cp * st, ny = ct, nz = sp * st;
        pos.push(nx * r, ny * r, nz * r);
        norm.push(nx, ny, nz);
      }
    }
    const row = lonSteps + 1;
    for (let i = 0; i < latSteps; i++) {
      for (let j = 0; j < lonSteps; j++) {
        const a = i * row + j, b = a + 1, c = a + row, d = c + 1;
        if (cutFrontOctant) {
          const mx = (pos[a * 3] + pos[d * 3]) * 0.5;
          const my = (pos[a * 3 + 1] + pos[d * 3 + 1]) * 0.5;
          const mz = (pos[a * 3 + 2] + pos[d * 3 + 2]) * 0.5;
          // Cut the front-right-top octant facing the camera (+x, +y, +z)
          if (mx > 0.02 && my > 0.02 && mz > 0.02) continue;
        }
        idx.push(a, c, b, b, c, d);
      }
    }
    const vb = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, vb); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(pos), gl.STATIC_DRAW);
    const nb = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, nb); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(norm), gl.STATIC_DRAW);
    const ib = gl.createBuffer(); gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, ib); gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(idx), gl.STATIC_DRAW);
    return { vb, nb, ib, count: idx.length };
  }

  const shells = mode === "cutaway"
    ? [
        { mesh: buildShell(radius, 44, 60, true), color: [0.35, 0.58, 0.96], emissive: 0.12, isEarth: 0 },
        { mesh: buildShell(radius * 0.74, 36, 48, true), color: [0.96, 0.58, 0.18], emissive: 0.28, isEarth: 0 },
        { mesh: buildShell(radius * 0.48, 30, 40, true), color: [1.0, 0.82, 0.25], emissive: 0.48, isEarth: 0 },
        { mesh: buildShell(radius * 0.24, 24, 32, false), color: [1.0, 0.98, 0.90], emissive: 0.85, isEarth: 0 },
      ]
    : [
        { mesh: buildShell(radius, 52, 72, false), color: [0.10, 0.36, 0.74], emissive: 0.08, isEarth: 1 },
      ];

  // Orbit ring ribbon (capped radius + inclined orbit plane keep the satellite inside the 1080x1920 safe box)
  const orbitR = Math.min((cfg && cfg.orbitRadius) || (radius * 1.28), 1.38);
  const ringHalfW = 0.022;
  const ringPos = [], ringCol = [];
  for (let i = 0; i < 128; i++) {
    const a0 = (i / 128) * Math.PI * 2, a1 = ((i + 1) / 128) * Math.PI * 2;
    const c0 = Math.cos(a0), s0 = Math.sin(a0), c1 = Math.cos(a1), s1 = Math.sin(a1);
    const rIn = orbitR - ringHalfW, rOut = orbitR + ringHalfW;
    ringPos.push(
      c0 * rIn, 0, s0 * rIn,   c0 * rOut, 0, s0 * rOut,   c1 * rOut, 0, s1 * rOut,
      c0 * rIn, 0, s0 * rIn,   c1 * rOut, 0, s1 * rOut,   c1 * rIn, 0, s1 * rIn
    );
    for (let k = 0; k < 6; k++) ringCol.push(0.22, 0.78, 0.98);
  }
  const ringVB = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, ringVB); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(ringPos), gl.STATIC_DRAW);
  const ringCB = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, ringCB); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(ringCol), gl.STATIC_DRAW);
  const satVB = gl.createBuffer(), satCB = gl.createBuffer(), satSB = gl.createBuffer();
  const satMeshVB = gl.createBuffer(), satMeshCB = gl.createBuffer();
  const chevVB = gl.createBuffer(), chevCB = gl.createBuffer();

  return {
    draw(proj, view, mat4Mul, mat4Translate, mat4RotX, mat4RotY, t, yOffset) {
      const cy = yOffset || 0.0;
      const rotY = mode === "cutaway" ? (-0.52 + Math.sin(t * 0.45) * 0.22) : (0.4 + t * 0.28);
      const model = mat4Mul(mat4Translate(0, cy, 0), mat4Mul(mat4RotX(0.26), mat4RotY(rotY)));

      gl.enable(gl.DEPTH_TEST);
      gl.disable(gl.BLEND);
      gl.useProgram(sphereProg);
      gl.uniformMatrix4fv(gl.getUniformLocation(sphereProg, "uMVP"), false, mat4Mul(proj, mat4Mul(view, model)));
      gl.uniformMatrix4fv(gl.getUniformLocation(sphereProg, "uModel"), false, model);
      const aP = gl.getAttribLocation(sphereProg, "aPos");
      const aN = gl.getAttribLocation(sphereProg, "aNorm");

      for (const sh of shells) {
        gl.uniform3fv(gl.getUniformLocation(sphereProg, "uColor"), sh.color);
        gl.uniform1f(gl.getUniformLocation(sphereProg, "uEmissive"), sh.emissive);
        gl.uniform1i(gl.getUniformLocation(sphereProg, "uIsEarth"), sh.isEarth);
        gl.bindBuffer(gl.ARRAY_BUFFER, sh.mesh.vb); gl.enableVertexAttribArray(aP); gl.vertexAttribPointer(aP, 3, gl.FLOAT, false, 0, 0);
        gl.bindBuffer(gl.ARRAY_BUFFER, sh.mesh.nb); gl.enableVertexAttribArray(aN); gl.vertexAttribPointer(aN, 3, gl.FLOAT, false, 0, 0);
        gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, sh.mesh.ib);
        gl.drawElements(gl.TRIANGLES, sh.mesh.count, gl.UNSIGNED_SHORT, 0);
      }

      let satAnchor = null;
      if (showOrbit) {
        gl.enable(gl.BLEND);
        gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
        gl.useProgram(lineProg);
        const tiltZ = (cfg && cfg.orbitTiltZ !== undefined) ? cfg.orbitTiltZ : 1.1;  // steep tilt + phase keep the satellite in front of Earth
        const cz = Math.cos(tiltZ), szT = Math.sin(tiltZ);
        const rotZ = new Float32Array([cz, szT, 0, 0, -szT, cz, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]);
        const orbitModel = mat4Mul(mat4Translate(0, cy, 0), mat4Mul(rotZ, mat4Mul(mat4RotX(0.46), mat4RotY(0.22))));
        const orbitMVP = mat4Mul(proj, mat4Mul(view, orbitModel));
        gl.uniformMatrix4fv(gl.getUniformLocation(lineProg, "uMVP"), false, orbitMVP);
        gl.uniform1f(gl.getUniformLocation(lineProg, "uAlpha"), 0.55);
        gl.uniform1i(gl.getUniformLocation(lineProg, "uIsPoint"), 0);
        const lP = gl.getAttribLocation(lineProg, "aPos");
        const lC = gl.getAttribLocation(lineProg, "aCol");
        const lS = gl.getAttribLocation(lineProg, "aSize");
        gl.disableVertexAttribArray(lS);
        gl.bindBuffer(gl.ARRAY_BUFFER, ringVB); gl.enableVertexAttribArray(lP); gl.vertexAttribPointer(lP, 3, gl.FLOAT, false, 0, 0);
        gl.bindBuffer(gl.ARRAY_BUFFER, ringCB); gl.enableVertexAttribArray(lC); gl.vertexAttribPointer(lC, 3, gl.FLOAT, false, 0, 0);
        gl.drawArrays(gl.TRIANGLES, 0, 128 * 6);

        // Clearly visible 3D GPS satellite (gold bus + twin cyan-blue solar-panel wings + beacon)
        const ang = (cfg && cfg.orbitPhase !== undefined ? cfg.orbitPhase : -0.2) + t * 0.25;
        const sx = Math.cos(ang) * orbitR, sz = Math.sin(ang) * orbitR;
        // Project satellite world point through orbitMVP into 1080x1920 SVG coordinates for callout anchoring
        const cxp = orbitMVP[0] * sx + orbitMVP[8] * sz + orbitMVP[12];
        const cyp = orbitMVP[1] * sx + orbitMVP[9] * sz + orbitMVP[13];
        const cwp = orbitMVP[3] * sx + orbitMVP[11] * sz + orbitMVP[15];
        if (Math.abs(cwp) > 1e-5) {
          satAnchor = {
            x: Math.round(((cxp / cwp) * 0.5 + 0.5) * 1080),
            y: Math.round((0.5 - (cyp / cwp) * 0.5) * 1920),
          };
        }
        const sPos = [], sCol = [];
        const addQuad = (cx, cy0, cz, hw, hh, r, g, b) => {
          sPos.push(
            cx - hw, cy0 - hh, cz,  cx + hw, cy0 - hh, cz,  cx + hw, cy0 + hh, cz,
            cx - hw, cy0 - hh, cz,  cx + hw, cy0 + hh, cz,  cx - hw, cy0 + hh, cz
          );
          for (let k = 0; k < 6; k++) sCol.push(r, g, b);
        };
        // Center gold satellite body
        addQuad(sx, 0, sz, 0.09, 0.09, 0.98, 0.80, 0.12);
        // Left & right solar panel wings
        addQuad(sx - 0.28, 0, sz, 0.16, 0.065, 0.22, 0.78, 0.98);
        addQuad(sx + 0.28, 0, sz, 0.16, 0.065, 0.22, 0.78, 0.98);
        gl.disable(gl.BLEND);
        gl.uniform1f(gl.getUniformLocation(lineProg, "uAlpha"), 1.0);
        gl.uniform1i(gl.getUniformLocation(lineProg, "uIsPoint"), 0);
        gl.bindBuffer(gl.ARRAY_BUFFER, satMeshVB); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(sPos), gl.DYNAMIC_DRAW); gl.vertexAttribPointer(lP, 3, gl.FLOAT, false, 0, 0);
        gl.bindBuffer(gl.ARRAY_BUFFER, satMeshCB); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(sCol), gl.DYNAMIC_DRAW); gl.vertexAttribPointer(lC, 3, gl.FLOAT, false, 0, 0);
        gl.drawArrays(gl.TRIANGLES, 0, sPos.length / 3);

        // Glowing beacon halo around the satellite
        gl.enable(gl.BLEND);
        gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
        gl.uniform1f(gl.getUniformLocation(lineProg, "uAlpha"), 0.75);
        gl.uniform1i(gl.getUniformLocation(lineProg, "uIsPoint"), 1);
        gl.bindBuffer(gl.ARRAY_BUFFER, satVB); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([sx, 0, sz, sx, 0, sz]), gl.DYNAMIC_DRAW); gl.vertexAttribPointer(lP, 3, gl.FLOAT, false, 0, 0);
        gl.bindBuffer(gl.ARRAY_BUFFER, satCB); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([0.98, 0.80, 0.08, 1.0, 1.0, 1.0]), gl.DYNAMIC_DRAW); gl.vertexAttribPointer(lC, 3, gl.FLOAT, false, 0, 0);
        gl.bindBuffer(gl.ARRAY_BUFFER, satSB); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([68.0, 18.0]), gl.DYNAMIC_DRAW); gl.enableVertexAttribArray(lS); gl.vertexAttribPointer(lS, 1, gl.FLOAT, false, 0, 0);
        gl.drawArrays(gl.POINTS, 0, 2);
      }

      if (showChevrons) {
        // 6 bold radial streams of 3 inward-pointing chevrons around the sphere (like gravity vectors)
        gl.enable(gl.BLEND);
        gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
        gl.useProgram(lineProg);
        const dirs = [
          [0, 1], [0, -1], [0.86, 0.5], [-0.86, 0.5], [0.86, -0.5], [-0.86, -0.5],
        ];
        const cp = [], cc = [];
        for (const [dx, dy] of dirs) {
          const px = -dy, py = dx; // perpendicular
          for (let k = 0; k < 3; k++) {
            const prog = ((t * 0.65 + k / 3.0) % 1.0);
            const r = radius + 0.92 - prog * 0.65;
            const tipX = dx * r, tipY = cy + dy * r;
            const arm = 0.14, back = 0.14;
            const bx = tipX + dx * back, by = tipY + dy * back;
            cp.push(tipX, tipY, 0.15, bx + px * arm, by + py * arm, 0.15);
            cp.push(tipX, tipY, 0.15, bx - px * arm, by - py * arm, 0.15);
            const fade = Math.sin(prog * Math.PI);
            for (let m = 0; m < 4; m++) cc.push(0.98 * fade, 0.80 * fade, 0.08 * fade);
          }
        }
        gl.uniformMatrix4fv(gl.getUniformLocation(lineProg, "uMVP"), false, mat4Mul(proj, view));
        gl.uniform1f(gl.getUniformLocation(lineProg, "uAlpha"), 0.95);
        gl.uniform1i(gl.getUniformLocation(lineProg, "uIsPoint"), 0);
        const lP = gl.getAttribLocation(lineProg, "aPos");
        const lC = gl.getAttribLocation(lineProg, "aCol");
        const lS = gl.getAttribLocation(lineProg, "aSize");
        gl.disableVertexAttribArray(lS);
        gl.bindBuffer(gl.ARRAY_BUFFER, chevVB); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(cp), gl.DYNAMIC_DRAW); gl.enableVertexAttribArray(lP); gl.vertexAttribPointer(lP, 3, gl.FLOAT, false, 0, 0);
        gl.bindBuffer(gl.ARRAY_BUFFER, chevCB); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(cc), gl.DYNAMIC_DRAW); gl.enableVertexAttribArray(lC); gl.vertexAttribPointer(lC, 3, gl.FLOAT, false, 0, 0);
        gl.drawArrays(gl.LINES, 0, cp.length / 3);
      }
      return satAnchor ? { satellite: satAnchor } : {};
    },
  };
};

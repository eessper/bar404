/* Spec-compliant Byte-mode QR Code SVG encoder (Versions 1-6, ECC Level L) — zero external deps */
(function (global) {
  "use strict";

  // GF(256) log/exp tables with primitive polynomial 0x11D
  const EXP = new Uint8Array(512);
  const LOG = new Uint8Array(256);
  let x = 1;
  for (let i = 0; i < 255; i++) {
    EXP[i] = x;
    LOG[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  for (let i = 255; i < 512; i++) EXP[i] = EXP[i - 255];

  function gfMul(a, b) {
    if (a === 0 || b === 0) return 0;
    return EXP[LOG[a] + LOG[b]];
  }

  function rsGenerator(degree) {
    let poly = [1];
    for (let i = 0; i < degree; i++) {
      const next = new Array(poly.length + 1).fill(0);
      for (let j = 0; j < poly.length; j++) {
        next[j] ^= poly[j];
        next[j + 1] ^= gfMul(poly[j], EXP[i]);
      }
      poly = next;
    }
    return poly;
  }

  function rsRemainder(data, ecCount) {
    const gen = rsGenerator(ecCount);
    const rem = new Array(ecCount).fill(0);
    for (let i = 0; i < data.length; i++) {
      const factor = data[i] ^ rem.shift();
      rem.push(0);
      if (factor !== 0) {
        for (let j = 0; j < ecCount; j++) {
          rem[j] ^= gfMul(gen[j + 1], factor);
        }
      }
    }
    return rem;
  }

  // Version specs for ECC-L (1 block for v1-v5, 2 blocks for v6)
  // [version, size, totalDataCW, ecPerBlock, blocks, alignPositions]
  const VERSIONS = [
    [1, 21, 19, 7, 1, []],
    [2, 25, 34, 10, 1, [6, 18]],
    [3, 29, 55, 15, 1, [6, 22]],
    [4, 33, 80, 20, 1, [6, 26]],
    [5, 37, 108, 26, 1, [6, 30]],
    [6, 41, 136, 18, 2, [6, 34]],
  ];

  function encodeQrMatrix(text) {
    const bytes = new TextEncoder().encode(text);
    let spec = null;
    for (const v of VERSIONS) {
      // Byte mode header: 4 bits mode + 8 bits count = 12 bits -> max bytes = totalDataCW - 2
      if (bytes.length <= v[2] - 2) {
        spec = v;
        break;
      }
    }
    if (!spec) spec = VERSIONS[VERSIONS.length - 1];
    const [ver, size, dataCW, ecPerBlock, blocks, alignPos] = spec;

    // Bit buffer
    const bits = [];
    const pushBits = (val, len) => {
      for (let i = len - 1; i >= 0; i--) bits.push((val >>> i) & 1);
    };
    const maxBytes = dataCW - 2;
    const payload = bytes.slice(0, maxBytes);
    pushBits(0b0100, 4); // Byte mode
    pushBits(payload.length, 8);
    for (const b of payload) pushBits(b, 8);
    const totalDataBits = dataCW * 8;
    const termLen = Math.min(4, totalDataBits - bits.length);
    pushBits(0, termLen);
    while (bits.length % 8 !== 0) bits.push(0);

    const codewords = [];
    for (let i = 0; i < bits.length; i += 8) {
      let val = 0;
      for (let b = 0; b < 8; b++) val = (val << 1) | bits[i + b];
      codewords.push(val);
    }
    const pads = [0xec, 0x11];
    let pIdx = 0;
    while (codewords.length < dataCW) {
      codewords.push(pads[pIdx++ & 1]);
    }

    // Split into blocks & interleave
    const perBlock = dataCW / blocks;
    const dataBlocks = [];
    const ecBlocks = [];
    for (let b = 0; b < blocks; b++) {
      const slice = codewords.slice(b * perBlock, (b + 1) * perBlock);
      dataBlocks.push(slice);
      ecBlocks.push(rsRemainder(slice, ecPerBlock));
    }
    const finalBytes = [];
    for (let i = 0; i < perBlock; i++) {
      for (let b = 0; b < blocks; b++) finalBytes.push(dataBlocks[b][i]);
    }
    for (let i = 0; i < ecPerBlock; i++) {
      for (let b = 0; b < blocks; b++) finalBytes.push(ecBlocks[b][i]);
    }

    // Build matrix (-1 = empty, 0 = white, 1 = black)
    const mat = Array.from({ length: size }, () => new Int8Array(size).fill(-1));
    const isFn = Array.from({ length: size }, () => new Uint8Array(size));

    function setFn(r, c, dark) {
      if (r < 0 || r >= size || c < 0 || c >= size) return;
      mat[r][c] = dark ? 1 : 0;
      isFn[r][c] = 1;
    }

    function drawFinder(r0, c0) {
      for (let dr = -1; dr <= 7; dr++) {
        for (let dc = -1; dc <= 7; dc++) {
          const r = r0 + dr;
          const c = c0 + dc;
          if (r < 0 || r >= size || c < 0 || c >= size) continue;
          const dark =
            dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6 &&
            (dr === 0 || dr === 6 || dc === 0 || dc === 6 || (dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4));
          setFn(r, c, dark);
        }
      }
    }

    drawFinder(0, 0);
    drawFinder(0, size - 7);
    drawFinder(size - 7, 0);

    // Timing patterns
    for (let i = 8; i < size - 8; i++) {
      setFn(6, i, i % 2 === 0);
      setFn(i, 6, i % 2 === 0);
    }

    // Alignment patterns
    for (const r of alignPos) {
      for (const c of alignPos) {
        if ((r === 6 && c === 6) || (r === 6 && c === size - 7) || (r === size - 7 && c === 6)) continue;
        for (let dr = -2; dr <= 2; dr++) {
          for (let dc = -2; dc <= 2; dc++) {
            const dark = Math.max(Math.abs(dr), Math.abs(dc)) !== 1;
            setFn(r + dr, c + dc, dark);
          }
        }
      }
    }

    // Dark module + reserve format info
    setFn(4 * ver + 9, 8, true);
    for (let i = 0; i < 9; i++) {
      if (!isFn[8][i]) setFn(8, i, false);
      if (!isFn[i][8]) setFn(i, 8, false);
    }
    for (let i = 0; i < 8; i++) {
      if (!isFn[8][size - 1 - i]) setFn(8, size - 1 - i, false);
      if (!isFn[size - 1 - i][8]) setFn(size - 1 - i, 8, false);
    }

    // Place data bits in zigzag
    const dataBits = [];
    for (const b of finalBytes) {
      for (let i = 7; i >= 0; i--) dataBits.push((b >>> i) & 1);
    }
    let bitIdx = 0;
    let upward = true;
    for (let col = size - 1; col >= 1; col -= 2) {
      if (col === 6) col--;
      for (let step = 0; step < size; step++) {
        const row = upward ? size - 1 - step : step;
        for (let dx = 0; dx < 2; dx++) {
          const c = col - dx;
          if (!isFn[row][c]) {
            const bit = bitIdx < dataBits.length ? dataBits[bitIdx++] : 0;
            // Use Mask 0: (row + col) % 2 === 0
            mat[row][c] = ((row + c) % 2 === 0) ? (bit ^ 1) : bit;
          }
        }
      }
      upward = !upward;
    }

    // Format string for ECC-L (01) + Mask 0 (000) -> 0b01000 -> BCH+XOR = 0x77C4 (111011111000100)
    const fmt = 0x77c4;
    const fmtBits = [];
    for (let i = 14; i >= 0; i--) fmtBits.push((fmt >>> i) & 1);

    // Top-left format strip
    const coords1 = [
      [8, 0], [8, 1], [8, 2], [8, 3], [8, 4], [8, 5], [8, 7], [8, 8],
      [7, 8], [5, 8], [4, 8], [3, 8], [2, 8], [1, 8], [0, 8],
    ];
    for (let i = 0; i < 15; i++) {
      mat[coords1[i][0]][coords1[i][1]] = fmtBits[i];
    }
    // Split bottom-left & top-right format strip
    for (let i = 0; i < 7; i++) mat[size - 1 - i][8] = fmtBits[i];
    for (let i = 7; i < 15; i++) mat[8][size - 15 + i] = fmtBits[i];

    return mat;
  }

  function renderQrSvg(text, pxSize) {
    const mat = encodeQrMatrix(text);
    const n = mat.length;
    const quiet = 3;
    const dim = n + quiet * 2;
    let rects = "";
    for (let r = 0; r < n; r++) {
      for (let c = 0; c < n; c++) {
        if (mat[r][c] === 1) {
          rects += `<rect x="${c + quiet}" y="${r + quiet}" width="1" height="1"/>`;
        }
      }
    }
    return (
      `<svg xmlns="http://www.w3.org/2000/svg" width="${pxSize}" height="${pxSize}" viewBox="0 0 ${dim} ${dim}" shape-rendering="crispEdges">` +
      `<rect width="${dim}" height="${dim}" fill="#ffffff"/>` +
      `<g fill="#120d0a">${rects}</g>` +
      `</svg>`
    );
  }

  global.LastTokenQR = { renderQrSvg };
})(window);

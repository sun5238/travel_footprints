"use strict";
// 从系统 CJK 字体离屏栅格化，产出 MapLibre glyphs PBF（本地离线中文字形）。
// 用法: cd frontend && node build-glyphs.js
const { createCanvas } = require("@napi-rs/canvas");
const fs = require("fs");
const path = require("path");

const STACK = "Hiragino Sans GB W3";
const FONT = "Hiragino Sans GB W3";
const SIZE = 24;
const OUT = path.join(__dirname, "vendor", "glyphs");

function uvar(out, n) {
  let x = n >>> 0;
  while (x >= 0x80) {
    out.push((x & 0x7f) | 0x80);
    x = Math.floor(x / 128);
  }
  out.push(x & 0xff);
}
function fldVarint(out, f, n) {
  uvar(out, (f << 3));
  uvar(out, n >>> 0);
}
function fldZig(out, f, n) {
  uvar(out, (f << 3));
  uvar(out, ((n << 1) ^ (n >> 31)) >>> 0);
}
function fldBytes(out, f, bytes) {
  uvar(out, (f << 3) | 2);
  uvar(out, bytes.length);
  for (const b of bytes) out.push(b & 0xff);
}
function fldStr(out, f, s) {
  fldBytes(out, f, Buffer.from(s, "utf8"));
}

function renderGlyph(cp) {
  if (cp < 32 || cp === 127) return null; // 控制码点无字形
  if (cp >= 0xd800 && cp <= 0xdfff) return null; // 代理区
  const ch = String.fromCodePoint(cp);
  const cv = createCanvas(96, 96);
  const g = cv.getContext("2d");
  g.font = SIZE + 'px "' + FONT + '"';
  let m;
  try {
    m = g.measureText(ch);
  } catch (_e) {
    return null;
  }
  const adv = m.width;
  if (!adv || !isFinite(adv)) return null; // 字形缺失/空白码点
  let left = Math.floor(m.actualBoundingBoxLeft || 0);
  const right = Math.ceil(m.actualBoundingBoxRight !== undefined ? m.actualBoundingBoxRight : adv);
  const asc = Math.ceil(m.actualBoundingBoxAscent || 0);
  const desc = Math.ceil(m.actualBoundingBoxDescent || 0);
  const width = Math.max(right - left, 1);
  const height = Math.max(asc + desc, 1);
  const base = 48;
  g.fillStyle = "#000";
  g.textBaseline = "alphabetic";
  g.textAlign = "left";
  g.fillText(ch, 0, base);
  const img = g.getImageData(left, base - asc, width, height);
  const bitmap = Buffer.alloc(width * height);
  for (let i = 0; i < width * height; i++) bitmap[i] = img.data[i * 4 + 3];
  const gm = [];
  fldVarint(gm, 1, cp);
  fldBytes(gm, 2, bitmap);
  fldVarint(gm, 3, width);
  fldVarint(gm, 4, height);
  fldZig(gm, 5, left);
  fldZig(gm, 6, asc);
  fldVarint(gm, 7, Math.round(adv));
  return {
    id: cp,
    width,
    height,
    left,
    top: asc,
    advance: Math.round(adv),
    bytes: Buffer.from(gm),
  };
}

function genRange(start, end) {
  const glyphBufs = [];
  for (let cp = start; cp <= end; cp++) {
    const gl = renderGlyph(cp);
    if (gl) glyphBufs.push(gl.bytes);  }
  if (!glyphBufs.length) return null; // 整段无字形 → 不写文件
  const fm = [];
  fldStr(fm, 1, STACK);
  for (const gb of glyphBufs) fldBytes(fm, 2, gb);
  const outer = [];
  fldBytes(outer, 3, Buffer.from(fm));
  return Buffer.from(outer);
}

function main() {
  const dir = path.join(OUT, STACK);
  fs.mkdirSync(dir, { recursive: true });
  let files = 0;
  const t0 = Date.now();
  for (let start = 0; start <= 0xf000; start += 256) {
    const end = Math.min(start + 255, 0xffff);
    const pbf = genRange(start, end);
    if (pbf) {
      fs.writeFileSync(path.join(dir, start + "-" + end + ".pbf"), pbf);
      files++;
    }
  }
  const used = [0, 12288, 12800, 65024, 65100, 65300]; // 基础补充：U+3000 区/全角
  for (const u of used) {
    const pbf = genRange(u, u + 255);
    if (pbf) {
      fs.writeFileSync(path.join(dir, u + "-" + (u + 255) + ".pbf"), pbf);
      files++;
    }
  }
  console.log("生成范围文件数:", files, "耗时(ms):", Date.now() - t0, "目录:", dir);
}

main();

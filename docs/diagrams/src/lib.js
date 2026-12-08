// Hand-drawn diagram helpers: rough.js shapes, opentype.js text as paths, resvg PNG.
// Everything ends up as SVG <path> elements, so the SVG needs no fonts to render.
const fs = require('fs');
const path = require('path');
const rough = require('roughjs');
const opentype = require('opentype.js');
const { Resvg } = require('@resvg/resvg-js');

const FONT_DIR = process.env.FONT_DIR || path.join(__dirname, 'fonts');
const REG = opentype.loadSync(path.join(FONT_DIR, 'Kalam-Regular.ttf'));
const BOLD = opentype.loadSync(path.join(FONT_DIR, 'Kalam-Bold.ttf'));

const INK = '#1f2328';
const PALETTE = {
  ask: { fill: '#e3edff', stroke: '#2f5fd0' },
  conduct: { fill: '#efe6ff', stroke: '#7446d1' },
  build: { fill: '#e1f5e4', stroke: '#2b8a3e' },
  check: { fill: '#fff4cc', stroke: '#b7860b' },
  ship: { fill: '#dcf5f1', stroke: '#0f8a7e' },
  escalate: { fill: '#ffe6cf', stroke: '#e8590c' },
  gate: { fill: '#ffe0e0', stroke: '#c92a2a' },
  plain: { fill: '#ffffff', stroke: '#495057' },
  planned: { fill: '#f1f3f5', stroke: '#868e96' },
  current: { fill: '#d3f9d8', stroke: '#2b8a3e' },
};

// Kalam lacks arrows and check marks; these tokens are drawn as strokes instead.
const SPECIAL = { '→': 0.95, '✓': 0.7, '↩': 0.95 };

function measure(str, size, bold) {
  const f = bold ? BOLD : REG;
  let w = 0;
  let buf = '';
  for (const ch of str) {
    if (SPECIAL[ch]) {
      if (buf) w += f.getAdvanceWidth(buf, size);
      buf = '';
      w += SPECIAL[ch] * size;
    } else buf += ch;
  }
  if (buf) w += f.getAdvanceWidth(buf, size);
  return w;
}

function wrap(str, maxW, size, bold) {
  const out = [];
  for (const para of String(str).split('\n')) {
    const words = para.split(' ');
    let line = '';
    for (const w of words) {
      const t = line ? line + ' ' + w : w;
      if (measure(t, size, bold) <= maxW || !line) line = t;
      else {
        out.push(line);
        line = w;
      }
    }
    out.push(line);
  }
  return out;
}

class Canvas {
  constructor(w, h, seed = 7) {
    this.w = w;
    this.h = h;
    this.gen = rough.generator();
    this.seed = seed;
    this.parts = [];
    this.n = 0;
  }
  opts(o) {
    this.n += 1;
    return { seed: this.seed + this.n, roughness: 1.1, bowing: 0.8, strokeWidth: 2.2, ...o };
  }
  draw(drawable) {
    for (const p of this.gen.toPaths(drawable)) {
      const fill = p.fill && p.fill !== 'none' ? p.fill : 'none';
      const dash = drawable.options.strokeLineDash
        ? ` stroke-dasharray="${drawable.options.strokeLineDash.join(' ')}"`
        : '';
      this.parts.push(
        `<path d="${p.d}" fill="${fill}" stroke="${p.stroke}" stroke-width="${p.strokeWidth}"${dash} stroke-linecap="round" stroke-linejoin="round"/>`
      );
    }
  }
  rect(x, y, w, h, o = {}) {
    const r = o.radius ?? 18;
    const d = roundedPath(x, y, w, h, r);
    this.draw(
      this.gen.path(
        d,
        this.opts({ fill: o.fill, fillStyle: 'solid', stroke: o.stroke || INK, strokeWidth: o.sw || 2.2, strokeLineDash: o.dash, roughness: o.roughness ?? 1.0 })
      )
    );
  }
  circle(cx, cy, d, o = {}) {
    this.draw(this.gen.circle(cx, cy, d, this.opts({ fill: o.fill, fillStyle: 'solid', stroke: o.stroke || INK, strokeWidth: o.sw || 2.2 })));
  }
  line(x1, y1, x2, y2, o = {}) {
    this.draw(this.gen.line(x1, y1, x2, y2, this.opts({ stroke: o.stroke || INK, strokeWidth: o.sw || 2.4, strokeLineDash: o.dash, roughness: o.roughness ?? 0.9 })));
  }
  // Polyline arrow with a head at the last point.
  arrow(pts, o = {}) {
    const color = o.stroke || INK;
    if (o.curve && pts.length >= 3) {
      this.draw(this.gen.curve(pts, this.opts({ stroke: color, strokeWidth: o.sw || 2.6, strokeLineDash: o.dash, roughness: 0.8 })));
    } else {
      this.draw(this.gen.linearPath(pts, this.opts({ stroke: color, strokeWidth: o.sw || 2.6, strokeLineDash: o.dash, roughness: 0.8 })));
    }
    const [ax, ay] = pts[pts.length - 2];
    const [bx, by] = pts[pts.length - 1];
    this.head(ax, ay, bx, by, color, o.headSize || 16, o.sw || 2.6);
  }
  head(ax, ay, bx, by, color, s, sw) {
    const ang = Math.atan2(by - ay, bx - ax);
    for (const da of [Math.PI * 0.82, -Math.PI * 0.82]) {
      this.line(bx, by, bx + s * Math.cos(ang + da), by + s * Math.sin(ang + da), { stroke: color, sw, roughness: 0.4 });
    }
  }
  // Text as filled paths. anchor: start | middle | end. y is the baseline.
  text(str, x, y, size, o = {}) {
    const bold = !!o.bold;
    const f = bold ? BOLD : REG;
    const color = o.color || INK;
    const w = measure(str, size, bold);
    let cx = o.anchor === 'middle' ? x - w / 2 : o.anchor === 'end' ? x - w : x;
    let buf = '';
    const flush = () => {
      if (!buf) return;
      const d = f.getPath(buf, cx, y, size).toPathData(2);
      if (d) this.parts.push(`<path d="${d}" fill="${color}"/>`);
      cx += f.getAdvanceWidth(buf, size);
      buf = '';
    };
    for (const ch of str) {
      if (!SPECIAL[ch]) {
        buf += ch;
        continue;
      }
      flush();
      const sw = Math.max(1.8, size / 13);
      const mid = y - size * 0.3;
      if (ch === '→') {
        const x1 = cx + size * 0.12;
        const x2 = cx + size * 0.82;
        this.line(x1, mid, x2, mid, { stroke: color, sw, roughness: 0.3 });
        this.head(x1, mid, x2, mid, color, size * 0.28, sw);
      } else if (ch === '✓') {
        this.line(cx + size * 0.08, mid, cx + size * 0.26, y - size * 0.05, { stroke: color, sw: sw * 1.2, roughness: 0.3 });
        this.line(cx + size * 0.26, y - size * 0.05, cx + size * 0.62, y - size * 0.62, { stroke: color, sw: sw * 1.2, roughness: 0.3 });
      } else if (ch === '↩') {
        const x1 = cx + size * 0.82;
        const x2 = cx + size * 0.12;
        this.line(x1, mid, x2, mid, { stroke: color, sw, roughness: 0.3 });
        this.head(x1, mid, x2, mid, color, size * 0.28, sw);
      }
      cx += SPECIAL[ch] * size;
    }
    flush();
    return w;
  }
  // Wrapped paragraph; returns height used.
  para(str, x, y, maxW, size, o = {}) {
    const lh = size * (o.lh || 1.28);
    const lines = wrap(str, maxW, size, o.bold);
    lines.forEach((l, i) => this.text(l, x, y + size + i * lh, size, o));
    return lines.length * lh;
  }
  // Small pill label; returns width.
  chip(x, y, label, kind = 'plain', size = 22, o = {}) {
    const c = PALETTE[kind] || kind;
    const w = measure(label, size, true) + size * 1.1;
    const h = size * 1.55;
    const left = o.anchor === 'end' ? x - w : x;
    this.rect(left, y, w, h, { fill: c.fill, stroke: c.stroke, radius: h / 2, sw: 2, dash: kind === 'planned' ? [8, 6] : undefined, roughness: 0.7 });
    this.text(label, left + w / 2, y + h * 0.7, size, { anchor: 'middle', bold: true, color: c.stroke === '#868e96' ? '#495057' : c.stroke });
    return w;
  }
  svg(bg = '#fbf8f1') {
    return `<svg xmlns="http://www.w3.org/2000/svg" width="${this.w}" height="${this.h}" viewBox="0 0 ${this.w} ${this.h}">\n<rect width="100%" height="100%" fill="${bg}"/>\n${this.parts.join('\n')}\n</svg>\n`;
  }
  save(base) {
    const svg = this.svg();
    fs.mkdirSync(path.dirname(base), { recursive: true });
    fs.writeFileSync(base + '.svg', svg);
    const png = new Resvg(svg, { fitTo: { mode: 'width', value: this.w }, background: '#fbf8f1' }).render().asPng();
    fs.writeFileSync(base + '.png', png);
    return { svg: base + '.svg', png: base + '.png' };
  }
}

function roundedPath(x, y, w, h, r) {
  r = Math.min(r, w / 2, h / 2);
  return `M${x + r},${y} L${x + w - r},${y} Q${x + w},${y} ${x + w},${y + r} L${x + w},${y + h - r} Q${x + w},${y + h} ${x + w - r},${y + h} L${x + r},${y + h} Q${x},${y + h} ${x},${y + h - r} L${x},${y + r} Q${x},${y} ${x + r},${y} Z`;
}

// A card: title, optional subtitle, body items (strings; "• " prefix gets a hanging indent),
// optional chips row. Measures itself first so callers can stack cards.
function cardHeight(card, w, s) {
  const pad = s.pad;
  const inner = w - pad * 2;
  let h = pad * 0.8;
  if (card.title) h += wrap(card.title, inner - (card.badgeW || 0), s.title, true).length * s.title * 1.18 + 4;
  if (card.sub) h += wrap(card.sub, inner, s.sub).length * s.sub * 1.25 + 2;
  for (const item of card.body || []) h += itemHeight(item, inner, s) + s.gap;
  if (card.chips && card.chips.length) h += chipRowsHeight(card.chips, inner, s);
  return h + pad * 0.7;
}
function itemHeight(item, inner, s) {
  const bullet = item.startsWith('• ');
  const txt = bullet ? item.slice(2) : item;
  const ind = bullet ? s.body * 0.9 : 0;
  return wrap(txt, inner - ind, s.body).length * s.body * 1.25;
}
function chipRows(chips, inner, s) {
  const rows = [[]];
  let used = 0;
  for (const c of chips) {
    const w = measure(c.text, s.chip, true) + s.chip * 1.1;
    if (used + w > inner && rows[rows.length - 1].length) {
      rows.push([]);
      used = 0;
    }
    rows[rows.length - 1].push({ ...c, w });
    used += w + 10;
  }
  return rows;
}
function chipRowsHeight(chips, inner, s) {
  return chipRows(chips, inner, s).length * (s.chip * 1.55 + 10) + 6;
}

function card(cv, x, y, w, card, s) {
  const c = PALETTE[card.kind || 'plain'];
  const h = card.h || cardHeight(card, w, s);
  cv.rect(x, y, w, h, { fill: card.fill || c.fill, stroke: c.stroke, dash: card.dash, sw: 2.4 });
  const pad = s.pad;
  const inner = w - pad * 2;
  let cy = y + pad * 0.8;
  if (card.badge) {
    cv.chip(x + w - pad * 0.6, y - s.chip * 0.78, card.badge.text, card.badge.kind, s.chip, { anchor: 'end' });
  }
  if (card.title) {
    const lines = wrap(card.title, inner, s.title, true);
    lines.forEach((l, i) => cv.text(l, x + pad, cy + s.title * 0.92 + i * s.title * 1.18, s.title, { bold: true, color: card.titleColor || INK }));
    cy += lines.length * s.title * 1.18 + 4;
  }
  if (card.sub) {
    cy += cv.para(card.sub, x + pad, cy - s.sub * 0.15, inner, s.sub, { color: c.stroke, lh: 1.25 }) + 2;
  }
  for (const item of card.body || []) {
    const bullet = item.startsWith('• ');
    const txt = bullet ? item.slice(2) : item;
    const ind = bullet ? s.body * 0.9 : 0;
    if (bullet) cv.text('•', x + pad, cy + s.body * 0.98, s.body, { color: c.stroke, bold: true });
    cy += cv.para(txt, x + pad + ind, cy - s.body * 0.02, inner - ind, s.body, { lh: 1.25 }) + s.gap;
  }
  if (card.chips && card.chips.length) {
    for (const row of chipRows(card.chips, inner, s)) {
      let cx = x + pad;
      for (const ch of row) {
        cv.chip(cx, cy + 4, ch.text, ch.kind, s.chip);
        cx += ch.w + 10;
      }
      cy += s.chip * 1.55 + 10;
    }
  }
  return { x, y, w, h, l: [x, y + h / 2], r: [x + w, y + h / 2], t: [x + w / 2, y], b: [x + w / 2, y + h] };
}

function column(cv, x, y, w, h, num, title, kind, s) {
  const c = PALETTE[kind];
  cv.rect(x, y, w, h, { fill: c.fill + '66', stroke: c.stroke, radius: 28, sw: 2, dash: [2, 0] });
  const r = s.head * 0.62;
  cv.circle(x + 26 + r, y + 22 + r, r * 2, { fill: c.stroke, stroke: c.stroke });
  cv.text(String(num), x + 26 + r, y + 22 + r + s.head * 0.3, s.head * 0.85, { anchor: 'middle', bold: true, color: '#ffffff' });
  cv.text(title, x + 26 + r * 2 + 16, y + 22 + r + s.head * 0.32, s.head, { bold: true, color: c.stroke });
  return y + 22 + r * 2 + 20;
}

module.exports = { Canvas, card, cardHeight, column, wrap, measure, PALETTE, INK };

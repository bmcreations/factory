// The base factory diagram as a swimlane: stages run left to right, actors are the rows.
const { Canvas, card, cardHeight, PALETTE } = require('./lib');

const out = process.argv[2] || 'out/factory';
const W = 2400;
const s = { pad: 18, title: 27, sub: 21, body: 22, gap: 3, chip: 19, head: 36 };

const M = 30;
const LABEL = 190;
const NCOL = 6;
const GAP = 12;
const colW = (W - M * 2 - LABEL - GAP * (NCOL - 1)) / NCOL;
const colX = (i) => M + LABEL + i * (colW + GAP);
const INSET = 10;
const cardW = colW - INSET * 2;
const CGAP = 34;

const stages = [
  ['1 Start', 'ask'],
  ['2 Spec', 'conduct'],
  ['3 Implement', 'build'],
  ['4 Verify and review', 'check'],
  ['5 Ship', 'ship'],
  ['6 Record and learn', 'ship'],
];

const lanes = [
  { name: 'You', sub: 'clear the human gates', kind: 'ask' },
  { name: 'Main session', sub: 'briefs and relays; watches nothing', kind: 'ask' },
  { name: 'Orchestrator', sub: 'one long turn per task; writes no app code', kind: 'conduct' },
  { name: 'Workers', sub: 'one narrow brief each; start no workers', kind: 'build' },
  { name: 'Checks', sub: 'a different model family reviews', kind: 'check' },
  { name: 'Machinery', sub: 'code, not judgment', kind: 'plain' },
];

// cells[lane][col] = list of cards, stacked top to bottom
const cells = lanes.map(() => stages.map(() => []));
const put = (lane, col, c) => {
  c.id = c.id || c.title;
  cells[lane][col].push(c);
  return c;
};

put(0, 0, { title: 'You', kind: 'ask', body: ['• Ask for a task', '• Clear the human gates', '• Read one final report'] });
put(1, 0, {
  title: 'Main session', kind: 'ask', fill: '#ffffff',
  body: ['• Handles simple asks itself: one stage, one worker, runs inline', '• Multi-stage task: briefs one orchestrator with the task, the checks and the stage table'],
});
put(2, 0, {
  title: 'Orchestrator', kind: 'conduct', fill: '#ffffff',
  body: ['• Reads the stage table (the project\'s factory.yml or pipeline.md, else the default stages)', '• Dispatches workers, runs the checks'],
});
put(2, 1, {
  title: 'The spec opens with four lines', kind: 'conduct',
  body: ['GOAL  the outcome', 'DONE MEANS  the observable result', 'NEVER  what no worker may do', 'OWNER  who approves and merges'],
  chips: [{ text: 'you approve the spec', kind: 'gate' }],
});
put(2, 2, {
  title: 'Every brief carries', kind: 'conduct', fill: '#ffffff',
  body: ['• The spec, inlined', '• File pointers research found', '• The check: entry point, setup, action, expected result, what would fail'],
});
put(3, 2, { title: 'Workers', kind: 'build', fill: '#ffffff', body: ['• Cheapest model from the device roster', '• Report  stage: <from> → <to>'] });
put(3, 2, {
  title: 'Slices', kind: 'build', dash: [10, 7], sub: 'only with 3+ independent pieces',
  body: ['Slice 0: interfaces and shared types', 'Slices 1, 2, 3: own worktree, owned paths, model, check', 'Slices merge in dependency order'],
});
put(4, 2, { id: 'fails', title: 'Gate fails', kind: 'escalate', body: ['Back to the same worker with the exact fixes'] });
put(4, 2, { title: 'Two strikes', kind: 'escalate', body: ['Re-scope once. Fails twice more: wake you'] });
put(4, 2, { title: 'Scope changes', kind: 'escalate', body: ['You pick from 2 or 3 options'] });
put(4, 3, {
  title: 'Verify', kind: 'check', fill: '#ffffff',
  body: ['Run the checks on the branch. A failed check keeps the stage open; rerun after the fix.'],
});
put(4, 3, {
  title: 'Review gate', kind: 'check', sub: 'reviewer from a different model family',
  body: ['✓ Tests pass, last 20 lines pasted', '✓ Build is clean', '✓ UI exercised on a running app', '✓ Diff inside the owned paths', '✓ Nothing breaks NEVER'],
});
put(3, 4, { title: 'Open PR', kind: 'ship', fill: '#ffffff', body: ['Only after verify and review pass'] });
put(3, 4, { title: 'Land', kind: 'ship', fill: '#ffffff', body: ['Comments, CI and conflicts driven to merge'] });
put(3, 4, { title: 'Finalize spec', kind: 'ship', fill: '#ffffff', body: ['Reconcile the spec with what shipped'] });
put(2, 5, {
  title: 'One final report', kind: 'ship', sub: 'carries every agent\'s stage lines',
  body: ['Goal · Done, with the check that shows it · Next · Needs you · Found'],
});
put(1, 5, { title: 'Relays the report', kind: 'ask', fill: '#ffffff', body: ['Decisions, blockers and the final report'] });
put(0, 5, { title: 'Read one final report', kind: 'ask', body: ['Your gates are cleared'] });
put(5, 0, {
  title: 'Pipeline and policy', kind: 'conduct', fill: '#ffffff', sub: 'factory.yml, pipeline.md, garden policy',
  body: ['An edit you applied lands here. validate and render --check guard it; the next runs record against it.'],
});
put(5, 4, {
  title: 'Garden', kind: 'ship', sub: 'factory garden, no model',
  body: ['Findings: k of n runs hit it, min-data floor', '→ propose an edit; you edit factory.yml and mark it applied', '→ later runs test it; verify compares before and after (observational)'],
  chips: [{ text: 'you edit factory.yml', kind: 'gate' }],
});
put(5, 5, {
  title: 'Run record', kind: 'ship', fill: '#ffffff', sub: 'factory scorecard, no model',
  body: ['One entry per finished run, failed and aborted included, before the final report'],
});

// Layout: measure every cell, then size each lane to its tallest cell.
const HEAD = 90;
const top = 100;
const laneH = cells.map((row, li) => {
  let h = 0;
  row.forEach((cell) => {
    if (!cell.length) return;
    const t = cell.reduce((a, c) => a + cardHeight(c, cardW, s), 0) + CGAP * (cell.length - 1);
    h = Math.max(h, t);
  });
  return h + 48 + (li === lanes.length - 1 ? 70 : 0);
});
const laneY = [];
let yy = top + HEAD;
laneH.forEach((h) => {
  laneY.push(yy);
  yy += h + 10;
});
const bodyEnd = yy;
const legendY = bodyEnd + 20;
const H = legendY + 270;

const cv = new Canvas(W, H, 11);
cv.text('The factory', 40, 72, 56, { bold: true });
cv.text('Stages run left to right; each row is who does the work. The loop at the bottom feeds back into the next run.', 380, 70, 26, { color: '#495057' });

// Stage headers
stages.forEach(([t, k], i) => {
  const c = PALETTE[k];
  cv.rect(colX(i), top + 10, colW, 60, { fill: c.fill, stroke: c.stroke, radius: 20, sw: 2.2 });
  cv.text(t, colX(i) + colW / 2, top + 50, 30, { anchor: 'middle', bold: true, color: c.stroke });
});

// Lane bands and labels
lanes.forEach((l, li) => {
  const c = PALETTE[l.kind];
  cv.rect(M, laneY[li], W - M * 2, laneH[li], { fill: c.fill + '55', stroke: c.stroke, radius: 22, sw: 1.8 });
  cv.text(l.name, M + 18, laneY[li] + 44, 30, { bold: true, color: c.stroke });
  cv.para(l.sub, M + 18, laneY[li] + 54, LABEL - 36, 20, { color: '#495057', lh: 1.2 });
});

// Cards
const R = {};
cells.forEach((row, li) =>
  row.forEach((cell, ci) => {
    let y = laneY[li] + 24;
    cell.forEach((c) => {
      const r = card(cv, colX(ci) + INSET, y, cardW, c, s);
      R[c.id] = r;
      y += r.h + CGAP;
    });
  })
);
const A = { sw: 3 };
const col = (k) => ({ ...A, stroke: PALETTE[k].stroke });
const down = (a, b, k) => cv.arrow([a.b, [b.t[0], b.t[1] - 4]], col(k));
const right = (a, b, k) => cv.arrow([a.r, [b.l[0] - 4, b.l[1]]], col(k));
// elbow from a's right edge to b's left edge, turning in the gutter between columns
const elbow = (a, b, k, o = {}) => {
  const mx = a.r[0] + INSET + GAP / 2 + (o.dx || 0);
  cv.arrow([a.r, [mx, a.r[1]], [mx, b.l[1]], [b.l[0] - 4, b.l[1]]], { ...col(k), ...o });
};

down(R['You'], R['Main session'], 'ask');
down(R['Main session'], R['Orchestrator'], 'conduct');
right(R['Orchestrator'], R['The spec opens with four lines'], 'conduct');
right(R['The spec opens with four lines'], R['Every brief carries'], 'conduct');
down(R['Every brief carries'], R['Workers'], 'build');
down(R['Workers'], R['Slices'], 'build');
elbow(R['Slices'], R['Verify'], 'check', { dx: -8 });
down(R['Verify'], R['Review gate'], 'check');
// gate fails: back to the same worker
const esc = { stroke: PALETTE.escalate.stroke, sw: 2.8, dash: [10, 8] };
cv.arrow([R['fails'].t, [R['fails'].t[0], R['Slices'].y + R['Slices'].h + 6]], esc);
const gx0 = R['Review gate'].x - INSET - GAP / 2 + 8;
cv.arrow([R['Review gate'].l, [gx0, R['Review gate'].l[1]], [gx0, R['fails'].l[1] + 20], [R['fails'].r[0] + 6, R['fails'].l[1] + 20]], esc);
elbow(R['Review gate'], R['Open PR'], 'ship');
down(R['Open PR'], R['Land'], 'ship');
down(R['Land'], R['Finalize spec'], 'ship');
// finalize -> run record (machinery), run record -> final report (orchestrator)
const rr = R['Run record'];
const fr = R['One final report'];
const fx = rr.x + rr.w * 0.3;
cv.arrow([R['Finalize spec'].r, [fx, R['Finalize spec'].r[1]], [fx, rr.t[1] - 4]], col('ship'));
const ux = rr.x + rr.w * 0.7;
cv.arrow([[ux, rr.t[1]], [ux, fr.y + fr.h + 4]], col('ship'));
cv.arrow([[fr.x + fr.w * 0.5, fr.y], [fr.x + fr.w * 0.5, R['Relays the report'].y + R['Relays the report'].h + 4]], col('ask'));
cv.arrow([[R['Relays the report'].x + R['Relays the report'].w * 0.5, R['Relays the report'].y], [R['Read one final report'].x + R['Read one final report'].w * 0.5, R['Read one final report'].y + R['Read one final report'].h + 4]], col('ask'));
cv.arrow([rr.l, [R['Garden'].r[0] + 4, R['Garden'].r[1]]], col('ship'));

// The gardening loop: along the bottom of the Machinery lane back to the policy, then into the next run
const GL = { stroke: '#7446d1', sw: 3, dash: [12, 8] };
const ly = laneY[5] + laneH[5] - 28;
const pol = R['Pipeline and policy'];
const gar = R['Garden'];
cv.arrow([[gar.t[0] - 20, gar.y + gar.h], [gar.t[0] - 20, ly], [pol.t[0], ly], [pol.t[0], pol.y + pol.h + 6]], GL);
cv.arrow([[pol.t[0], pol.y], [pol.t[0], R['Orchestrator'].y + R['Orchestrator'].h + 6]], GL);
cv.text('the gardening loop: you apply an edit, the next runs test it, verify compares', (pol.t[0] + gar.t[0]) / 2, ly - 12, 22, { anchor: 'middle', color: GL.stroke, bold: true });

// Legend
const by = legendY;
const bh = H - by - 20;
cv.rect(M, by, W - M * 2, bh, { fill: '#ffffff', stroke: '#495057', radius: 24, sw: 2 });
cv.text('Default stages', M + 26, by + 62, 32, { bold: true });
const chain = [['start', 'ask'], ['spec', 'conduct'], ['implement', 'build'], ['verify', 'check'], ['review', 'check'], ['open PR', 'ship'], ['land', 'ship'], ['finalize spec', 'ship']];
let cx = M + 330;
chain.forEach(([t, k], i) => {
  const w = cv.chip(cx, by + 30, t, k, 24);
  cx += w + (i < chain.length - 1 ? 50 : 0);
  if (i < chain.length - 1) cv.arrow([[cx - 46, by + 52], [cx - 6, by + 52]], { sw: 2.4, headSize: 12 });
});
cv.text('A stage runs only when its trigger fires. A project\'s factory.yml (or pipeline.md) replaces or extends this list.', M + 330, by + 104, 22, { color: '#495057' });
cv.text('Human gates', M + 26, by + 172, 32, { bold: true });
let gx = M + 330;
for (const t of ['spec approval', 'real money or irreversible action', 'risky-diff finding', 'final report', 'apply a garden change']) {
  gx += cv.chip(gx, by + 140, t, 'gate', 24) + 24;
}
cv.text('Machinery rows are code (scorecard, garden, validate), not model judgment. k of n: k of the n runs read showed the finding.', M + 330, by + 230, 22, { color: '#495057' });
console.log(cv.save(out));

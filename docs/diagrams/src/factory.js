// The base factory diagram: the skill's three layers, default stages, human gates, and the gardening loop.
const { Canvas, card, column, PALETTE } = require('./lib');

const out = process.argv[2] || 'out/factory';
const W = 2400;
const H = 1940;
const cv = new Canvas(W, H, 11);
const s = { pad: 20, title: 29, sub: 23, body: 24, gap: 4, chip: 20, head: 40 };

cv.text('The factory', 40, 72, 56, { bold: true });
cv.text('Three layers keep the thread you talk to quiet while the work runs: main session, orchestrator, workers.', 380, 70, 28, { color: '#495057' });

const M = 30, G = 24;
const CW = (W - M * 2 - G * 4) / 5;
const top = 110;
const colH = 1480;
const xs = [0, 1, 2, 3, 4].map((i) => M + i * (CW + G));
const IN = 16;
const cw = CW - IN * 2;
const names = [['Ask', 'ask'], ['Conduct', 'conduct'], ['Build', 'build'], ['Cross-check', 'check'], ['Ship', 'ship']];
const starts = names.map(([t, k], i) => column(cv, xs[i], top, CW, colH, i + 1, t, k, s));
function stack(i, cards, gap = 22) {
  let y = starts[i];
  return cards.map((c) => {
    const r = card(cv, xs[i] + IN, y, cw, c, s);
    y += r.h + gap;
    return r;
  });
}
const A = { sw: 3 };
const down = (a, b, color) => cv.arrow([a.b, [b.t[0], b.t[1] - 4]], { ...A, stroke: color });

// 1 Ask
const [you, main, one] = stack(0, [
  { title: 'You', kind: 'ask', body: ['• Ask for a task', '• Clear the human gates', '• Read one final report'] },
  {
    title: 'Main session', kind: 'ask', fill: '#ffffff', sub: 'Does not watch workers or relay routine updates',
    body: ['• Handles simple asks itself', '• Multi-stage task: briefs one orchestrator with the task, the checks and the stage table', '• Relays decisions, blockers and the final report'],
  },
  { title: 'One stage, one worker?', kind: 'plain', body: ['Runs inline. No orchestrator.'] },
]);
down(you, main, PALETTE.ask.stroke);

// 2 Conduct
const cond = stack(1, [
  {
    title: 'Orchestrator', kind: 'conduct', fill: '#ffffff', sub: 'One long turn per task',
    body: ['• Reads the stage table, or the default stages', '• Writes the frozen spec', '• Dispatches workers, runs the checks', '• Writes no app code'],
  },
  {
    title: 'The spec opens with four lines', kind: 'conduct',
    body: ['GOAL  the outcome', 'DONE MEANS  the observable result that ends the task', 'NEVER  what no worker may do', 'OWNER  who approves and merges'],
    chips: [{ text: 'you approve the spec', kind: 'gate' }],
  },
  {
    title: 'Every brief carries', kind: 'conduct', fill: '#ffffff',
    body: ['• The spec, inlined', '• File pointers research found', '• The check: entry point, setup, action, expected result, what would fail'],
  },
], 20);
const [orch, specc, brief] = cond;
const policy = card(cv, xs[1] + IN, brief.y + brief.h + 20, cw, {
  title: 'Pipeline and policy', kind: 'conduct', fill: '#ffffff', sub: 'pipeline.md, factory.yml, garden policy',
  body: ['A verified garden change lands here; the next run reads it'],
}, s);
cv.arrow([[main.r[0] + 2, main.y + 40], [orch.l[0] - 4, main.y + 40]], { ...A, stroke: PALETTE.conduct.stroke });
down(orch, specc, PALETTE.conduct.stroke);
down(specc, brief, PALETTE.conduct.stroke);

// 3 Build
const [workers, slices] = stack(2, [
  {
    title: 'Workers', kind: 'build', fill: '#ffffff',
    body: ['• One narrow brief each', '• Cheapest model from the device roster', '• Start no workers of their own'],
  },
  {
    title: 'Slices', kind: 'build', dash: [10, 7],
    sub: 'when there are 3+ independent pieces',
    body: ['Slice 0: interfaces, shared types with stub bodies', 'Slices 1, 2, 3: each its own worktree, owned paths, model, check', 'One feature branch: slices merge in dependency order', 'Fewer than 3 pieces: one worker is cheaper'],
  },
], 34);
cv.arrow([[brief.r[0] + 2, brief.y + 50], [workers.l[0] - 28, brief.y + 50], [workers.l[0] - 28, workers.y + 50], [workers.l[0] - 4, workers.y + 50]], { ...A, stroke: PALETTE.build.stroke });
down(workers, slices, PALETTE.build.stroke);

// 4 Cross-check
const [verify, review, ...esc] = stack(3, [
  {
    title: 'Verify', kind: 'check', fill: '#ffffff',
    body: ['Run the checks on the branch. A failed check keeps the stage open; rerun after the fix.'],
  },
  {
    title: 'Review gate', kind: 'check', sub: 'Reviewer from a different model family',
    body: ['✓ Tests pass, last 20 lines pasted', '✓ Build is clean', '✓ UI exercised on a running app', '✓ Diff inside the owned paths', '✓ Nothing breaks NEVER'],
  },
  { title: 'Gate fails', kind: 'escalate', body: ['Back to the same worker with the exact fixes'] },
  { title: 'Two strikes', kind: 'escalate', body: ['Re-scope once. Fails twice more: wake you'] },
  { title: 'Scope changes', kind: 'escalate', body: ['You pick from 2 or 3 options'] },
], 18);
cv.arrow([[slices.r[0] + 2, slices.y + 50], [verify.l[0] - 28, slices.y + 50], [verify.l[0] - 28, verify.y + 50], [verify.l[0] - 4, verify.y + 50]], { ...A, stroke: PALETTE.check.stroke });
down(verify, review, PALETTE.check.stroke);
cv.arrow(
  [[esc[0].l[0] - 2, esc[0].l[1]], [xs[3] - 10, esc[0].l[1]], [xs[3] - 10, slices.y + slices.h - 30], [slices.r[0] + 6, slices.y + slices.h - 30]],
  { stroke: PALETTE.escalate.stroke, sw: 2.6, dash: [10, 8] }
);

// 5 Ship
const [pr, land, fin, rec, report, garden] = stack(4, [
  { title: 'Open PR', kind: 'ship', fill: '#ffffff', body: ['Only after verify and review pass'] },
  { title: 'Land', kind: 'ship', fill: '#ffffff', body: ['Comments, CI and conflicts driven to merge'] },
  { title: 'Finalize spec', kind: 'ship', fill: '#ffffff', body: ['Reconcile the spec with what shipped'] },
  {
    title: 'Run record', kind: 'ship', fill: '#ffffff', sub: 'factory scorecard, no model',
    body: ['One entry per finished run, failed and aborted included, before the final report'],
  },
  {
    title: 'One final report', kind: 'ship', sub: 'Carries every agent\'s stage lines',
    body: ['Goal', 'Done, with the check that shows it', 'Next', 'Needs you', 'Found'],
  },
  {
    title: 'Garden', kind: 'ship', sub: 'factory garden, no model',
    body: ['Findings: k of n runs, min-data floor', '→ propose an edit; you edit factory.yml and mark it applied', '→ later runs test it; verify compares before and after (observational)'],
    chips: [{ text: 'you edit factory.yml', kind: 'gate' }],
  },
], 30);
cv.arrow([[review.r[0] + 2, review.y + 50], [pr.l[0] - 28, review.y + 50], [pr.l[0] - 28, pr.y + 50], [pr.l[0] - 4, pr.y + 50]], { ...A, stroke: PALETTE.ship.stroke });
down(pr, land, PALETTE.ship.stroke);
down(land, fin, PALETTE.ship.stroke);
down(fin, rec, PALETTE.ship.stroke);
down(rec, report, PALETTE.ship.stroke);
down(report, garden, PALETTE.ship.stroke);

// The gardening loop
const GL = { stroke: '#7446d1', sw: 3, dash: [12, 8] };
const gy = top + colH - 50;
cv.arrow([[garden.l[0] - 2, garden.y + 70], [xs[4] - 12, garden.y + 70], [xs[4] - 12, gy], [policy.t[0], gy], [policy.t[0], policy.y + policy.h + 4]], GL);
cv.arrow([[policy.l[0] - 2, policy.y + 40], [xs[1] - 12, policy.y + 40], [xs[1] - 12, orch.y + 150], [orch.l[0] - 4, orch.y + 150]], GL);
cv.text('the gardening loop: you apply an edit, the next runs test it, verify compares', (xs[1] + xs[4]) / 2, gy - 12, 24, { anchor: 'middle', color: GL.stroke, bold: true });

const lane = top + colH + 34;
cv.arrow(
  [[report.r[0] - 20, report.y + report.h - 20], [xs[4] + CW + 14, report.y + report.h - 20], [xs[4] + CW + 14, lane], [xs[0] + 80, lane], [xs[0] + 80, top + colH + 4]],
  { stroke: PALETTE.ship.stroke, sw: 3, dash: [12, 8] }
);
cv.text('the final report goes back to you through the main session', W / 2, lane - 10, 24, { anchor: 'middle', color: PALETTE.ship.stroke, bold: true });

// Legend
const by = lane + 30;
const bh = H - by - 24;
cv.rect(M, by, W - M * 2, bh, { fill: '#ffffff', stroke: '#495057', radius: 24, sw: 2 });
cv.text('Default stages', M + 26, by + 62, 32, { bold: true });
const chain = [['start', 'ask'], ['spec', 'conduct'], ['implement', 'build'], ['verify', 'check'], ['review', 'check'], ['open PR', 'ship'], ['land', 'ship'], ['finalize spec', 'ship']];
let cx = M + 330;
chain.forEach(([t, k], i) => {
  const w = cv.chip(cx, by + 30, t, k, 24);
  cx += (typeof w === 'number' ? w : t.length * 15 + 36) + (i < chain.length - 1 ? 50 : 0);
  if (i < chain.length - 1) cv.arrow([[cx - 46, by + 52], [cx - 6, by + 52]], { sw: 2.4, headSize: 12 });
});
cv.text('A stage runs only when its trigger fires. A project\'s factory.yml (or pipeline.md) replaces or extends this list.', M + 330, by + 104, 22, { color: '#495057' });
cv.text('Human gates', M + 26, by + 172, 32, { bold: true });
let gx = M + 330;
for (const t of ['spec approval', 'real money or irreversible action', 'risky-diff finding', 'final report', 'apply a garden change']) {
  gx += cv.chip(gx, by + 140, t, 'gate', 24) + 24;
}
cv.text('Each agent reports  stage: <from> → <to>  with the skip rule when a stage is skipped.', M + 330, by + 230, 22, { color: '#495057' });
console.log(cv.save(out));

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { build } from 'vite';
import { fileURLToPath } from 'node:url';

const result = await build({ configFile: false, envDir: false, logLevel: 'silent',
  build: { write: false, minify: false, lib: {
    entry: fileURLToPath(new URL('../src/features/task-outputs/taskOutputUtils.ts', import.meta.url)),
    formats: ['es'], fileName: 'scope'
  } }
});
const bundle = Array.isArray(result) ? result[0] : result;
const utils = await import('data:text/javascript;base64,' + Buffer.from(bundle.output.find(x => x.type === 'chunk').code).toString('base64'));
globalThis.window = { location: { origin: 'https://preview.invalid' } };

test('risk level aliases agree with the authoritative workspace summary', () => {
  for (const level of [' high ', 'HIGH', '高', '高危', '高风险']) {
    assert.equal(utils.getRiskLevel({ risk_level: level, decision: 'reject' }), '高危');
  }
  for (const level of [' medium ', 'MID', '中', '中危', '中风险']) {
    assert.equal(utils.getRiskLevel({ risk_level: level, decision: 'reject' }), '中危');
  }
});

test('unknown, incomplete and manually flagged outputs are never classified as no risk', () => {
  for (const item of [{}, { decision: 'review', risk_level: 'unknown' },
    { decision: 'pass', audit_completion_status: 'partial' },
    { decision: 'pass', manual_review_required: true }, { decision: 'pass', audit_gaps: ['missing audio'] }]) {
    assert.equal(utils.isNoRiskOutput(item), false, JSON.stringify(item));
  }
  assert.equal(utils.isNoRiskOutput({ decision: 'pass', audit_completion_status: 'completed' }), true);
});

test('all task results beyond 1000 are read with a stable ID cursor, including old risks', async () => {
  let data = Array.from({ length: 1280 }, (_, i) => ({ id: i + 1, job_id: 'task', decision: i < 12 ? 'reject' : 'pass', risk_level: i < 12 ? 'high' : 'none' }));
  let requests = 0;
  globalThis.fetch = async (input) => {
    const query = new URL(input).searchParams;
    assert.equal(query.get('job_id'), 'task');
    requests++;
    const after = Number(query.get('after_id') || 0);
    const all = data.filter(x => x.id > after).sort((a,b) => query.get('sort') === 'latest' ? b.id-a.id : a.id-b.id);
    const items = all.slice(0, Number(query.get('limit')));
    // A new result arriving between requests must not move this read's cutoff.
    if (requests === 1) data.push({ id: 1281, job_id: 'task', decision: 'reject', risk_level: 'high' });
    return Response.json({ items, total: all.length, next_after_id: Math.max(after, ...items.map(x => x.id)) });
  };
  const outputs = await utils.fetchAllTaskOutputs('task');
  assert.equal(outputs.length, 1280);
  assert.equal(outputs[0].id, 1280);
  assert.equal(outputs.at(-1).id, 1);
  assert.equal(new Set(outputs.map(x => x.id)).size, 1280);
  const summary = utils.buildOutputSummary(outputs.map(utils.mapAuditResultToTaskOutput));
  assert.equal(summary.total, 1280);
  assert.equal(summary.highRisk, 12);
  assert.equal(summary.noRisk, 1268);
  assert.equal(requests, 3);
});

test('pagination errors do not return a partial dataset as a complete result', async () => {
  let requests = 0;
  globalThis.fetch = async () => {
    requests++;
    if (requests === 1) return Response.json({ items: [{ id: 1280 }], total: 1280 });
    return Response.json({ detail: 'page unavailable' }, { status: 503 });
  };
  await assert.rejects(() => utils.fetchAllTaskOutputs('task'), /page unavailable/);
});

test('an empty task is a verified zero without extra page requests', async () => {
  let requests = 0;
  globalThis.fetch = async () => { requests++; return Response.json({ items: [], total: 0 }); };
  assert.deepEqual(await utils.fetchAllTaskOutputs('task'), []);
  assert.equal(requests, 1);
});

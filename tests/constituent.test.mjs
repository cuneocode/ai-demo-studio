import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync, statSync } from 'node:fs';
import { demoById } from '../config/demos.ts';
import { appForDemo } from '../config/apps.ts';
import { runtimeForUseCase, runtimeForPath, rewriteRuntimePath } from '../config/use-cases.ts';
import { parseStudioRoute } from '../app/studio/route.ts';
import { createEmulatedRequest } from '../app/run/emulated-transport.ts';
import { architectureDiagrams } from '../app/map/drawio/registry.ts';
import { composeCanvas } from '../app/map/drawio/canvas.ts';

const capture = JSON.parse(readFileSync('demos/constituent-services/fixtures/emulated/capture.json', 'utf8'));
const guidance = JSON.parse(readFileSync('demos/constituent-services/fixtures/guidance.json', 'utf8'));

test('Public Sector owns the fully registered constituent package and independent lightweight runtime', () => {
  const demo = demoById('constituent-services');
  assert.equal(demo.emulated, true);
  assert.equal(appForDemo(demo.id).id, 'public-sector');
  assert.equal(parseStudioRoute('/apps/public-sector/demos/constituent-services').valid, true);
  assert.equal(parseStudioRoute('/apps/fsi/demos/constituent-services').valid, false);
  const runtime = runtimeForUseCase(demo.id);
  assert.equal(runtime.port, 8027);
  assert.equal(runtimeForPath('/api/constituent/runs').id, runtime.id);
  assert.equal(rewriteRuntimePath(runtime, '/api/constituent/runs'), '/api/constituent/runs');
  assert.deepEqual(runtime.sharedBindings, ['models', 'ai-defense', 'agent-observability', 'agent-control']);
  assert.equal(runtime.components, undefined);
  assert.match(runtime.requirements, /No GPU or model weights/);
});

test('published capture retains source hashes and genuine completed integration evidence', () => {
  assert.equal(capture.sourceRuns.length, guidance.scenarios.length);
  assert.ok(Date.parse(capture.recordedAt));
  assert.match(capture.sourceRevision, /^[a-f0-9]{40}$/);
  for (const [file, hash] of Object.entries(capture.sourceFiles)) assert.equal(createHash('sha256').update(readFileSync(file)).digest('hex'), hash, file);
  assert.ok(statSync('demos/constituent-services/fixtures/emulated/capture.json').size < 400_000);
  for (const id of capture.sourceRuns) {
    const journal = capture.runs[id];
    const initial = journal.pages[0].run;
    const final = journal.pages.at(-1).run;
    const scenario = guidance.scenarios.find(s => s.question === initial.result.question);
    assert.ok(scenario);
    assert.equal(initial.status, ['ai-defense', 'agent-controls'].includes(scenario.id) ? 'blocked' : 'completed');
    assert.equal(initial.result.security.mode, 'enforce');
    assert.ok(initial.result.security.checks > 0);
    assert.equal(initial.result.telemetry.status, 'recorded');
    assert.ok(initial.result.telemetry.trace_id);
    assert.equal(initial.result.case, undefined);
    if (initial.status === 'completed') {
      assert.ok(initial.result.citations.length);
      assert.ok(initial.result.usage.llm_calls > 0);
      assert.equal(initial.result.controls.status, 'allowed');
      assert.equal(initial.result.controls.checks.length, 3);
      assert.ok(initial.result.controls.checks.every(c => c.execution_id));
      assert.equal(final.result.case.synthetic, true);
      assert.equal(journal.events.filter(e => e.kind === 'hitl.decision').length, 1);
    } else {
      assert.equal(initial.result.blocked_by, scenario.id === 'ai-defense' ? 'ai-defense' : 'agent-control');
      assert.equal(final.result.case, undefined);
      assert.equal(initial.result.answer, undefined);
      if (scenario.id === 'agent-controls') assert.ok(initial.result.controls.checks.some(c => c.status === 'blocked' && c.execution_id));
    }
  }
});

test('Emulated serves all scenarios, confirmation and restored receipts without network access', async () => {
  const values = new Map();
  const storage = { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value) };
  let request = createEmulatedRequest(capture, storage, 'isolated-test');
  const session = await (await request('/api/constituent/sessions', { method: 'POST', body: '{}' })).json();
  for (const scenario of guidance.scenarios) {
    const opened = await (await request('/api/constituent/runs', { method: 'POST', body: JSON.stringify({ session_id: session.id, request_id: 'random-test-id', question: scenario.question }) })).json();
    let page = await (await request(`/api/constituent/runs/${opened.run_id}`)).json();
    assert.equal(page.run.result.question, scenario.question);
    if (page.run.status === "blocked") continue;
    const path = `/api/constituent/runs/${opened.run_id}/handoff`;
    const body = { confirmed: true, reason: page.run.result.handoff_reason || 'Please review the cited DMV question.' };
    assert.equal((await request(path, { method: 'POST', body: JSON.stringify({ ...body, confirmed: false }) })).status, 422);
    assert.equal((await request(path, { method: 'POST', body: JSON.stringify(body) })).status, 200);
    request = createEmulatedRequest(capture, storage, 'isolated-test');
    page = await (await request(`/api/constituent/runs/${opened.run_id}`)).json();
    assert.ok(page.run.result.case.id);
    assert.equal(new Set(page.events.map(e => e.id)).size, page.events.length);
  }
  assert.equal((await request('/api/constituent/runs', { method: 'POST', body: '{"question":"uncaptured input"}' })).status, 422);
  assert.equal((await request('https://external.example/api/constituent/guidance')).status, 422);
});

test('constituent canvas connects actual callers, enforcement and tracing components', () => {
  const diagram = architectureDiagrams['constituent-services'];
  const doc = composeCanvas(diagram.pages, diagram.catalog);
  assert.ok(Object.values(doc.items).some(c => c.id === 'workload::agent' && c.componentType === 'agent'));
  assert.ok(Object.values(doc.items).some(c => c.id === 'workload::search' && c.componentType === 'tool'));
  const endpoints = Object.values(doc.items).filter(c => c.componentType === 'model' && !c.modes?.every(m => m === 'proposed'));
  assert.equal(endpoints.length, 1);
  assert.ok(doc.edges.some(e => e.from === 'workload::agent' && e.to === 'defense::guards' && e.layer === 'security'));
  assert.ok(doc.edges.some(e => e.from === 'workload::agent' && e.to === 'observe::trace' && e.layer === 'observability'));
});

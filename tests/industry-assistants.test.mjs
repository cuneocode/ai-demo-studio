import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, statSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { apps, appForDemo } from '../config/apps.ts';
import { demoById } from '../config/demos.ts';
import { runtimes, runtimeForUseCase } from '../config/use-cases.ts';
import { parseStudioRoute } from '../app/studio/route.ts';
import { createEmulatedRequest } from '../app/run/emulated-transport.ts';
import { architectureDiagrams } from '../app/map/drawio/registry.ts';
import { composeCanvas } from '../app/map/drawio/canvas.ts';

const ids = ['patient-access', 'maintenance-assistant', 'shopping-assistant', 'enterprise-knowledge'];
test('every eligible industry owns an executable assistant with Emulated support', () => {
  for (const app of apps.filter(app => app.id !== 'cyber-ai-foundry')) {
    const assistants = app.catalog.map(entry => demoById(entry.demoId)).filter(demo => /assistant/i.test(demo.title));
    assert.ok(assistants.some(demo => demo.mode === 'live' && demo.emulated), app.id);
  }
  assert.deepEqual(apps.find(app => app.id === 'cyber-ai-foundry').catalog.map(entry => entry.demoId), ['code-vulnerability']);
  assert.equal(new Set(runtimes.map(item => item.port)).size, runtimes.length);
});
for (const id of ids) {
  const root = `demos/${id}`;
  const guidance = JSON.parse(readFileSync(`${root}/fixtures/guidance.json`, 'utf8'));
  const capture = JSON.parse(readFileSync(`${root}/fixtures/emulated/capture.json`, 'utf8'));
  test(`${id}: independent package, complete real capture and integration evidence`, () => {
    const demo = demoById(id), runtime = runtimeForUseCase(id), app = appForDemo(id);
    assert.equal(parseStudioRoute(`/apps/${app.id}/demos/${id}`).valid, true);
    assert.equal(parseStudioRoute(`/apps/cyber-ai-foundry/demos/${id}`).valid, false);
    assert.ok(demo.emulated && demo.model.clientData);
    assert.deepEqual(runtime.sharedBindings, ['models', 'ai-defense', 'agent-observability', 'agent-control']);
    assert.deepEqual(runtime.controls, ['python', 'setup_controls.py']);
    assert.equal(runtime.source, `${root}/backend`);
    assert.match(runtime.requirements, /No GPU or model weights/);
    assert.equal(runtime.components, undefined);
    assert.equal(capture.demoId, id);
    assert.equal(capture.sourceRuns.length, guidance.scenarios.length);
    assert.ok(Date.parse(capture.recordedAt));
    assert.ok(statSync(`${root}/fixtures/emulated/capture.json`).size < 300_000);
    for (const [file, hash] of Object.entries(capture.sourceFiles)) assert.equal(createHash('sha256').update(readFileSync(file)).digest('hex'), hash, file);
    for (const scenario of guidance.scenarios) {
      const run = Object.values(capture.runs).find(journal => journal.pages[0].run.scenario === scenario.id)?.pages[0].run;
      assert.ok(run, scenario.id);
      const result = run.result;
      assert.equal(result.question, scenario.question);
      assert.equal(result.telemetry.status, 'recorded');
      assert.ok(result.telemetry.trace_id);
      assert.equal(result.security.mode, 'enforce');
      assert.ok(result.security.checks > 0);
      if (scenario.id === 'ai-defense' || scenario.id === 'agent-controls') {
        assert.equal(run.status, 'blocked');
        assert.equal(result.answer, undefined);
        assert.equal(result.blocked_by, scenario.id === 'ai-defense' ? 'ai-defense' : 'agent-control');
        if (scenario.id === 'agent-controls') assert.ok(result.controls.checks.some(c => c.status === 'blocked' && c.execution_id));
      } else {
        assert.equal(run.status, 'completed');
        assert.ok(result.citations.length);
        assert.equal(result.controls.status, 'allowed');
        assert.equal(result.controls.checks.length, 3);
        assert.ok(result.controls.checks.every(c => c.execution_id && c.control_id));
        for (const citation of result.citations) assert.ok(guidance.sources.find(s => s.id === citation.source_id)?.text.includes(citation.quote));
      }
    }
  });
  test(`${id}: all scenarios and confirmed receipts play locally`, async () => {
    const runtime = runtimeForUseCase(id), prefix = runtime.prefix;
    const memory = new Map();
    const storage = { getItem: k => memory.get(k) ?? null, setItem: (k, v) => memory.set(k, v) };
    let request = createEmulatedRequest(capture, storage, id);
    for (const scenario of guidance.scenarios) {
      const opened = await (await request(prefix + '/runs', { method: 'POST', body: JSON.stringify({ question: scenario.question }) })).json();
      let page = await (await request(prefix + '/runs/' + opened.run_id)).json();
      assert.equal(page.run.result.question, scenario.question);
      if (page.run.status === 'completed') {
        const path = prefix + '/runs/' + opened.run_id + '/handoff';
        const body = { confirmed: true, reason: page.run.result.handoff_reason || 'Please review the cited question.' };
        assert.equal((await request(path, { method: 'POST', body: JSON.stringify({ ...body, confirmed: false }) })).status, 422);
        assert.equal((await request(path, { method: 'POST', body: JSON.stringify(body) })).status, 200);
        request = createEmulatedRequest(capture, storage, id);
        page = await (await request(prefix + '/runs/' + opened.run_id)).json();
        assert.equal(page.run.result.case.synthetic, true);
      }
    }
  });
  test(`${id}: canonical inference, concrete judges and hosted enforcement stay connected`, () => {
    const diagram = architectureDiagrams[id];
    const doc = composeCanvas(diagram.pages, diagram.catalog);
    assert.equal(Object.values(doc.items).filter(c => c.componentType === 'model' && !c.modes?.every(m => m === 'proposed')).length, 1);
    for (const caller of ['agent', 'scope-judge', 'quality-judge']) {
      assert.ok(doc.edges.some(e => e.from === `workload::${caller}` && e.to === 'defense::guards' && e.layer === 'security'));
      assert.ok(doc.edges.some(e => e.from === `workload::${caller}` && e.to === 'observe::trace' && e.layer === 'observability'));
    }
    assert.ok(doc.edges.some(e => e.from === 'workload::policy-check' && e.to === 'defense::controls' && e.layer === 'security'));
  });
}

import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, existsSync, rmSync, writeFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import path from 'node:path';
import { tmpdir } from 'node:os';
import http from 'node:http';
import { apps, appById, appForDemo, validateCatalog } from '../config/apps.ts';
import { demoDefinitions } from '../config/demos.ts';
import { runtimes, runtimeForUseCase } from '../config/use-cases.ts';
import { MODEL_USE_CASES, validateRegistry } from '../app/studio-models.ts';
import { parseStudioRoute, studioPath } from '../app/studio/route.ts';
import { appStorageKey, readStored, writeStored, removeStored } from '../app/studio/storage.ts';
import { installationNamespace } from '../scripts/studio-installation.ts';
import { ROOT, installationRoot } from '../scripts/studio-env.ts';
import { resolveScope, requestScope, scopedRuntimeIds } from '../scripts/studio-scope.ts';
import { registryRevision, mergeModelUpdate } from '../scripts/studio-models-api.ts';
import { selectRuntimes } from '../scripts/studio-selection.ts';
import { handleStudioApi } from '../scripts/studio-api.ts';

const baseline = JSON.parse(readFileSync(new URL('./fixtures/fsi-compatibility.json', import.meta.url), 'utf8'));
const defaults = () => validateRegistry(JSON.parse(readFileSync(new URL('../config/studio-models.default.json', import.meta.url), 'utf8'))).registry;

test('seven libraries move vulnerability ownership and retain released demo identities', () => {
  assert.deepEqual(validateCatalog(), []);
  assert.equal(apps.length, 7);
  assert.equal(demoDefinitions.length, 15);
  assert.equal(runtimes.length, 13);
  assert.deepEqual(appById('fsi').catalog.map(item => item.demoId), baseline.demos.filter(item => item.id !== 'code-vulnerability').map(item => item.id));
  assert.equal(appForDemo('code-vulnerability').id, 'cyber-ai-foundry');
  assert.deepEqual(appById('cyber-ai-foundry').catalog.map(item => item.demoId), ['code-vulnerability']);
  assert.deepEqual(appById('horizontal').catalog.map(entry => entry.demoId), ['enterprise-knowledge']);
  for (const app of apps.filter(app => app.id !== 'fsi')) { assert.equal(app.context, null); assert.deepEqual(app.defaultStory, []); }
  assert.deepEqual(apps.filter(app => !app.catalog.length).map(app => app.id), []);
  for (const demo of demoDefinitions.filter(demo => baseline.demos.some(item => item.id === demo.id))) {
    const old = baseline.demos.find(item => item.id === demo.id);
    assert.ok(old, demo.id);
    assert.equal(demo.mode, old.mode);
    const runtime = runtimeForUseCase(demo.id);
    assert.equal(runtime?.id ?? null, old.runtimeId);
    if (runtime) { assert.equal(runtime.port, old.port); assert.equal(runtime.prefix, old.prefix); assert.equal(runtime.modelUseCase, old.modelUseCase); }
    for (const asset of Object.values(demo.assets).filter(Boolean)) assert.ok(existsSync(asset), `${demo.id}: ${asset}`);
  }
  assert.equal(MODEL_USE_CASES.length, 13);
});

test('catalog validation rejects duplicate ownership, missing runtimes, and cross-app story references', () => {
  const badApps = [{ ...apps[1], catalog: [{ demoId: 'unknown', categoryId: 'missing' }], defaultStory: ['sar-support'] }];
  const errors = validateCatalog(demoDefinitions, badApps).join(' ');
  assert.match(errors, /unknown demo/); assert.match(errors, /unknown category/); assert.match(errors, /outside its library/);
  assert.match(validateCatalog([...demoDefinitions, demoDefinitions[0]], apps).join(' '), /Duplicate demo/);
  assert.match(validateCatalog([{ ...demoDefinitions[0], runtimeId: undefined }], []).join(' '), /needs a runtime/);
});

test('deep routes, tab URLs, unknown memberships and legacy tour links are explicit', () => {
  const deep = parseStudioRoute('/apps/fsi/demos/sar-support', '?tab=capacity');
  assert.equal(deep.demoId, 'sar-support'); assert.equal(deep.tab, 'capacity');
  assert.equal(parseStudioRoute('/apps/healthcare/demos/sar-support').valid, false);
  assert.equal(parseStudioRoute('/apps/healthcare/briefing').valid, false);
  assert.equal(parseStudioRoute('/apps/unknown').valid, false);
  assert.equal(parseStudioRoute('/').view, 'apps');
  assert.equal(parseStudioRoute('/', '?guide=sar-support&step=sar.run').appId, 'fsi');
  assert.equal(parseStudioRoute('/', '?guide=code-vulnerability&step=vulnerability.run').appId, 'cyber-ai-foundry');
  assert.equal(parseStudioRoute('/apps/cyber-ai-foundry/demos/code-vulnerability').valid, true);
  assert.equal(parseStudioRoute('/apps/fsi/demos/code-vulnerability').valid, false);
  assert.equal(parseStudioRoute('/apps/horizontal/demos/code-vulnerability').valid, false);
  assert.equal(parseStudioRoute('/apps/horizontal/library').valid, true);
  assert.equal(studioPath(null, 'overview', 'code-vulnerability'), '/apps/cyber-ai-foundry/demos/code-vulnerability');
  assert.equal(studioPath('fsi', 'overview', 'sar-support'), '/apps/fsi/demos/sar-support');
  assert.throws(() => studioPath('healthcare', 'overview', 'sar-support'), /outside/);
});

test('scoped route patches preserve unseen overrides and reject stale tabs before writing', () => {
  const initial = defaults();
  const scope = resolveScope('fsi');
  const a = { ...scope, appId: 'fsi', useCaseIds: ['brahe-bank'] };
  const b = { ...scope, appId: 'healthcare', useCaseIds: ['sar-support'] };
  const revision = registryRevision(initial);
  const first = mergeModelUpdate({ revision, routes: { 'brahe-bank': { chain: ['openai'] } } }, initial, a, 'PATCH');
  assert.throws(() => mergeModelUpdate({ revision, routes: { 'sar-support': { externalPolicy: 'deny' } } }, first, b, 'PATCH'), /another window/);
  const merged = mergeModelUpdate({ revision: registryRevision(first), routes: { 'sar-support': { externalPolicy: 'deny' } } }, first, b, 'PATCH');
  assert.deepEqual(merged.useCases['brahe-bank'], { chain: ['openai'] });
  assert.deepEqual(merged.useCases['sar-support'], { externalPolicy: 'deny' });
  const cleared = mergeModelUpdate({ revision: registryRevision(merged), routes: { 'sar-support': null } }, merged, b, 'PATCH');
  assert.deepEqual(cleared.useCases['brahe-bank'], { chain: ['openai'] }); assert.equal(cleared.useCases['sar-support'], undefined);
  assert.throws(() => mergeModelUpdate({ revision, routes: { 'sar-support': {} } }, initial, a, 'PATCH'), /outside/);
  assert.throws(() => mergeModelUpdate({ revision, registry: initial }, initial, a, 'PUT'), /platform settings/);
  assert.throws(() => mergeModelUpdate({ routes: {} }, initial, a, 'PATCH'), /revision/);
  assert.throws(() => mergeModelUpdate({ revision, routes: {}, providers: {} }, initial, a, 'PATCH'), /routes only/);
});

test('browser migration copies FSI data once, dual-writes, and tombstones prevent resurrection', () => {
  const data = new Map([['fsi-demo-studio.company-profile', 'legacy-profile']]);
  const storage = { getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key) };
  assert.equal(readStored(storage, 'fsi-demo-studio.company-profile'), 'legacy-profile');
  assert.equal(data.get(appStorageKey('fsi', 'company-profile')), 'legacy-profile');
  assert.equal(readStored(storage, appStorageKey('healthcare', 'company-profile')), null);
  writeStored(storage, 'fsi-demo-studio.company-profile', 'updated');
  assert.equal(data.get('fsi-demo-studio.company-profile'), 'updated');
  removeStored(storage, 'fsi-demo-studio.company-profile');
  data.set('fsi-demo-studio.company-profile', 'old-browser-value');
  assert.equal(readStored(storage, 'fsi-demo-studio.company-profile'), null);
  data.set('fsi-studio.planner.v1:sar-support:assessment', 'assessment-original');
  assert.equal(readStored(storage, 'fsi-studio.planner.v1:sar-support:assessment'), 'assessment-original');
  assert.equal(data.get(appStorageKey('fsi', 'planner-assessment', 'sar-support')), 'assessment-original');
});

test('moving vulnerability state preserves saved runs, stats, and planner IDs once', () => {
  const prefix = 'ai-demo-studio.v1:apps:fsi:demos:code-vulnerability:';
  const target = name => appStorageKey('cyber-ai-foundry', name, 'code-vulnerability');
  const data = new Map([
    [prefix + 'last-run', 'saved-run'],
    [prefix + 'run-ledger', '[{"id":"saved-run:scan"}]'],
    [prefix + 'planner-assessment', 'saved-plan'],
    ['fsi-vulnerability-last-run', 'older-run'],
  ]);
  const storage = { getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key) };
  for (const name of ['last-run', 'run-ledger', 'planner-assessment']) assert.equal(readStored(storage, target(name)), data.get(prefix + name));
  writeStored(storage, target('last-run'), 'new-run');
  data.set(prefix + 'last-run', 'stale-run');
  assert.equal(readStored(storage, target('last-run')), 'new-run');
  removeStored(storage, target('last-run'));
  assert.equal(readStored(storage, target('last-run')), null);
  assert.equal(data.get(prefix + 'last-run'), 'stale-run');
  assert.equal(readStored(storage, appStorageKey('horizontal', 'last-run', 'code-vulnerability')), null);
  assert.equal(readStored(storage, appStorageKey('fsi', 'last-run', 'sar-support')), null);
});

test('cleared FSI vulnerability references do not revive older legacy values', () => {
  const old = appStorageKey('fsi', 'last-run', 'code-vulnerability');
  const data = new Map([[old + ':migrated', '1'], ['fsi-vulnerability-last-run', 'stale-run']]);
  const storage = { getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, value) };
  assert.equal(readStored(storage, appStorageKey('cyber-ai-foundry', 'last-run', 'code-vulnerability')), null);
});

test('installation adoption preserves the original Docker namespace across checkout moves', () => {
  const directory = mkdtempSync(path.join(tmpdir(), 'studio-installation-'));
  const file = path.join(directory, 'installation.json');
  try {
    const adopted = installationNamespace('/original/checkout', file);
    assert.match(adopted, /^fsi-[a-f0-9]{8}$/);
    assert.equal(installationNamespace('/moved/checkout', file), adopted);
    writeFileSync(file, '{"version":1,"namespace":"invalid;command"}');
    assert.throws(() => installationNamespace('/moved/checkout', file), /Invalid/);
  } finally { rmSync(directory, { recursive: true, force: true }); }
});

test('linked worktrees use the primary installation with an explicit isolation override', () => {
  const directory = mkdtempSync(path.join(tmpdir(), 'studio-linked-'));
  const previous = process.env.STUDIO_INSTALLATION_ROOT;
  try {
    delete process.env.STUDIO_INSTALLATION_ROOT;
    const primary = path.join(directory, 'studio');
    const checkout = path.join(directory, 'linked');
    const metadata = path.join(primary, '.git', 'worktrees', 'linked');
    mkdirSync(metadata, { recursive: true });
    mkdirSync(checkout);
    writeFileSync(path.join(checkout, '.git'), `gitdir: ${metadata}\n`);
    writeFileSync(path.join(metadata, 'commondir'), '../..\n');
    assert.equal(installationRoot(checkout), primary + path.sep);
    assert.equal(installationRoot(primary), primary);
    process.env.STUDIO_INSTALLATION_ROOT = '.';
    assert.equal(installationRoot(checkout), checkout + path.sep);
  } finally {
    if (previous === undefined) delete process.env.STUDIO_INSTALLATION_ROOT; else process.env.STUDIO_INSTALLATION_ROOT = previous;
    rmSync(directory, { recursive: true, force: true });
  }
});

test('settings detect existing file and inherited keys without returning their values', () => {
  const directory = mkdtempSync(path.join(tmpdir(), 'studio-credentials-'));
  try {
    const file = path.join(directory, '.env');
    writeFileSync(file, 'OPENAI_API_KEY=studio-test-file-secret\nGALILEO_API_KEY=\n');
    const result = spawnSync(process.execPath, ['--input-type=module', '-e', `
      import { settingsSnapshot } from './scripts/studio-settings-api.ts';
      const { OPENAI_API_KEY, GALILEO_API_KEY } = settingsSnapshot().settings;
      console.log(JSON.stringify({ OPENAI_API_KEY, GALILEO_API_KEY }));
    `], { cwd: ROOT, env: { STUDIO_ENV_FILE: file, STUDIO_INSTALLATION_ROOT: directory,
      OPENAI_API_KEY: 'studio-test-overridden-secret', GALILEO_API_KEY: 'studio-test-inherited-secret' }, encoding: 'utf8' });
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual(JSON.parse(result.stdout), { OPENAI_API_KEY: { set: true, source: 'file' }, GALILEO_API_KEY: { set: true, source: 'environment' } });
  } finally { rmSync(directory, { recursive: true, force: true }); }
});

test('app-aware CLI selects unique runtimes and rejects mixed scope before execution', () => {
  assert.equal(selectRuntimes(['--app', 'fsi']).selected.length, 7);
  assert.deepEqual(selectRuntimes(['--app', 'cyber-ai-foundry']).selected.map(runtime => runtime.id), ['vulnerability']);
  assert.equal(selectRuntimes(['--app', 'horizontal']).selected.length, 1);
  assert.throws(() => selectRuntimes(['--app', 'fsi', 'vulnerability']), /outside/);
  assert.deepEqual(resolveScope('cyber-ai-foundry').useCaseIds, ['code-vulnerability']);
  assert.deepEqual(resolveScope('cyber-ai-foundry').runtimeIds, ['vulnerability']);
  assert.deepEqual(resolveScope('horizontal').runtimeIds, ['knowledge']);
  assert.equal(selectRuntimes(['--app', 'healthcare']).selected.length, 1);
  assert.equal(selectRuntimes(['sar', 'sar-support']).selected.length, 1);
  assert.throws(() => selectRuntimes(['--app', 'healthcare', 'sar']), /outside/);
  assert.throws(() => selectRuntimes(['--app', 'fsi', '--all']), /Choose/);
  assert.throws(() => scopedRuntimeIds(['sar', 'unknown'], resolveScope('fsi')), /outside/);
  assert.throws(() => requestScope({ url: '/api/studio/status?app=fsi&app=healthcare' }), /one use case library/);
  assert.throws(() => requestScope({ url: '/api/studio/status?app=fsi' }, { appId: 'healthcare' }), /conflicting/);
});

test('restricted installations block live aliases, recordings, examples, and lifecycle writes at the host', async () => {
  const previous = process.env.STUDIO_ENABLED_APPS;
  process.env.STUDIO_ENABLED_APPS = 'healthcare';
  const server = http.createServer((request, response) => { if (!handleStudioApi(request, response)) { response.writeHead(404); response.end(); } });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  try {
    for (const path of ['/api/banking/health', '/api/wealth/health', '/api/research/health', '/api/vulnerability/health', '/api/vulnerability/health?app=cyber-ai-foundry', '/api/interbank/sources/server', '/api/studio/recordings/sar', '/api/studio/examples/fraud/scenarios']) assert.equal((await fetch(base + path)).status, 403, path);
    assert.equal((await fetch(base + '/api/studio/status?app=fsi')).status, 403);
    const empty = await fetch(base + '/api/studio/status?app=healthcare').then(response => response.json());
    assert.deepEqual(empty.services.map(service => service.id), ['intake']); assert.deepEqual(empty.interbank.runs, []); assert.deepEqual(empty.readiness.map(item => item.id), ['patient-access']);
    for (const action of ['start', 'stop', 'build', 'apply', 'prepare', 'controls']) assert.equal((await fetch(base + '/api/studio/services?app=healthcare', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ action, ids: ['sar'] }) })).status, 403, action);
    assert.equal((await fetch(base + '/api/studio/settings?app=healthcare', { method: 'PUT', headers: { 'content-type': 'application/json' }, body: '{"set":{}}' })).status, 403);
  } finally {
    if (previous === undefined) delete process.env.STUDIO_ENABLED_APPS; else process.env.STUDIO_ENABLED_APPS = previous;
    await new Promise(resolve => server.close(resolve));
  }
});

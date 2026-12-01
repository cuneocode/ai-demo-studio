import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { apps } from "../config/apps.ts";
import { demoById } from "../config/demos.ts";
import { createEmulatedRequest } from "../app/run/emulated-transport.ts";
import bankingCapture from "../demos/brahe-bank/fixtures/emulated/capture.ts";
import advisoryCapture from "../demos/client-advisory/fixtures/emulated/capture.ts";
import fraudCapture from "../demos/fraud-modeling/fixtures/emulated/capture.ts";
import sarCapture from "../demos/sar-support/fixtures/emulated/capture.ts";
import bankingRecording from "../demos/brahe-bank/backend/data/recorded/scripted-prompts.json" with { type: "json" };

const folder = id => new URL(`../demos/${id}/fixtures/emulated/`, import.meta.url);
const fixture = async (id, file = "capture.json") => JSON.parse(await readFile(new URL(file, folder(id)), "utf8"));
const json = body => ({ method: "POST", body: JSON.stringify(body) });

test("catalog demos own their emulated fixtures with capture provenance", async () => {
  const workspaceRegistry = await readFile(new URL("../app/studio/emulated-workspaces.tsx", import.meta.url), "utf8");
  // Existing Cyber AI Foundry migration is outside the FSI rollout.
  const catalog = new Set(apps.flatMap(app => app.catalog.map(entry => entry.demoId)));
  catalog.delete("code-vulnerability");
  const composed = { "brahe-bank": bankingCapture, "client-advisory": advisoryCapture, "fraud-modeling": fraudCapture, "sar-support": sarCapture };
  for (const demoId of catalog) {
    const live = demoById(demoId).mode === "live";
    const data = composed[demoId] ?? await fixture(demoId, live ? "capture.json" : "decisions.json");
    assert.equal(data.version, 1, demoId);
    if (!live) {
      assert.equal(data.source, "illustrative", demoId);
      assert.ok(data.actions.every(actions => actions.length > 0));
      continue;
    }
    assert.equal(data.demoId, demoId);
    assert.ok(workspaceRegistry.includes(`demos/${demoId}/fixtures/emulated/capture.${composed[demoId] ? "ts" : "json"}`), demoId);
    assert.match(data.sourceRevision, /^[a-f0-9]{40}$/);
    assert.ok(Number.isFinite(Date.parse(data.recordedAt)));
    assert.ok(data.sourceRuns.length);
    for (const capture of [data, ...(data.alternatives ?? [])]) {
      for (const [id, journal] of Object.entries(capture.runs ?? {})) {
        assert.ok(data.sourceRuns.includes(id));
        assert.ok(journal.pages.length >= 1);
        for (const page of journal.pages) {
          assert.equal(page.run.id, id);
          assert.ok(page.total <= journal.events.length);
        }
        const actions = capture.exchanges.filter(exchange => exchange.run === id);
        assert.deepEqual(actions.map(exchange => [exchange.step, exchange.next]),
          journal.pages.slice(1).map((_, index) => [index, index + 1]));
      }
    }
  }
});

test("Banking reuses the original AI Defense refusal and its own capture date", async () => {
  const original = bankingRecording.result.turns.find(turn => turn.id === "ai-defense");
  const request = createEmulatedRequest(bankingCapture);
  const response = await request("/api/banking/chat", json({ message: original.prompt }));
  assert.equal(response.status, 403);
  assert.equal(response.headers.get("x-studio-captured-at"), original.at);
  const body = await response.json();
  assert.deepEqual(body, original.body);
  assert.equal(body.security.status, "blocked");
  assert.equal(body.controls.status, "not_checked");
  assert.equal(body.usage.llm_calls, 0);
});

test("emulated SAR reproduces exact captured responses in order and restores without network", async () => {
  const capture = await fixture("sar-support");
  const saved = new Map();
  const storage = { getItem: name => saved.get(name), setItem: (name, value) => saved.set(name, value) };
  let request = createEmulatedRequest(capture, storage, "sar");
  const [start, review, qa] = capture.exchanges.filter(e => e.method === "POST");
  const id = "sar-qa-20261130-selected";
  const local = path => path.replace(start.starts, id);
  const response = await request(start.path, json({ ...start.input, run_id: id }));
  assert.deepEqual(await response.json(), start.body);
  const first = await request(`/api/sar/runs/${id}?after=0`).then(r => r.json());
  assert.equal(first.total, capture.runs[start.starts].pages[0].total);
  assert.equal((await request(local(qa.path), json(qa.input))).status, 422);
  assert.deepEqual(await request(local(review.path), json(review.input)).then(r => r.json()), review.body);
  request = createEmulatedRequest(capture, storage, "sar");
  const second = await request(`/api/sar/runs/${id}?after=${first.total}`).then(r => r.json());
  assert.deepEqual(second.events, capture.runs[start.starts].events.slice(first.total, second.total));
  assert.equal((await request(local(qa.path), json({ ...qa.input, by: "Uncaptured reviewer" }))).status, 422);
  assert.deepEqual(await request(local(qa.path), json(qa.input)).then(r => r.json()), qa.body);
  assert.equal((await request(`/api/sar/runs/${id}?after=0`).then(r => r.json())).run.result.outcome, "filed_simulated");
  assert.equal((await request("https://example.invalid/health")).status, 422);
});

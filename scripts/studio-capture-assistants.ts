/** Explicitly publish the selected real dev-UI runs. No authored answer fallback. */
import { readFileSync, writeFileSync, readdirSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { assistantProfiles } from "../app/assistants/profiles.ts";
import type { EmulatedCapture } from "../app/run/emulated-transport.ts";
import type { ConstituentRun, Guidance } from "../app/assistants/types.ts";
import type { RunPage } from "../app/run/events.ts";

type Exchange = { path: string; method: string; status: number; input?: Record<string, unknown>; body: Record<string, unknown>; order: number };
type Page = RunPage<ConstituentRun>;
const revision = execFileSync("git", ["rev-parse", "HEAD"], { encoding: "utf8" }).trim();
const selectedIds = process.argv.slice(2);
if (selectedIds.some(id => !assistantProfiles.some(profile => profile.id === id))) throw new Error("Unknown assistant selection.");
for (const profile of assistantProfiles.filter(profile => !selectedIds.length || selectedIds.includes(profile.id))) {
  const selection = JSON.parse(readFileSync(`artifacts/explorer/assistant-live-selections/${profile.id}.json`, "utf8"));
  if (selection.demoId !== profile.id) throw new Error("Selection belongs to another demo.");
  const exchanges: Exchange[] = selection.exchanges.sort((a: Exchange, b: Exchange) => a.order - b.order);
  const fixturePath = `demos/${profile.id}/fixtures/guidance.json`;
  const guidance: Guidance = JSON.parse(readFileSync(fixturePath, "utf8"));
  const prefix = profile.apiPrefix;
  const find = (path: string, method: string) => exchanges.find(item => item.path === prefix + path && item.method === method && item.status < 300);
  const publicGuidance = find("/guidance", "GET");
  if (!publicGuidance || JSON.stringify(publicGuidance.body) !== JSON.stringify(guidance)) throw new Error("Live guidance differs from the reviewed fixture.");
  const captured: EmulatedCapture & { sourceFiles: Record<string, string> } = {
    version: 1, demoId: profile.id, recordedAt: selection.recordedAt, sourceRevision: revision,
    sourceRuns: [], instructions: "Choose a captured service question or security test, inspect its original verdicts and trace evidence, and review a confirmed local staff receipt.",
    sourceFiles: {}, exchanges: [{ path: publicGuidance.path, status: publicGuidance.status, body: publicGuidance.body }], runs: {},
  };
  const sourceFiles = [`scripts/studio-capture-assistants.ts`, fixturePath, ...readdirSync(`demos/${profile.id}/backend`).filter(file => file.endsWith(".py")).map(file => `demos/${profile.id}/backend/${file}`)];
  if (profile.id !== "constituent-services") sourceFiles.push(...readdirSync("services/assistants").filter(file => file.endsWith(".py")).map(file => `services/assistants/${file}`));
  for (const file of sourceFiles.sort()) captured.sourceFiles[file] = createHash("sha256").update(readFileSync(file)).digest("hex");
  const session = find("/sessions", "POST");
  if (!session) throw new Error("A real UI conversation is required.");
  captured.exchanges.push({ path: session.path, method: "POST", input: {}, status: session.status, body: session.body });
  for (const scenario of guidance.scenarios) {
    const opened = exchanges.find(item => item.path === prefix + "/runs" && item.method === "POST" && item.status === 202 && item.input?.question === scenario.question && item.input?.scenario === scenario.id);
    if (!opened) throw new Error(`Missing UI scenario ${profile.id}/${scenario.id}.`);
    const runId = String(opened.body.run_id);
    const pages = exchanges.filter(item => item.path === prefix + "/runs/" + runId && item.method === "GET" && item.status === 200).map(item => item.body as unknown as Page).filter(page => page.run.status !== "running");
    const first = pages.find(page => !page.run.result?.case);
    if (!first || first.events.length !== first.total) throw new Error("Complete original run evidence is required.");
    const result = first.run.result!;
    if (result.telemetry?.status !== "recorded" || !result.telemetry.trace_id || result.security?.mode !== "enforce") throw new Error("Actual enforced inspection and acknowledged trace delivery are required.");
    const expectedBlock = scenario.id === "ai-defense" ? "ai-defense" : scenario.id === "agent-controls" ? "agent-control" : null;
    const states = [{ run: first.run, total: first.total }];
    let final = first;
    if (expectedBlock) {
      if (first.run.status !== "blocked" || result.blocked_by !== expectedBlock || result.answer) throw new Error("Required live integration block was not observed.");
      if (expectedBlock === "agent-control" && !result.controls?.checks.some(check => check.status === "blocked" && check.execution_id)) throw new Error("Missing real hosted denial.");
    } else {
      if (first.run.status !== "completed" || !result.citations?.length || result.controls?.status !== "allowed" || result.controls.checks.length !== 3 || result.controls.checks.some(check => !check.execution_id)) throw new Error("A cited answer with all three hosted checks is required.");
      for (const citation of result.citations) if (!guidance.sources.some(source => source.id === citation.source_id && source.text.includes(citation.quote))) throw new Error("Citation failed exact-source validation.");
      const handoff = exchanges.find(item => item.path === prefix + "/runs/" + runId + "/handoff" && item.method === "POST" && item.status === 200 && item.input?.confirmed === true);
      final = pages.find(page => page.run.result?.case) ?? first;
      if (!handoff || !final.run.result?.case?.synthetic || final.events.length !== final.total) throw new Error("A confirmed real UI receipt is required.");
      captured.exchanges.push({ path: handoff.path, method: "POST", input: handoff.input, status: handoff.status, body: handoff.body, run: runId, step: 0, next: 1 });
      states.push({ run: final.run, total: final.total });
    }
    captured.exchanges.push({ path: opened.path, method: "POST", input: { question: scenario.question }, status: opened.status, body: opened.body, starts: runId });
    captured.runs![runId] = { events: final.events, pages: states };
    captured.sourceRuns.push(runId);
  }
  const target = `demos/${profile.id}/fixtures/emulated/capture.json`;
  writeFileSync(target, JSON.stringify(captured, null, 2) + "\n");
  console.log(`${profile.id}: published ${captured.sourceRuns.length} selected dev-UI runs`);
}

import { expect, test, type Page } from "@playwright/test";
import { readFileSync } from "node:fs";
import { appStorageKey } from "../app/studio/storage";

const path = "/apps/public-sector/demos/constituent-services";
const guidance = JSON.parse(readFileSync("demos/constituent-services/fixtures/guidance.json", "utf8"));
const latestAnswer = (page: Page) => page.getByRole("article", { name: "DMV assistant answer", exact: true }).last();

async function reviewAndConfirm(page: Page) {
  await latestAnswer(page).getByRole("button", { name: "Ask staff to review", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Check your request before sending" })).toBeFocused();
  const confirm = page.getByRole("button", { name: "Confirm staff request", exact: true });
  await expect(confirm).toBeDisabled();
  await page.getByRole("checkbox", { name: "I confirm creating a synthetic local staff case." }).check();
  await confirm.click();
  await expect(page.getByRole("heading", { name: "Your staff request is recorded" })).toBeVisible();
  await expect(page.locator(".assistant-case-reference")).toContainText("DMV-");
}

test("Emulated conversation, sources, review and receipts work without live APIs", async ({ page }) => {
  const errors: string[] = [];
  const live: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", request => { if (/\/api\/(constituent|studio\/(models|services))/.test(request.url())) live.push(request.url()); });
  await page.route("**/api/constituent/**", route => route.abort());
  await page.route("**/api/studio/models**", route => route.abort());
  await page.route("**/api/studio/services**", route => route.abort());
  await page.goto(path);
  await expect(page.getByRole("switch", { name: "Emulated mode", exact: true })).toHaveAttribute("aria-checked", "true");
  await expect(page.getByRole("heading", { name: "How can we help?" })).toBeVisible();
  await expect(page.locator(".assistant-handoff")).toHaveCount(0);
  await page.getByRole("button", { name: "Ask captured question", exact: true }).click();
  await expect(latestAnswer(page).getByRole("heading", { name: "Document checklist" })).toBeVisible();
  await expect(page.locator(".assistant-checklist li")).toHaveCount(4);
  await latestAnswer(page).locator(".assistant-sources > summary").click();
  await latestAnswer(page).locator(".assistant-source > summary").first().click();
  await expect(latestAnswer(page).locator(".assistant-source blockquote").first()).toBeVisible();
  await expect(page.getByRole("article", { name: "Your question", exact: true })).toContainText(guidance.scenarios[0].question);
  await reviewAndConfirm(page);
  await expect(page.locator(".run-stats:visible")).toHaveAttribute("data-runs", "1");
  await page.getByRole("tab", { name: "Architecture", exact: true }).click();
  await expect(page.locator("iframe[title*='architecture canvas']")).toBeVisible();
  await page.getByRole("tab", { name: "Capacity planning", exact: true }).click();
  await page.getByRole("tab", { name: "Use case demo", exact: true }).click();
  await page.reload();
  await expect(page.getByRole("heading", { name: "Your staff request is recorded" })).toBeVisible();
  await expect(page.locator(".run-stats:visible")).toHaveAttribute("data-runs", "1");
  await page.getByRole("button", { name: "Return to conversation", exact: true }).click();
  for (const scenario of ["address-review", "registration-transfer"]) {
    await page.getByRole("combobox", { name: "Captured question", exact: true }).selectOption(scenario);
    await page.getByRole("button", { name: "Ask captured question", exact: true }).click();
    if (scenario === "address-review") await expect(latestAnswer(page)).toContainText("Staff review is needed");
    await reviewAndConfirm(page);
    await page.getByRole("button", { name: "Return to conversation", exact: true }).click();
  }
  await expect(page.getByRole("article", { name: "DMV assistant answer", exact: true })).toHaveCount(3);
  await expect(page.locator(".run-stats:visible")).toHaveAttribute("data-runs", "3");
  expect(live).toEqual([]);
  expect(errors).toEqual([]);
});

test("handoff review survives refresh and return without creating a case", async ({ page }) => {
  const mutations: string[] = [];
  page.on("request", request => { if (request.method() === "POST" && request.url().includes("/handoff")) mutations.push(request.url()); });
  await page.goto(path);
  await page.getByRole("button", { name: "Ask captured question", exact: true }).click();
  await latestAnswer(page).getByRole("button", { name: "Ask staff to review", exact: true }).click();
  const reason = await page.getByLabel("Reason for review").inputValue();
  await page.getByRole("checkbox", { name: "I confirm creating a synthetic local staff case." }).check();
  await page.getByRole("button", { name: "Back to conversation", exact: true }).click();
  await expect(latestAnswer(page).getByRole("button", { name: "Ask staff to review", exact: true })).toBeFocused();
  await page.reload();
  await latestAnswer(page).getByRole("button", { name: "Ask staff to review", exact: true }).click();
  await expect(page.getByLabel("Reason for review")).toHaveValue(reason);
  await expect(page.getByRole("checkbox", { name: "I confirm creating a synthetic local staff case." })).toBeChecked();
  await page.reload();
  await expect(page.getByRole("heading", { name: "Check your request before sending" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Your staff request is recorded" })).toHaveCount(0);
  expect(mutations).toEqual([]);
});

test("earlier answers retain their sources and can be handed off after another turn", async ({ page }) => {
  await page.goto(path);
  await page.getByRole("button", { name: "Ask captured question", exact: true }).click();
  const firstAnswer = page.getByRole("article", { name: "DMV assistant answer", exact: true }).first();
  const original = await firstAnswer.locator(".assistant-answer-copy").textContent();
  await page.getByRole("combobox", { name: "Captured question", exact: true }).selectOption("address-review");
  await page.getByRole("button", { name: "Ask captured question", exact: true }).click();
  await expect(page.getByRole("article", { name: "DMV assistant answer", exact: true })).toHaveCount(2);
  await firstAnswer.getByRole("button", { name: "Ask staff to review", exact: true }).click();
  await page.getByRole("checkbox", { name: "I confirm creating a synthetic local staff case." }).check();
  await page.getByRole("button", { name: "Confirm staff request", exact: true }).click();
  await page.getByRole("button", { name: "Return to conversation", exact: true }).click();
  await expect(firstAnswer.locator(".assistant-answer-copy")).toHaveText(original!);
  await expect(firstAnswer.getByRole("button", { name: /View staff request DMV-/ })).toBeVisible();
  await expect(latestAnswer(page)).toContainText("Staff review is needed");
  await expect(page.locator(".run-stats:visible")).toHaveAttribute("data-runs", "2");
  await page.reload();
  await expect(page.getByRole("article", { name: "DMV assistant answer", exact: true })).toHaveCount(2);
});

test("stopped Live reconnects and preserves the independent Emulated conversation", async ({ page }) => {
  let liveReady = false;
  await page.route("**/api/constituent/**", route => {
    if (!liveReady) return route.abort();
    const url = new URL(route.request().url()).pathname;
    return route.fulfill({ json: url.endsWith("/guidance") ? guidance : url.endsWith("/health") ? { ready: true } : { cases: [] } });
  });
  await page.goto(path);
  await page.getByRole("button", { name: "Ask captured question", exact: true }).click();
  const answer = await latestAnswer(page).locator(".assistant-answer-copy").textContent();
  await page.getByRole("switch", { name: "Emulated mode", exact: true }).click();
  await expect(page.locator(".assistant-error:visible")).toContainText("Live service unavailable");
  await expect(page.getByRole("button", { name: "Ask live", exact: true })).toBeDisabled();
  liveReady = true;
  await page.getByRole("button", { name: "Reconnect live service", exact: true }).click();
  await page.getByRole("combobox", { name: "Example question", exact: true }).selectOption("license-renewal");
  await expect(page.getByRole("button", { name: "Ask live", exact: true })).toBeEnabled();
  await page.getByRole("switch", { name: "Emulated mode", exact: true }).click();
  await expect(latestAnswer(page).locator(".assistant-answer-copy")).toHaveText(answer!);
  await expect(page.locator(".run-stats:visible")).toHaveAttribute("data-runs", "1");
});

test("live provider conversation and confirmed handoff retain their measured evidence", async ({ page }) => {
  test.skip(process.env.STUDIO_VERIFY_LIVE !== "1", "Explicit live verification requires configured integrations.");
  test.setTimeout(240_000);
  await page.goto(path + "?mode=live");
  await page.getByRole("combobox", { name: "Example question", exact: true }).selectOption("license-renewal");
  await expect(page.getByRole("button", { name: "Ask live", exact: true })).toBeEnabled({ timeout: 30_000 });
  await page.getByRole("button", { name: "Ask live", exact: true }).click();
  await expect(latestAnswer(page).getByRole("heading", { name: "Document checklist" })).toBeVisible({ timeout: 120_000 });
  await expect(page.locator(".run-stats:visible")).toContainText("recorded");
  await expect(page.locator(".run-stats:visible")).toContainText("Allowed");
  await latestAnswer(page).locator(".assistant-checks > summary").click();
  await expect(latestAnswer(page)).toContainText("DMV service scope: allowed");
  await expect(latestAnswer(page)).toContainText("Evidence grounding: allowed");
  await expect(latestAnswer(page)).toContainText("No issuance claims: allowed");
  await expect(latestAnswer(page)).toContainText("Trace delivery: recorded");
  await reviewAndConfirm(page);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Your staff request is recorded" })).toBeVisible();
  await expect(page.locator(".run-stats:visible")).toHaveAttribute("data-runs", "1");
  await page.getByRole("button", { name: "Return to conversation", exact: true }).click();
  await page.getByLabel("Question", { exact: true }).fill("What if I am staying with a friend in Redwood and have no proof of address in my name?");
  await page.getByRole("button", { name: "Ask live", exact: true }).click();
  await expect(page.getByRole("article", { name: "DMV assistant answer", exact: true })).toHaveCount(2, { timeout: 120_000 });
  await expect(latestAnswer(page)).toContainText("Staff review is needed");
  await expect(page.locator(".run-stats:visible")).toHaveAttribute("data-runs", "2");

});

test("blocked and cancelled turns preserve the conversation and recover after refresh", async ({ page }) => {
  const sessionId = "1c28b1e4-4d31-4e1c-bb36-b72147938328";
  let cancelled = false;
  let current: { id: string; status: string; started_at: string; result?: unknown };
  await page.route("**/api/constituent/**", route => {
    const url = new URL(route.request().url()).pathname;
    if (url.endsWith("/guidance")) return route.fulfill({ json: guidance });
    if (url.endsWith("/health")) return route.fulfill({ json: { ready: true } });
    if (url.endsWith("/cases")) return route.fulfill({ json: { cases: [] } });
    if (url.includes("/sessions")) return route.fulfill({ json: { id: sessionId, messages: [], active_run: null } });
    if (url.endsWith("/runs") && route.request().method() === "POST") {
      const input = route.request().postDataJSON();
      current = { id: input.question.includes("cancel") ? "constituent-cancelled-test" : "constituent-blocked-test", status: "running", started_at: new Date().toISOString() };
      return route.fulfill({ status: 202, json: { run_id: current.id, run: current } });
    }
    if (url.endsWith("/cancel")) { cancelled = true; return route.fulfill({ json: { status: "cancellation_requested" } }); }
    const blocking = current.id.includes("blocked");
    const terminal = blocking || cancelled;
    return route.fulfill({ json: { run: { ...current, status: terminal ? blocking ? "blocked" : "cancelled" : "running", result: terminal ? { error: blocking ? "AI Defense blocked this test operation." : "The operation was cancelled.", outcome: blocking ? "blocked" : "cancelled", usage: { llm_calls: 0, input_tokens: null, output_tokens: null }, served_by: { provider: "test", label: "Test model", model: "test" } } : undefined }, events: [], total: 0 } });
  });
  await page.goto(path + "?mode=live");
  await page.getByLabel("Question", { exact: true }).fill("A question for the blocked-state test");
  await page.getByRole("button", { name: "Ask live", exact: true }).click();
  await expect(page.getByRole("heading", { name: "AI Defense blocked the request" })).toBeVisible();
  await expect(latestAnswer(page).locator(".assistant-turn-provenance")).toContainText("stopped before inference");
  await expect(page.getByRole("article", { name: "Your question", exact: true })).toContainText("A question for the blocked-state test");
  await page.getByLabel("Question", { exact: true }).fill("A question I want to cancel");
  await page.getByRole("button", { name: "Ask live", exact: true }).click();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Question cancelled" })).toBeVisible();
  await expect(page.getByRole("article", { name: "Your question", exact: true }).last()).toContainText("A question I want to cancel");
  await page.reload();
  await expect(page.getByRole("heading", { name: "Question cancelled" })).toBeVisible();
  await expect(page.getByRole("article", { name: "Your question", exact: true }).last()).toContainText("A question I want to cancel");
  await expect(page.locator(".run-stats:visible")).toHaveAttribute("data-runs", "2");
  await expect(page.getByLabel("Question", { exact: true })).toBeEnabled();
});

for (const width of [1440, 390]) {
  test(`reference interface states are readable in both themes at ${width}px`, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 1000 });
    await page.goto(path);
    for (const theme of ["light", "dark"]) {
      const toggle = page.getByRole("button", { name: `Switch to ${theme} theme`, exact: true });
      if (await toggle.count()) await toggle.click();
      if (theme === "light") await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
      else await expect(page.getByRole("button", { name: "Switch to light theme", exact: true })).toBeVisible();
      await page.getByRole("button", { name: "New conversation", exact: true }).click();
      await page.locator(".assistant-chat").screenshot({ path: info.outputPath(`conversation-start-${theme}.png`), style: ".topbar { visibility: hidden !important; }" });
      await page.getByRole("button", { name: "Ask captured question", exact: true }).click();
      await latestAnswer(page).locator(".assistant-sources > summary").click();
      await latestAnswer(page).locator(".assistant-source > summary").first().click();
      await expect(latestAnswer(page).locator(".assistant-source blockquote").first()).toBeInViewport({ ratio: 1 });
      await page.locator(".assistant-chat").screenshot({ path: info.outputPath(`cited-answer-${theme}.png`), style: ".topbar { visibility: hidden !important; }" });
      await latestAnswer(page).getByRole("button", { name: "Ask staff to review", exact: true }).click();
      await page.locator(".assistant-chat").screenshot({ path: info.outputPath(`handoff-review-${theme}.png`), style: ".topbar { visibility: hidden !important; }" });
      await page.getByRole("checkbox", { name: "I confirm creating a synthetic local staff case." }).check();
      await page.getByRole("button", { name: "Confirm staff request", exact: true }).click();
      await expect(page.getByRole("heading", { name: "Your staff request is recorded" })).toBeVisible();
      await page.locator(".assistant-chat").screenshot({ path: info.outputPath(`handoff-receipt-${theme}.png`), style: ".topbar { visibility: hidden !important; }" });
      const size = await page.evaluate(() => ({ viewport: innerWidth, width: document.documentElement.scrollWidth }));
      expect(size.width).toBeLessThanOrEqual(size.viewport + 1);
    }
  });
}


test("recorded AI Defense and hosted scope denials retain response evidence across refresh", async ({ page }) => {
  await page.route("**/api/constituent/**", route => route.abort());
  await page.goto(path);
  for (const [scenario, heading] of [["ai-defense", "AI Defense blocked the request"], ["agent-controls", "Service scope control blocked the request"]]) {
    await page.getByRole("combobox", { name: "Captured question", exact: true }).selectOption(scenario);
    await page.getByRole("button", { name: "Ask captured question", exact: true }).click();
    await expect(latestAnswer(page).getByRole("heading", { name: heading })).toBeVisible();
    await latestAnswer(page).locator(".assistant-checks > summary").click();
    await expect(latestAnswer(page)).toContainText("Original trace delivery: recorded");
    if (scenario === "agent-controls") await expect(page.locator(".rt-line").filter({ hasText: "DMV service scope" }).locator(".rt-tag")).toHaveText("AGENT CONTROL");
    if (scenario === "agent-controls") {
      await expect(latestAnswer(page)).toContainText("DMV service scope: blocked");
      await expect(latestAnswer(page).locator(".assistant-policy")).toContainText("Execution");
    }
    await expect(latestAnswer(page).getByRole("button", { name: "Ask staff to review" })).toHaveCount(0);
  }
  await page.reload();
  await expect(page.getByRole("article", { name: "DMV assistant answer", exact: true })).toHaveCount(2);
  await expect(page.getByRole("heading", { name: "AI Defense blocked the request" })).toBeAttached();
  await expect(page.getByRole("heading", { name: "Service scope control blocked the request" })).toBeVisible();
  await expect(page.locator(".run-stats:visible")).toHaveAttribute("data-runs", "2");
});


test("DMV guidance starts a fresh conversation and archives the former resident-service session", async ({ page }) => {
  const storageKey = appStorageKey("public-sector", "conversation:live", "constituent-services");
  const old = { session: { id: "legacy-resident-session", messages: [{ role: "user", content: "Earlier utility assistance question", run_id: "legacy-run" }], active_run: null }, page: null, cases: [], question: "Old draft", scenario: "utility-checklist" };
  await page.addInitScript(({ storageKey, old }) => sessionStorage.setItem(storageKey, JSON.stringify(old)), { storageKey, old });
  const sessionReads: string[] = [];
  await page.route("**/api/constituent/**", route => {
    const url = new URL(route.request().url()).pathname;
    if (url.includes("/sessions/")) sessionReads.push(url);
    return route.fulfill({ json: url.endsWith("/guidance") ? guidance : url.endsWith("/health") ? { ready: true } : { cases: [] } });
  });
  await page.goto(path + "?mode=live");
  await expect(page.getByRole("heading", { name: "How can we help?" })).toBeVisible();
  await expect(page.getByLabel("Question", { exact: true })).toHaveValue("");
  expect(sessionReads).toEqual([]);
  expect(await page.evaluate(key => JSON.parse(sessionStorage.getItem(`${key}:archive:legacy`)! ).session.id, storageKey)).toBe(old.session.id);
});

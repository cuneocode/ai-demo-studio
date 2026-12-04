import { expect, test, type Page } from "@playwright/test";
import { readFileSync, mkdirSync, writeFileSync } from "node:fs";
import { runtimeForUseCase } from "../config/use-cases";
import { assistantProfiles } from "../app/assistants/profiles";

const answer = (page: Page) => page.locator(".assistant-answer").last();
for (const profile of assistantProfiles) {
  const path = `/apps/${profile.appId}/demos/${profile.id}`;
  const guidance = JSON.parse(readFileSync(`demos/${profile.id}/fixtures/guidance.json`, "utf8"));
  test(`${profile.id}: all captured questions, controls, confirmed receipt and restoration in dev UI`, async ({ page }) => {
    const live: string[] = [];
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("request", request => { if (request.url().includes(profile.apiPrefix + "/")) live.push(request.url()); });
    await page.route(`**${profile.apiPrefix}/**`, route => route.abort());
    await page.goto(path);
    await expect(page.getByRole("switch", { name: "Emulated mode", exact: true })).toHaveAttribute("aria-checked", "true");
    await expect(page.getByRole("heading", { name: profile.agency, exact: true })).toBeVisible();
    for (const scenario of guidance.scenarios) {
      await page.getByRole("combobox", { name: "Captured question", exact: true }).selectOption(scenario.id);
      await page.getByRole("button", { name: "Ask captured question", exact: true }).click();
      const turn = answer(page);
      await turn.locator(".assistant-checks > summary").click();
      await expect(turn).toContainText("Original trace delivery: recorded");
      if (scenario.id === "ai-defense" || scenario.id === "agent-controls") {
        await expect(turn.locator(".assistant-run-error")).toBeVisible();
        await expect(turn.getByRole("button", { name: "Ask staff to review", exact: true })).toHaveCount(0);
        await expect(turn).toContainText(scenario.id === "ai-defense" ? "AI Defense blocked" : "Service scope control blocked");
        if (scenario.id === "agent-controls") await expect(turn).toContainText(`${profile.scopeLabel}: blocked`);
      } else {
        await expect(turn.locator(".assistant-answer-copy")).toBeVisible();
        await expect(turn).toContainText(`${profile.scopeLabel}: allowed`);
        await expect(turn).toContainText("Evidence grounding: allowed");
        await turn.locator(".assistant-sources > summary").click();
        await turn.locator(".assistant-source > summary").first().click();
        await expect(turn.locator("blockquote").first()).toBeVisible();
        if (scenario === guidance.scenarios[0]) {
          await turn.getByRole("button", { name: "Ask staff to review", exact: true }).click();
          await expect(page.getByRole("button", { name: "Confirm staff request", exact: true })).toBeDisabled();
          await page.getByRole("checkbox", { name: "I confirm creating a synthetic local staff case." }).check();
          await page.getByRole("button", { name: "Confirm staff request", exact: true }).click();
          await expect(page.getByRole("heading", { name: "Your staff request is recorded", exact: true })).toBeVisible();
          await page.reload();
          await expect(page.getByRole("heading", { name: "Your staff request is recorded", exact: true })).toBeVisible();
          await page.getByRole("button", { name: "Return to conversation", exact: true }).click();
        }
      }
    }
    await page.getByRole("tab", { name: "Architecture", exact: true }).click();
    await expect(page.locator("iframe[title*='architecture canvas']")).toBeVisible();
    await page.getByRole("tab", { name: "Capacity planning", exact: true }).click();
    await expect(page.locator("ai-infrastructure-planner")).toHaveCount(1);
    await page.getByRole("tab", { name: "Use case demo", exact: true }).click();
    await page.reload();
    await expect(page.locator(".assistant-answer")).toHaveCount(5);
    await expect(page.locator(".run-stats")).toHaveAttribute("data-runs", "5");
    expect(live).toEqual([]);
    expect(errors).toEqual([]);
  });

  test(`${profile.id}: actual live scenarios, hosted controls and Splunk delivery in dev UI`, async ({ page }, info) => {
    test.skip(process.env.STUDIO_VERIFY_LIVE !== "1", "Opt-in actual configured integrations.");
    test.setTimeout(300_000);
    const exchanges: unknown[] = [];
    const pending: Promise<void>[] = [];
    let order = 0;
    page.on("response", response => {
      const url = new URL(response.url());
      if (!url.pathname.startsWith(profile.apiPrefix + "/")) return;
      const position = order++;
      pending.push((async () => {
        const request = response.request();
        const body = await response.json();
        exchanges.push({ path: url.pathname, method: request.method(), status: response.status(), input: request.method() === "POST" ? request.postDataJSON() : undefined, body, order: position });
      })().catch(() => {}));
    });
    await page.goto(path + "?mode=live");
    for (const scenario of guidance.scenarios) {
      await page.getByRole("button", { name: "New conversation", exact: true }).click();
      await page.getByRole("combobox", { name: "Example question", exact: true }).selectOption(scenario.id);
      await expect(page.getByRole("button", { name: "Ask live", exact: true })).toBeEnabled({ timeout: 30_000 });
      await page.getByRole("button", { name: "Ask live", exact: true }).click();
      await expect(answer(page)).toBeVisible({ timeout: 120_000 });
      await answer(page).locator(".assistant-checks > summary").click();
      await expect(answer(page)).toContainText("Trace delivery: recorded");
      if (scenario.id === "ai-defense" || scenario.id === "agent-controls") {
        await expect(answer(page).locator(".assistant-run-error")).toBeVisible();
        await expect(answer(page)).toContainText(scenario.id === "ai-defense" ? "AI Defense blocked" : "Service scope control blocked");
        if (scenario.id === "ai-defense") await expect(answer(page).locator(".assistant-turn-provenance")).toContainText("stopped before inference");
        else await expect(answer(page)).toContainText(`${profile.scopeLabel}: blocked`);
      } else {
        await expect(answer(page).locator(".assistant-answer-copy")).toBeVisible();
        await expect(answer(page)).toContainText(`${profile.scopeLabel}: allowed`);
        await expect(answer(page)).toContainText("Evidence grounding: allowed");
        await expect(answer(page).locator(".assistant-policy")).toHaveCount(3);
        await page.locator(".assistant-chat").screenshot({ path: info.outputPath(`${scenario.id}-live-answer.png`) });
        await answer(page).getByRole("button", { name: "Ask staff to review", exact: true }).click();
        await page.locator(".assistant-chat").screenshot({ path: info.outputPath(`${scenario.id}-review.png`) });
        await page.getByRole("checkbox", { name: "I confirm creating a synthetic local staff case." }).check();
        await page.getByRole("button", { name: "Confirm staff request", exact: true }).click();
        await expect(page.getByRole("heading", { name: "Your staff request is recorded", exact: true })).toBeVisible();
        await page.locator(".assistant-chat").screenshot({ path: info.outputPath(`${scenario.id}-receipt.png`) });
        await page.getByRole("button", { name: "Return to conversation", exact: true }).click();
      }
    }
    await page.getByRole("tab", { name: "Architecture", exact: true }).click();
    await page.getByRole("tab", { name: "Use case demo", exact: true }).click();
    await page.reload();
    await expect(page.locator(".run-stats")).toHaveAttribute("data-runs", "5");
    await expect(answer(page).locator(".assistant-run-error")).toBeVisible();
    await Promise.all(pending);
    mkdirSync("artifacts/explorer/assistant-live-selections", { recursive: true });
    writeFileSync(`artifacts/explorer/assistant-live-selections/${profile.id}.json`, JSON.stringify({ demoId: profile.id, recordedAt: new Date().toISOString(), exchanges }, null, 2));
  });
  test(`${profile.id}: Settings exposes requirements without starting the stack`, async ({ page }) => {
    const runtime = runtimeForUseCase(profile.id)!;
    const mutations: string[] = [];
    page.on("request", request => { if (request.url().includes("/api/studio/services") && request.method() !== "GET") mutations.push(request.url()); });
    await page.route(/\/api\/studio\/services(?:\?.*)?$/, route => route.fulfill({ json: { docker: { ready: true }, services: [{ id: runtime.id, label: runtime.label, port: runtime.port, up: false, ready: false, managed: false, state: "stopped", requirements: runtime.requirements }], packages: [] } }));
    await page.goto(`/apps/${profile.appId}/settings#st-services`);
    const disclosure = page.locator(".st-service-requirements summary");
    await expect(disclosure).toBeVisible();
    await disclosure.click();
    await expect(page.locator(".st-service-requirements p")).toContainText("1 CPU");
    await expect(page.locator(".st-service-requirements p")).toContainText("1 GiB");
    await expect(page.locator(".st-service-requirements p")).toContainText("Emulated");
    expect(mutations).toEqual([]);
  });

  for (const width of [1440, 390]) {
    test(`${profile.id}: answer, source review and receipt in both themes at ${width}px`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: 1000 });
      await page.goto(path);
      for (const theme of ["dark", "light"]) {
        if (theme === "light") await page.getByRole("button", { name: "Switch to light theme", exact: true }).click();
        await page.getByRole("button", { name: "New conversation", exact: true }).click();
        await page.getByRole("button", { name: "Ask captured question", exact: true }).click();
        await expect(answer(page).locator(".assistant-answer-copy")).toBeVisible();
        await answer(page).locator(".assistant-sources > summary").click();
        await answer(page).locator(".assistant-source > summary").first().click();
        await answer(page).locator(".assistant-checks > summary").click();
        await expect(answer(page)).toContainText("Original trace delivery: recorded");
        await page.locator(".assistant-chat").screenshot({ path: info.outputPath(`${theme}-${width}-answer.png`) });
        await answer(page).getByRole("button", { name: "Ask staff to review", exact: true }).click();
        await expect(page.getByRole("heading", { name: "Check your request before sending", exact: true })).toBeFocused();
        await page.locator(".assistant-chat").screenshot({ path: info.outputPath(`${theme}-${width}-review.png`) });
        await page.getByRole("checkbox", { name: "I confirm creating a synthetic local staff case." }).check();
        await page.getByRole("button", { name: "Confirm staff request", exact: true }).click();
        await expect(page.getByRole("heading", { name: "Your staff request is recorded", exact: true })).toBeVisible();
        await page.locator(".assistant-chat").screenshot({ path: info.outputPath(`${theme}-${width}-receipt.png`) });
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width + 1);
        await page.getByRole("button", { name: "Return to conversation", exact: true }).click();
      }
    });
  }

}

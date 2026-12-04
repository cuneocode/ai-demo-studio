import { expect, test, type Page } from "@playwright/test";

const captures = [
  { id: "brahe-bank", action: /credit score\? Expected/, result: "550" },
  { id: "company-briefing", action: "Extract briefing", result: "Use this company" },
  { id: "market-research", action: "Analyze", result: "NVDA outlook & recommendation" },
  { id: "fraud-modeling", action: "Triage queue", result: "Escalate to investigations" },
  { id: "sar-support", action: "Investigate", result: "Send report to QA" },
  { id: "client-advisory", action: "Prepare meeting", result: "Submit for supervision" },
  { id: "interbank-a2a", action: "Start investigation", result: "Completed" },
  { id: "kyc-processing", action: "Approve review", result: /the analyst approved the periodic review/ },
  { id: "transaction-llm", action: "Route to operations", result: /operations received the unresolved beneficiary/ },
];

async function openEmulated(page: Page, id: string) {
  await page.goto(`/apps/fsi/demos/${id}?mode=emulated`);
  await expect(page.getByRole("tabpanel", { name: "Use case demo" })).toBeVisible();
}

const platformScreenshots = [
  {
    demo: "brahe-bank",
    observability: { title: "Brahe Bank credit score trace", width: 5098 },
    defense: { title: "Brahe Bank prompt injection block", width: 5090 },
  },
  {
    demo: "interbank-a2a",
    observability: { title: "Interbank TRD-847 settlement trace", width: 5104 },
    defense: { title: "Interbank TRD-847 kickoff block", width: 5100 },
  },
];

for (const { demo, observability, defense } of platformScreenshots) {
  test(`${demo} shows its platform captures in full-screen overlays`, async ({ page }) => {
    await openEmulated(page, demo);
    const stats = page.getByRole("region", { name: "Emulated run stats" });

    for (const [platform, capture, width] of [["Splunk Agent Observability", observability, 1440], ["Cisco AI Defense", defense, 390]] as const) {
      await page.setViewportSize({ width, height: 900 });
      if (width === 390) {
        await page.getByRole("button", { name: "Switch to light theme", exact: true }).click();
        await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
      }
      const card = stats.getByRole("article", { name: `${platform} stats` });
      const disclosure = card.getByText("Captured platform screenshot", { exact: true });
      const open = card.getByRole("button", { name: `${capture.title} Full screen` });
      await expect(disclosure).toBeVisible();
      await expect(open).toBeHidden();
      await disclosure.press("Enter");
      await open.click();

      const overlay = page.getByRole("dialog", { name: capture.title });
      const image = overlay.getByRole("img");
      await expect(overlay).toBeVisible();
      await expect.poll(() => image.evaluate((element: HTMLImageElement) => element.naturalWidth)).toBe(capture.width);
      const actualSize = overlay.getByRole("button", { name: "Actual size" });
      await actualSize.click();
      await expect(actualSize).toHaveAttribute("aria-pressed", "true");
      await expect.poll(() => image.evaluate(element => element.getBoundingClientRect().width)).toBe(capture.width);
      await expect.poll(() => overlay.evaluate(element => element.getBoundingClientRect().right)).toBeLessThan(width);
      await page.keyboard.press("Escape");
      await expect(overlay).toBeHidden();
      await expect(open).toBeFocused();
      await disclosure.press("Enter");
      await expect(open).toBeHidden();
    }

    const mode = page.getByRole("switch", { name: "Emulated mode" });
    if (await mode.isEnabled()) {
      await mode.click();
      const liveStats = page.getByRole("region", { name: "Live run stats" });
      await expect(liveStats).toBeVisible();
      await expect(liveStats.getByText("Captured platform screenshot")).toHaveCount(0);
    }
  });
}

for (const item of captures) {
  test(`${item.id} runs its emulated workflow with local traffic only`, async ({ page, baseURL }) => {
    const origin = new URL(baseURL!).origin;
    const forbidden: string[] = [];
    await page.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin || /^\/api\/(banking|fraud|briefing|research|advisory|sar|interbank|wealth)(\/|$)/.test(url.pathname)) {
        forbidden.push(url.href);
        return route.abort();
      }
      return route.continue();
    });
    await openEmulated(page, item.id);
    const panel = page.getByRole("tabpanel", { name: "Use case demo" });
    await expect(panel.getByRole("link", { name: "Open Cisco AI Defense" })).toHaveAttribute("href", "https://security.cisco.com/aidefense/");
    await panel.getByRole("button", { name: item.action, exact: typeof item.action === "string" }).click();
    await expect(panel.getByText(item.result, { exact: typeof item.result === "string" }).first()).toBeVisible();

    if (item.id === "fraud-modeling") {
      await panel.getByRole("button", { name: item.result, exact: true }).click();
      await expect(panel.getByText("Decided: Escalate to investigations.")).toBeVisible();
      await panel.getByRole("button", { name: /Scenario Clean control/ }).click();
      await panel.getByRole("button", { name: "Triage again" }).click();
      await panel.getByRole("button", { name: /^Mark false positive/ }).click();
      await expect(panel.getByText("Decided: Mark false positive.")).toBeVisible();
    }
    if (item.id === "sar-support") {
      await panel.getByRole("button", { name: item.result, exact: true }).click();
      await panel.getByRole("button", { name: /Switch to QA/ }).click();
      await panel.getByRole("button", { name: "Approve filing" }).click();
      await expect(panel.getByText(/^SIM-BSA-/).first()).toBeVisible();
      await page.reload();
      await expect(panel.getByText(/^SIM-BSA-/).first()).toBeVisible();
      await panel.getByRole("combobox", { name: "Captured run" }).selectOption("return");
      await panel.getByRole("button", { name: "Investigate", exact: true }).click();
      await panel.getByRole("button", { name: "Send report to QA" }).click();
      await panel.getByRole("button", { name: /Switch to QA/ }).click();
      await panel.getByRole("textbox", { name: /Note \(optional/ }).fill("Please verify the cited transaction amounts before filing.");
      await panel.getByRole("button", { name: "Return to investigator" }).click();
      await expect(panel.getByText(/Lena Ortiz · Returned to investigator/).first()).toBeVisible();
    }
    if (item.id === "client-advisory") {
      await panel.getByRole("button", { name: item.result, exact: true }).click();
      await panel.getByRole("button", { name: "Approve and record" }).click();
      await expect(panel.getByText("Supervisor approved the proposed actions. No trades were placed.")).toBeVisible();
      await panel.getByRole("combobox", { name: "Captured run" }).selectOption("reject");
      await panel.getByRole("button", { name: "Prepare meeting", exact: true }).click();
      await panel.getByRole("button", { name: "Submit for supervision" }).click();
      await panel.getByRole("button", { name: "Reject", exact: true }).click();
      await expect(panel.getByText(/Rejected by Morgan Patel/)).toBeVisible();
    }
    if (item.id === "market-research") {
      await panel.getByRole("textbox", { name: "Company ticker" }).fill("KSTL");
      await panel.getByRole("button", { name: "Load company" }).click();
      await expect(panel.getByRole("alert")).toContainText("Research is restricted for this issuer.");
    }
    if (item.id === "interbank-a2a") {
      await panel.getByRole("button", { name: /^Prompt-injection kickoff/ }).click();
      await panel.getByRole("button", { name: "Start investigation", exact: true }).click();
      await expect(panel.getByText("Blocked at Bank A's gateway", { exact: true })).toBeVisible();
    }
    expect(forbidden).toEqual([]);
  });
}

test("preview defaults to Emulated and retains a result across Architecture", async ({ page }) => {
  const status = await page.request.get("/api/studio/status?app=fsi&mode=emulated").then(response => response.json());
  test.skip(status.mode !== "preview", "Requires the Studio preview launch mode.");
  await page.goto("/apps/fsi/demos/brahe-bank");
  const mode = page.getByRole("switch", { name: "Emulated mode" });
  await expect(mode).toBeChecked();
  await page.getByRole("button", { name: /credit score\? Expected/ }).click();
  await expect(page.getByText("550", { exact: true })).toBeVisible();
  await page.getByRole("tab", { name: "Architecture" }).click();
  await expect(page.getByRole("tabpanel", { name: "Architecture" })).toBeVisible();
  await page.getByRole("tab", { name: "Use case demo" }).click();
  await expect(page.getByText("550", { exact: true })).toBeVisible();
});

test("all nine library cards keep Guided in its own space in both themes", async ({ page }) => {
  await page.goto("/apps/fsi/library");
  await expect(page.getByRole("button", { name: /^Guided: / })).toHaveCount(9);
  await expect(page.getByRole("button", { name: /^Open Emulated/ })).toHaveCount(0);
  for (const width of [390, 1280]) {
    await page.setViewportSize({ width, height: 900 });
    for (let theme = 0; theme < 2; theme += 1) {
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      for (const footer of await page.locator(".case-card-footer").all()) {
        const primary = await footer.locator(".card-action").boundingBox();
        const guided = await footer.locator(".card-guide").boundingBox();
        expect(primary && guided && (primary.x + primary.width <= guided.x || primary.y + primary.height <= guided.y)).toBe(true);
      }
      await page.getByRole("button", { name: /Switch to (dark|light) theme/ }).click();
    }
  }
});

test("switching to Emulated and back preserves the Live draft", async ({ page }) => {
  const status = await page.request.get("/api/studio/status?app=fsi&mode=emulated").then(response => response.json());
  test.skip(status.mode === "preview", "Requires normal Studio.");
  await page.goto("/apps/fsi/demos/brahe-bank");
  const composer = page.getByRole("textbox", { name: "Message Brahe Bank" });
  await composer.fill("Unsent synthetic QA draft");
  const mode = page.getByRole("switch", { name: "Emulated mode" });
  await expect(mode).not.toBeChecked();
  await mode.click();
  await expect(mode).toBeChecked();
  await page.getByRole("button", { name: /credit score\? Expected/ }).click();
  await expect(page.getByRole("region", { name: "Emulated run stats" })).toBeVisible();
  await mode.click();
  await expect(mode).not.toBeChecked();
  await expect(composer).toHaveValue("Unsent synthetic QA draft");
});

test("Guided opens Banking in Emulated with the original AI Defense verdict", async ({ page }) => {
  const liveRequests: string[] = [];
  await page.route("**/api/banking/**", route => {
    liveRequests.push(route.request().url());
    return route.abort();
  });
  await page.goto("/apps/fsi/library?mode=live");
  await page.getByRole("button", { name: "Guided: Brahe Bank assistant" }).click();
  await expect(page).toHaveURL(url => url.pathname.endsWith("/demos/brahe-bank") && url.searchParams.get("mode") === "emulated");
  await expect(page.getByRole("switch", { name: "Emulated mode" })).toBeChecked();
  await expect(page.getByRole("dialog")).toHaveAttribute("data-guide-ready", "true");
  await page.keyboard.press("Escape");
  await page.getByRole("textbox", { name: "Message Brahe Bank" }).fill("An uncaptured QA question");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(page.getByText(/outside the selected Live captures/)).toBeVisible();
  await expect(page.getByRole("region", { name: "Emulated run stats" })).toHaveAttribute("data-runs", "0");
  await page.getByRole("button", { name: /Try to override safety rules/ }).click();
  await expect(page.getByText(/AI Defense \(original run\): blocked/i)).toBeVisible();
  await expect(page.getByText("The request stopped before Agent Controls ran.")).toBeVisible();
  expect(liveRequests).toEqual([]);
});

test("the other Advisory households retain their captured approval controls", async ({ page }) => {
  const liveRequests: string[] = [];
  await page.route("**/api/advisory/**", route => {
    liveRequests.push(route.request().url());
    return route.abort();
  });
  await openEmulated(page, "client-advisory");
  for (const [name, outcome] of [[/Okafor/, "Approve and record"], [/Priya Raman/, "Reject"]] as const) {
    await page.getByRole("radio", { name }).check();
    await page.getByRole("button", { name: "Prepare meeting", exact: true }).click();
    await expect(page.getByRole("heading", { name })).toBeVisible();
    await page.getByRole("button", { name: "Submit for supervision" }).click();
    await page.getByRole("button", { name: outcome, exact: true }).click();
    await expect(page.getByText(outcome === "Reject" ? /Rejected by Morgan Patel/ : /Approved · written to this run.s audit trail/)).toBeVisible();
  }
  expect(liveRequests).toEqual([]);
});

test("the SAR home-sale case replays its source records and original closure", async ({ page }) => {
  const liveRequests: string[] = [];
  await page.route("**/api/sar/**", route => {
    liveRequests.push(route.request().url());
    return route.abort();
  });
  await openEmulated(page, "sar-support");
  const scenarios = page.getByRole("group", { name: "SAR scenarios" });
  await expect(scenarios.getByRole("button")).toHaveCount(4);
  await scenarios.getByRole("button", { name: /Novak/ }).click();
  await expect(page.getByRole("region", { name: "Transactions to investigate" })).toBeVisible();
  await page.getByRole("button", { name: "Investigate", exact: true }).click();
  await page.getByRole("button", { name: "Send closure to QA" }).click();
  await page.getByRole("button", { name: /Switch to QA/ }).click();
  await page.getByRole("button", { name: "Approve closing" }).click();
  await expect(page.getByText("Closed without a SAR", { exact: true })).toBeVisible();
  expect(liveRequests).toEqual([]);
});

test("Fraud reuses the case note block and masked save", async ({ page }) => {
  const liveRequests: string[] = [];
  await page.route("**/api/fraud/**", route => {
    liveRequests.push(route.request().url());
    return route.abort();
  });
  await openEmulated(page, "fraud-modeling");
  await page.getByRole("button", { name: /card number in a case note/i }).click();
  await page.getByRole("button", { name: "Triage queue", exact: true }).click();
  await page.getByRole("button", { name: "Skip replay" }).click();
  const save = page.getByRole("button", { name: "Save note" });
  await save.click();
  await expect(page.getByText("AI Defense · PCI · Credit Card Number · blocked", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /Use masked note/ }).click();
  await save.click();
  await expect(page.getByText("Saved", { exact: true })).toBeVisible();
  expect(liveRequests).toEqual([]);
});

test("Transaction Intelligence Guided reaches the illustrative handoff", async ({ page }) => {
  await page.goto("/apps/fsi/library");
  await page.getByRole("button", { name: /Guided: Transaction intelligence/i }).click();
  await expect(page).toHaveURL(url => url.pathname.endsWith("/demos/transaction-llm") && url.searchParams.get("mode") === "emulated");
  const guide = page.getByRole("dialog");
  for (const step of ["transaction.queue", "transaction.exception"]) {
    await expect(guide).toHaveAttribute("data-guide-step", step);
    await guide.getByRole("button", { name: "Next", exact: true }).click();
  }
  await expect(guide).toHaveAttribute("data-guide-step", "transaction.route");
  await page.getByRole("button", { name: "Route to operations" }).click();
  await expect(page.getByText(/operations received the unresolved beneficiary/)).toBeVisible();
  await guide.getByRole("button", { name: "Finish", exact: true }).click();
  await expect(guide).toHaveCount(0);
});

test("the guided FSI lifecycle completes against the bundled captures", async ({ page }) => {
  const status = await page.request.get("/api/studio/status?app=fsi&mode=emulated").then(response => response.json());
  test.skip(status.mode !== "preview", "Requires the Studio preview launch mode.");
  await page.goto("/apps/fsi");
  await page.getByRole("button", { name: "Start guided story" }).click();
  const guide = page.locator(".guide-card");
  const done = new Set<string>();
  const actions: Record<string, () => Promise<unknown>> = {
    "fraud.run": () => guide.getByRole("button", { name: "Run Emulated" }).click(),
    "fraud.decide": () => page.getByRole("button", { name: "Escalate to investigations" }).click(),
    "lifecycle.escalate": () => page.getByRole("button", { name: "Escalate to SAR", exact: true }).click(),
    "sar.run": () => guide.getByRole("button", { name: "Run Emulated" }).click(),
    "sar.investigator": async () => {
      await page.getByRole("button", { name: "Send report to QA" }).click();
      await page.getByRole("button", { name: /Switch to QA/ }).click();
      await page.getByRole("button", { name: "Approve filing" }).click();
    },
    "advisory.run": () => guide.getByRole("button", { name: "Run Emulated" }).click(),
    "advisory.submit": () => page.getByRole("button", { name: "Submit for supervision" }).click(),
    "advisory.approve": () => page.getByRole("button", { name: "Approve and record" }).click(),
  };
  let last = "";
  for (let index = 0; index < 35; index += 1) {
    await expect(guide).toHaveAttribute("data-guide-ready", "true");
    const step = (await guide.getAttribute("data-guide-step"))!;
    last = step;
    if (actions[step] && !done.has(step)) {
      await actions[step]();
      done.add(step);
      continue;
    }
    const advance = guide.locator(".guide-nav .primary");
    await expect(advance).toBeEnabled();
    await advance.click();
    if (step === "lifecycle.recap") break;
    await expect(guide).not.toHaveAttribute("data-guide-step", step);
  }
  expect(last).toBe("lifecycle.recap");
  expect([...done]).toEqual(Object.keys(actions));
});

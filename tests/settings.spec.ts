import { readFileSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";
import { MODEL_USE_CASES, type ModelRegistry } from "../app/studio-models.ts";
import { SETTING_FIELDS, type SettingState } from "../app/studio-settings.ts";

/** The committed defaults, without their env section, as the studio serves them when nothing is saved. */
function committedRegistry(): ModelRegistry {
  const registry = JSON.parse(readFileSync("config/studio-models.default.json", "utf8"));
  delete registry.env;
  return registry;
}

/** Every studio API is mocked so the spec never rewrites .env or restarts services. */
async function mockStudio(page: Page) {
  const state = {
    registry: committedRegistry(), saved: false,
    puts: [] as ModelRegistry[], checks: [] as unknown[], settingPuts: [] as { set?: Record<string, string>; clear?: string[] }[],
    settingChecks: [] as unknown[], serviceActions: [] as unknown[],
    values: { GALILEO_CONSOLE_URL: "https://console.multitenant.galileocloud.io", GALILEO_PROJECT: "demo", AIDEFENSE_API_KEY: "k".repeat(40), OPENAI_API_KEY: "o".repeat(40) } as Record<string, string>,
  };
  const settings = () => Object.fromEntries(Object.values(SETTING_FIELDS).map((field): [string, SettingState] => {
    const value = state.values[field.name] ?? "";
    return [field.name, field.secret ? { set: Boolean(value), ...(field.name === "OPENAI_API_KEY" && { source: "environment" }) } : { set: Boolean(value), value }];
  }));
  const settingsSnapshot = () => ({
    file: ".env", settings: settings(),
  });
  const modelSnapshot = () => ({ revision: "test-revision", saved: state.saved, problem: null, file: ".studio/models.json", registry: state.registry, useCases: MODEL_USE_CASES,
    health: { openai: { up: true } }, routes: Object.fromEntries(MODEL_USE_CASES.map(item => [item.id, { active: "openai" }])),
    keys: { OPENAI_API_KEY: true, VLLM_API_KEY: false, NIM_API_KEY: false, NVIDIA_API_KEY: false } });
  const services = () => ({
    services: [
      { id: "banking", label: "Brahe Bank", port: 8011, up: true, managed: true, installed: true, install: "npm run banking:install", pending: state.settingPuts.length ? ["GALILEO_API_KEY"] : [] },
      { id: "fraud", label: "Fraud scoring", port: 8012, up: true, managed: false, installed: true, install: "npm run fraud:install", pending: null, controls: true, job: { state: "failed", operation: "controls", log: ["Old registration output"] } },
      { id: "vulnerability", label: "Code vulnerability analysis", port: 8016, up: false, managed: false, installed: true, pending: null },
    ],
    interbank: { id: "interbank", label: "Interbank lab (Docker)", port: 8088, up: false, pending: null, job: { state: "idle", log: [] } },
  });

  await page.route(/\/api\/studio\/models(?:\?.*)?$/, async (route) => {
    const request = route.request();
    if (request.method() === "PUT") {
      state.registry = request.postDataJSON().registry;
      state.saved = true;
      state.puts.push(state.registry);
    } else if (request.method() === "POST") {
      state.checks.push(request.postDataJSON());
      return route.fulfill({ json: { ok: false, detail: "Nothing is listening at that address." } });
    }
    return route.fulfill({ json: modelSnapshot() });
  });
  await page.route(/\/api\/studio\/settings(?:\?.*)?$/, async (route) => {
    const request = route.request();
    if (request.method() === "PUT") {
      const body = request.postDataJSON();
      state.settingPuts.push(body);
      Object.assign(state.values, body.set ?? {});
      for (const name of body.clear ?? []) delete state.values[name];
    }
    return route.fulfill({ json: settingsSnapshot() });
  });
  await page.route("**/api/studio/settings/check", async (route) => {
    state.settingChecks.push(route.request().postDataJSON());
    return route.fulfill({ json: { ok: true, detail: "Key accepted by api.multitenant.galileocloud.io." } });
  });
  await page.route(/\/api\/studio\/services(?:\?.*)?$/, async (route) => {
    if (route.request().method() === "POST") state.serviceActions.push(route.request().postDataJSON());
    return route.fulfill({ json: services() });
  });
  return state;
}

async function openSettings(page: Page) {
  await page.goto("/settings", { waitUntil: "networkidle" });
  await page.locator(".side-nav").getByRole("button", { name: "Studio settings" }).click();
  await expect(page.getByRole("heading", { name: "Studio settings", level: 1 })).toBeVisible();
}

const section = (page: Page, name: string) => page.locator("section", { has: page.getByRole("heading", { name, level: 2 }) });
async function edit(page: Page, name: string) {
  await page.getByRole("button", { name: `Edit ${name}`, exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  return dialog;
}

test("connections and demo services use compact lists and a single editor", async ({ page }) => {
  await mockStudio(page);
  await openSettings(page);
  await expect(page.locator(".st-page h2")).toHaveText(["API keys & endpoints", "Demo services"]);
  await expect(page.getByRole("list", { name: "Connections" })).toContainText("https://api.openai.com/v1");
  await expect(page.locator(".st-page summary")).toHaveCount(0);
  await expect(page.getByText("Live configuration checks")).toHaveCount(0);
  await expect(page.getByText("Old registration output")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Register hosted controls" })).toHaveCount(0);
  const services = page.getByRole("table", { name: "Demo services" });
  await expect(services.getByRole("columnheader")).toHaveText(["Financial Services", "Cyber AI Foundry"]);
  await expect(services.getByRole("rowgroup", { name: "Financial Services" }).getByRole("row", { name: "Brahe Bank stack" }).getByRole("button", { name: "Stop" })).toBeVisible();
  await expect(services.getByRole("rowgroup", { name: "Cyber AI Foundry" }).getByRole("row", { name: "Code vulnerability analysis stack" }).getByRole("button", { name: "Start" })).toBeVisible();

  const endpoint = await edit(page, "OpenAI API");
  await expect(endpoint.getByLabel("Base URL")).toBeVisible();
  await expect(endpoint.getByLabel("Replace OPENAI_API_KEY")).toHaveValue("");
  await expect(endpoint.getByText("From environment")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(endpoint).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Edit OpenAI API" })).toBeFocused();

  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await page.goto("/settings#st-ai-defense");
  await expect(page.getByRole("dialog", { name: "Cisco AI Defense" }).getByRole("button", { name: "Clear API key" })).toBeVisible();
});

test("studio settings saves Splunk credentials write-only and applies them by restarting services", async ({ page }) => {
  const state = await mockStudio(page);
  await openSettings(page);

  const splunk = await edit(page, "Splunk Agent Observability");
  const controlUrl = splunk.getByLabel("Agent Control URL");
  const previous = await controlUrl.inputValue();
  await controlUrl.fill("http://agent-control.example");
  await expect(splunk.getByRole("alert")).toContainText("must use https");
  await expect(splunk.getByRole("button", { name: "Save", exact: true })).toBeDisabled();
  await controlUrl.fill(previous);

  await splunk.getByLabel("API key").fill("galileo-test-key-1234567890");
  await splunk.getByLabel("Shared agent stream").fill("studio");
  await splunk.getByRole("button", { name: "Test connection" }).click();
  await expect(splunk.getByRole("status")).toHaveText("Key accepted by api.multitenant.galileocloud.io.");
  expect(state.settingChecks).toEqual([{ target: "splunk-ao", values: { GALILEO_API_KEY: "galileo-test-key-1234567890", GALILEO_LOG_STREAM: "studio" } }]);

  await splunk.getByRole("button", { name: "Save", exact: true }).click();
  await expect(splunk.getByLabel("API key", { exact: false }).and(splunk.locator("input"))).toHaveValue("");
  await expect(splunk.locator("em.ok")).toHaveText("Set");
  expect(state.settingPuts).toEqual([{ set: { GALILEO_API_KEY: "galileo-test-key-1234567890", GALILEO_LOG_STREAM: "studio" }, clear: [] }]);
  await expect(page.getByText("galileo-test-key-1234567890")).toHaveCount(0);
  await splunk.getByRole("button", { name: "Close editor" }).click();

  const servicesPanel = section(page, "Demo services");
  await expect(servicesPanel.getByRole("row", { name: /Brahe Bank/ })).toContainText("Changes to apply");
  const external = servicesPanel.getByRole("row", { name: /Fraud scoring/ });
  await expect(external).toContainText("Port in use");
  await expect(external.getByRole("button")).toHaveCount(0);
  await servicesPanel.getByRole("button", { name: "Apply connection changes" }).click();
  await expect.poll(() => state.serviceActions).toEqual([{ action: "apply", ids: ["banking"] }]);
});

test("studio settings clears a saved AI Defense key and changes a mode", async ({ page }) => {
  const state = await mockStudio(page);
  await openSettings(page);
  const defense = await edit(page, "Cisco AI Defense");
  await expect(defense.locator("em.ok")).toHaveText("Set");
  await defense.getByRole("button", { name: "Clear API key" }).click();
  await expect(defense.locator("em.warn")).toHaveText("Will be cleared");
  await defense.getByLabel("Company briefing").selectOption("monitor");
  await defense.getByRole("button", { name: "Save", exact: true }).click();
  await expect(defense.locator("em.warn")).toHaveText("Not set");
  expect(state.settingPuts).toEqual([{ set: { BRIEFING_AIDEFENSE_MODE: "monitor" }, clear: ["AIDEFENSE_API_KEY"] }]);
});

test("model routing saves the default chain and per-demo overrides without key values", async ({ page }) => {
  const state = await mockStudio(page);
  await openSettings(page);
  await page.getByRole("button", { name: "Model routing" }).click();
  const routing = page.getByRole("dialog", { name: "Model routing" });
  const chain = routing.getByRole("list", { name: "Default chain" });
  await expect(chain.getByRole("listitem")).toHaveText([/Sparky vLLM/, /OpenAI API/]);
  await chain.getByRole("button", { name: "Move OpenAI API up in Default chain" }).click();
  await expect(chain.getByRole("listitem")).toHaveText([/OpenAI API/, /Sparky vLLM/]);

  const demo = routing.getByLabel("Demo", { exact: true });
  await expect(demo.locator("option")).toHaveCount(MODEL_USE_CASES.length);
  await demo.selectOption("interbank-a2a");
  await routing.getByRole("button", { name: "Customize chain" }).click();
  await routing.getByRole("button", { name: "Remove OpenAI API from Interbank settlement investigation chain" }).click();
  await demo.selectOption("market-research");
  await routing.getByLabel("Market research hosted models").selectOption("deny");
  await demo.selectOption("client-advisory");
  const advisoryPolicies = await routing.getByLabel("Advisor meeting prep hosted models").locator("option").allTextContents();
  expect(advisoryPolicies).not.toContain("Hosted models allowed");

  await routing.getByRole("button", { name: "Save", exact: true }).click();
  await expect(routing.getByRole("status")).toHaveText("Saved.");
  expect(state.puts).toHaveLength(1);
  const saved = state.puts[0];
  expect(saved.version).toBe(2);
  expect(saved.chain).toEqual(["openai", "sparky-vllm"]);
  expect(saved.useCases["interbank-a2a"]?.chain).toEqual(["sparky-vllm"]);
  expect(saved.useCases["market-research"]?.externalPolicy).toBe("deny");
  expect(saved.useCases["client-advisory"]?.externalPolicy).toBe("require_ai_defense");
  expect(JSON.stringify(saved)).not.toMatch(/sk-|Bearer/);
  expect(saved.providers.openai.apiKeyEnv).toBe("OPENAI_API_KEY");

  await routing.getByRole("button", { name: "Close editor" }).click();
  const vllm = await edit(page, "Sparky vLLM");
  await vllm.getByRole("button", { name: "Test connection" }).click();
  await expect(vllm.getByRole("status")).toHaveText("Nothing is listening at that address.");
  expect(state.checks).toHaveLength(1);
});

test("a provider key saves separately from the registry and an invalid endpoint cannot save", async ({ page }) => {
  const state = await mockStudio(page);
  await openSettings(page);
  const vllm = await edit(page, "Sparky vLLM");
  await vllm.getByLabel("Key variable").selectOption("VLLM_API_KEY");
  await vllm.getByLabel("Paste VLLM_API_KEY").fill("vllm-secret-value-123");
  await vllm.getByRole("button", { name: "Save", exact: true }).click();
  await expect(vllm.getByLabel("Replace VLLM_API_KEY")).toHaveValue("");
  expect(state.settingPuts).toEqual([{ set: { VLLM_API_KEY: "vllm-secret-value-123" } }]);
  expect(state.puts).toHaveLength(0);
  await vllm.getByRole("button", { name: "Close editor" }).click();

  const openai = await edit(page, "OpenAI API");
  await openai.getByLabel("Base URL").fill("https://user:secret@api.openai.com/v1");
  await expect(openai.getByRole("alert")).toContainText("Remove credentials from the URL");
  await expect(openai.getByRole("button", { name: "Save", exact: true })).toBeDisabled();
  await openai.getByRole("button", { name: "Close editor" }).click();
  const reopened = await edit(page, "OpenAI API");
  await expect(reopened.getByLabel("Base URL")).toHaveValue("https://api.openai.com/v1");
  expect(state.puts).toHaveLength(0);
});

test("the header inference indicator opens model settings", async ({ page }) => {
  await mockStudio(page);
  await page.goto("/apps/fsi", { waitUntil: "networkidle" });
  await page.locator(".side-nav").getByRole("button", { name: "Use case library" }).click();
  await page.getByRole("button", { name: "Open Brahe Bank assistant experience" }).click();
  const chip = page.locator(".topbar .inference-indicator");
  await expect(chip).toHaveText("Cloud model");
  await chip.click();
  await expect(page.getByRole("heading", { name: "Financial Services settings", level: 1 })).toBeVisible();
});

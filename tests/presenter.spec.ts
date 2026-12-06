import { expect, test } from "@playwright/test";

/**
 * Single-screen presenter notes: the docked Talk track adds timers, a fallback and the next moment, and
 * Pop out floats the same notes in an always-on-top window so a window or tab share leaves them out.
 */
test("Present mode notes dock in the bar, pop out to a floating window, and dock again", async ({ page, context }) => {
  await page.goto("/apps/fsi/stories");
  await expect(page.locator("[data-studio-ready='true']")).toBeVisible();
  await page.getByRole("button", { name: "Present story" }).click();
  const bar = page.getByRole("region", { name: "Presenter controls" });
  await expect(bar).toContainText("MOMENT 1 OF 4");

  await bar.getByRole("button", { name: "Talk track", exact: true }).click();
  const docked = bar.getByRole("region", { name: "Presenter notes" });
  await expect(docked.getByRole("list", { name: "Talk track" })).toBeVisible();
  await expect(docked.getByRole("timer", { name: "Time on this moment" })).toContainText("of 3 min");
  await expect(docked.getByRole("timer", { name: "Total presentation time" })).toContainText("of 19 min total");
  await expect(docked).toContainText("If it fails");
  await expect(docked).toContainText("Nothing here depends on a live service");
  await expect(docked).toContainText("Card fraud triage");

  const supportsFloating = await page.evaluate(() => "documentPictureInPicture" in window);
  test.skip(!supportsFloating, "This browser has no Document Picture-in-Picture; the separate presenter window is used instead.");

  const [floating] = await Promise.all([context.waitForEvent("page"), docked.getByRole("button", { name: "Pop out" }).click()]);
  const notes = floating.getByRole("region", { name: "Presenter notes" });
  await expect(notes).toContainText("KYC processing");
  await expect(notes.getByRole("list", { name: "Talk track" })).toBeVisible();
  await expect(bar.getByRole("status")).toHaveText(/Notes popped out/);
  await expect(bar.getByRole("list", { name: "Talk track" })).toHaveCount(0);

  await notes.getByRole("button", { name: "Next" }).click();
  await expect(bar).toContainText("MOMENT 2 OF 4");
  await expect(notes).toContainText("Card fraud triage");
  await expect(notes).toContainText("SAR investigation");

  await floating.keyboard.press("PageUp");
  await expect(bar).toContainText("MOMENT 1 OF 4");

  await notes.getByRole("button", { name: "Dock" }).click();
  await expect(bar.getByRole("list", { name: "Talk track" })).toBeVisible();
  await expect(bar.getByRole("button", { name: "Talk track", exact: true })).toBeVisible();
});

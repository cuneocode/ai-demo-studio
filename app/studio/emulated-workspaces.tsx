"use client";

import { lazy, type ReactNode } from "react";
import EmulatedSession from "../run/EmulatedSession";
import type { EmulatedCapture } from "../run/emulated-transport";
import { appById } from "../../config/apps";

type Props = { appId: string; children: ReactNode };
const fromCapture = (loader: () => Promise<{ default: unknown }>) => lazy(async () => {
  const { default: raw } = await loader();
  const capture = raw as EmulatedCapture;
  return { default: function CaptureSession({ appId, children }: Props) {
    return <EmulatedSession appId={appId} capture={capture}>{children}</EmulatedSession>;
  } };
});

const captures = {
  "constituent-services": fromCapture(() => import("../../demos/constituent-services/fixtures/emulated/capture.json")),
  "enterprise-knowledge": fromCapture(() => import("../../demos/enterprise-knowledge/fixtures/emulated/capture.json")),
  "shopping-assistant": fromCapture(() => import("../../demos/shopping-assistant/fixtures/emulated/capture.json")),
  "maintenance-assistant": fromCapture(() => import("../../demos/maintenance-assistant/fixtures/emulated/capture.json")),
  "patient-access": fromCapture(() => import("../../demos/patient-access/fixtures/emulated/capture.json")),
  "brahe-bank": fromCapture(() => import("../../demos/brahe-bank/fixtures/emulated/capture.ts")),
  "fraud-modeling": fromCapture(() => import("../../demos/fraud-modeling/fixtures/emulated/capture.ts")),
  "company-briefing": fromCapture(() => import("../../demos/company-briefing/fixtures/emulated/capture.json")),
  "market-research": fromCapture(() => import("../../demos/market-research/fixtures/emulated/capture.json")),
  "client-advisory": fromCapture(() => import("../../demos/client-advisory/fixtures/emulated/capture.ts")),
  "sar-support": fromCapture(() => import("../../demos/sar-support/fixtures/emulated/capture.ts")),
  "interbank-a2a": fromCapture(() => import("../../demos/interbank-a2a/fixtures/emulated/capture.json")),
};

export function hasEmulatedDemo(appId: string | null | undefined, id: string) {
  return Boolean(appById(appId)?.catalog.some(entry => entry.demoId === id))
    && (Object.hasOwn(captures, id) || id === "kyc-processing" || id === "transaction-llm");
}

export default function EmulatedWorkspace({ appId, id, children }: Props & { id: string }) {
  const Capture = Object.hasOwn(captures, id) ? captures[id as keyof typeof captures] : undefined;
  return Capture ? <Capture appId={appId}>{children}</Capture> : <>{children}</>;
}

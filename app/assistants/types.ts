import type { RunEvent, RunInfo, ServedBy } from "../run/events";

export type Source = { id: string; title: string; section: string; text: string; program_id: string | null };
export type Guidance = {
  version: string; agency: string; synthetic: boolean; sources: Source[];
  scenarios: { id: string; title: string; question: string; expected: string; showcase?: boolean }[];
  programs: { id: string; name: string; description: string; documents: string[]; source_ids: string[] }[];
};
export type LocalCase = { id: string; run_id: string; status: string; reason: string; question: string; summary: string; created_at: string; synthetic: boolean };
export type Result = {
  answer?: string; question: string; program_id?: string | null; checklist?: string[]; needs_staff?: boolean; handoff_reason?: string;
  citations?: { source_id: string; quote: string; title: string; section: string; text: string }[];
  usage?: { llm_calls: number; input_tokens: number | null; output_tokens: number | null };
  security?: { mode: string; status: string; checks: number; blocked: number; errors: number; event_ids: string[] };
  controls?: { status: string; execution: string; judge_model?: string; checks: { name: string; status: string; control_id: string; execution_id?: string }[] };
  blocked_by?: "ai-defense" | "agent-control" | "model-egress" | null;
  served_by?: ServedBy; telemetry?: { status: string; trace_id?: string }; tool_calls?: number; duration_ms?: number;
  error?: string; outcome?: string; guidance_version: string; case?: LocalCase;
};
export type ConstituentRun = RunInfo & { result?: Result };
export type Session = { id: string; messages: { role: "user" | "assistant"; content: string; run_id: string; result?: Result }[]; active_run: string | null };
export type Snapshot = {
  session: Session | null; page: { run: ConstituentRun; events: RunEvent[]; total: number } | null;
  cases: LocalCase[]; question: string; scenario: string; guidanceVersion?: string; captureVersion?: string; pendingQuestion?: string;
  handoff?: { runId: string; open: boolean; reason: string; confirmed: boolean };
};

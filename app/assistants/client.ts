import type { DemoRequest } from "../run/emulated-transport";

export type ExecutionMode = "live" | "emulated";
export async function responseJson<T>(request: DemoRequest, path: string, input?: unknown): Promise<T> {
  const response = await request(path, input === undefined ? undefined : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(input) });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "The operation could not be completed. Try again.");
  return data as T;
}

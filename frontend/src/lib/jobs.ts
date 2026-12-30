import { apiFetch, EquityReport } from "./api";
import { acceptSequence, parseFrames } from "./job-stream";

export interface ResearchClaim {
  claim_id: string; text: string; status: string; reason_code: string;
  evidence_ids: string[]; confidence_signals: string[];
  numbers: { value: string; unit: string; period_end?: string }[];
}
export interface ResearchResult {
  research_id?: string; ticker?: string; as_of: string; status: string; answer: string;
  claims: ResearchClaim[]; clarifications: string[];
  evidence: { evidence_id: string; text: string; source_url: string; available_date?: string; period_end?: string }[];
  errors: { step: string; message: string }[];
  tools: { task_id: string; tool: string; status: string; message?: string }[];
  telemetry: { estimated_cost_usd?: number; usage_complete?: boolean };
}
export interface Job {
  id: string; kind: "report" | "research"; status: string; seq: number;
  expires: number; result: EquityReport | ResearchResult | null;
}
export interface JobEvent {
  type: string; stage: string; status: string; seq: number; job_id: string;
  verification?: string; text?: string; message?: string; claim?: ResearchClaim;
}
export const terminal = new Set(["complete", "partial", "abstained", "clarification_required", "failed", "cancelled"]);

class JobHttpError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

async function jsonResponse(response: Response) {
  if (!response.ok) {
    const guidance = response.status === 401 ? "Enter the workspace access key." :
      response.status === 429 ? "Rate limit reached. Wait before retrying." :
      response.status === 404 ? "Job expired or is unavailable." : "Check the request or retry later.";
    throw new JobHttpError(response.status, `${guidance} (${response.status})`);
  }
  return response.json();
}
export async function createJob(body: object, key: string): Promise<Job> {
  return jsonResponse(await apiFetch("/research/jobs", { method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify(body) }));
}
export async function readJob(id: string): Promise<Job> { return jsonResponse(await apiFetch(`/research/jobs/${id}`)); }
export async function cancelJob(id: string): Promise<Job> { return jsonResponse(await apiFetch(`/research/jobs/${id}`, { method: "DELETE" })); }

// Reconnect only the event view. Never resubmit a paid job after transport failure.
export async function followJob(id: string, onEvent: (event: JobEvent) => void, signal: AbortSignal): Promise<Job> {
  let cursor = 0;
  for (let attempt = 0; attempt < 6; attempt++) {
    signal.throwIfAborted();
    try {
      const response = await apiFetch(`/research/jobs/${id}/events?after=${cursor}`, { signal });
      if (!response.ok) await jsonResponse(response);
      if (!response.body) throw new Error("Streaming unavailable.");
      const reader = response.body.getReader(), decoder = new TextDecoder();
      let buffer = "";
      try {
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          if (buffer.length > 2_000_000) throw new Error("Event exceeds client buffer limit.");
          const parsed = parseFrames(buffer); buffer = parsed.rest;
          for (const frame of parsed.events) {
            if (frame.event === "expired") throw new Error("Job expired.");
            const event = JSON.parse(frame.data) as JobEvent;
            if (event.job_id !== id || !acceptSequence(cursor, event.seq)) continue;
            cursor = event.seq; onEvent(event);
          }
        }
      } finally { await reader.cancel().catch(() => undefined); reader.releaseLock(); }
      const job = await readJob(id);
      if (terminal.has(job.status)) return job;
    } catch (error) {
      signal.throwIfAborted();
      if (error instanceof JobHttpError && error.status < 500) throw error;
      if (attempt === 5) throw error;
      try {
        const job = await readJob(id);
        if (terminal.has(job.status)) return job;
      } catch (pollError) {
        if (pollError instanceof JobHttpError && pollError.status < 500) throw pollError;
        // A dropped network can affect both SSE and status; retain the cursor
        // and try the same job again instead of creating another paid request.
      }
    }
    await new Promise<void>((resolve, reject) => {
      const stop = () => { clearTimeout(timer); reject(new DOMException("Aborted", "AbortError")); };
      const timer = setTimeout(() => { signal.removeEventListener("abort", stop); resolve(); }, Math.min(500 * 2 ** attempt, 5000));
      signal.addEventListener("abort", stop, { once: true });
    });
  }
  throw new Error("Connection interrupted. Reconnect to the existing job.");
}

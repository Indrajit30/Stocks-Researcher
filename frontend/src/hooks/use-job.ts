import { useCallback, useEffect, useRef, useState } from "react";
import { cancelJob, createJob, followJob, Job, JobEvent } from "@/lib/jobs";

export function useJob() {
  const [job, setJob] = useState<Job | null>(null);
  const [events, setEvents] = useState<JobEvent[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const controller = useRef<AbortController>();
  const pending = useRef(false);
  const submission = useRef<{ body: string; key: string }>();
  const connect = useCallback(async (current: Job) => {
    controller.current?.abort();
    const control = new AbortController(); controller.current = control;
    setBusy(true); setError(""); setJob(current);
    try {
      const result = await followJob(current.id, event => setEvents(old => [...old.filter(row => row.seq !== event.seq), event].sort((a, b) => a.seq - b.seq).slice(-100)), control.signal);
      if (!control.signal.aborted) setJob(result);
      return result;
    } catch (reason) {
      if (!control.signal.aborted) setError(reason instanceof Error ? reason.message : "Connection failed.");
      return null;
    } finally { if (!control.signal.aborted) setBusy(false); }
  }, []);
  const start = useCallback(async (body: object) => {
    if (pending.current) return null;
    pending.current = true; setBusy(true); setError(""); setEvents([]);
    const serialized = JSON.stringify(body);
    // A failed POST can have been accepted; preserve its key on a transport retry.
    if (!submission.current || submission.current.body !== serialized) submission.current = { body: serialized, key: crypto.randomUUID() };
    try {
      const current = await createJob(body, submission.current.key);
      submission.current = undefined;
      return await connect(current);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "Request failed."); setBusy(false); return null; }
    finally { pending.current = false; }
  }, [connect]);
  useEffect(() => () => controller.current?.abort(), []);
  const cancel = async () => {
    if (!job) return;
    try { const current = await cancelJob(job.id); controller.current?.abort(); setJob(current); setBusy(false); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "Cancellation failed."); }
  };
  return { job, events, busy, error, start, cancel, reconnect: () => job && connect(job) };
}

import { Button } from "@/components/ui/button";
import { Job, JobEvent, terminal } from "@/lib/jobs";

interface Props { job: Job | null; events: JobEvent[]; busy: boolean; error: string; cancel: () => void; reconnect: () => void }
export function JobProgress({ job, events, busy, error, cancel, reconnect }: Props) {
  if (!job && !error && !busy) return null;
  const latest = events[events.length - 1];
  const sections = events.filter(event => event.type === "section");
  const stages = new Map(events.filter(event => event.type === "stage").map(event => [event.stage, event.status]));
  return <section className="rounded-lg border bg-card p-4 space-y-3" aria-label="Research progress" aria-live="polite">
    <p className="font-medium">{busy ? `${latest?.stage.replace(/_/g, " ") || "Submitting"} · ${latest?.status || "waiting"}` : job?.status || "Request stopped"}</p>
    {job && <p className="text-xs text-muted-foreground break-all">Job {job.id} · retained until {new Date(job.expires * 1000).toLocaleString()}</p>}
    {stages.size > 0 && <details className="text-sm"><summary className="cursor-pointer">Recent stages</summary><ul className="mt-2 grid gap-1 sm:grid-cols-2">{[...stages].map(([name, status]) => <li key={name}>{name.replace(/_/g, " ")} · {status}</li>)}</ul></details>}
    {sections.length > 0 && <ul className="space-y-1 text-sm">{sections.map(event => <li key={event.seq}>
      {event.stage.replace(/_/g, " ")} · {event.verification === "supported" ? "supported source claim" : "provisional — verification pending"}
    </li>)}</ul>}
    {error && <p role="alert" className="text-destructive">{error}</p>}
    {latest?.type === "error" && latest.message && <p role="alert" className="text-destructive">{latest.message}</p>}
    <div className="flex flex-wrap gap-2">
      {job && !terminal.has(job.status) && <Button size="sm" variant="outline" onClick={cancel}>Cancel job</Button>}
      {job && !busy && <Button size="sm" variant="outline" onClick={reconnect}>Reconnect to job</Button>}
    </div>
  </section>;
}

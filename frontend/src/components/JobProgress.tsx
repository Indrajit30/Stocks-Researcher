import { Button } from "@/components/ui/button";
import { Job, JobEvent, terminal } from "@/lib/jobs";

interface Props { job: Job | null; events: JobEvent[]; busy: boolean; error: string; cancel: () => void; reconnect: () => void }
export function JobProgress({ job, busy, error, cancel, reconnect }: Props) {
  if (!busy && !error && job?.status === "failed") {
    return <p role="alert" className="text-sm text-destructive">We couldn’t finish this request. Please try generating it again.</p>;
  }
  if (!busy && !error && (!job || terminal.has(job.status))) return null;
  const canResume = job && !terminal.has(job.status);
  const guidance = error.startsWith("Enter the workspace") ? "Enter the workspace access key to continue." :
    error.startsWith("Rate limit reached") ? "Too many requests were sent. Please wait a little before trying again." :
    /expired|unavailable\. \(404\)/.test(error) ? "This request is no longer available. Please generate a new report." :
    "We couldn’t connect to the app. Check your connection and try again.";
  return <section className="flex flex-wrap items-center gap-3 text-sm" aria-label="Research progress" aria-live="polite">
    {busy && <p className="text-muted-foreground">{job?.kind === "research" ? "Preparing your research…" : "Preparing your report…"}</p>}
    {error && <p role="alert" className="text-destructive">{guidance}</p>}
    {canResume && busy && <Button size="sm" variant="outline" onClick={cancel}>Cancel</Button>}
    {canResume && !busy && <Button size="sm" variant="outline" onClick={reconnect}>Try connecting again</Button>}
  </section>;
}

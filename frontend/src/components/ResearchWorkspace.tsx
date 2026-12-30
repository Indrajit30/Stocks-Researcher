import { useState } from "react";
import { useJob } from "@/hooks/use-job";
import { JobProgress } from "@/components/JobProgress";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { downloadPdf } from "@/lib/api";
import { ResearchResult } from "@/lib/jobs";

export function ResearchWorkspace() {
  const work = useJob();
  const [ticker, setTicker] = useState("");
  const [question, setQuestion] = useState("");
  const [asOf, setAsOf] = useState(new Date().toISOString().slice(0, 10));
  const [mode, setMode] = useState("standard");
  const [period, setPeriod] = useState("quarter");
  const [periodEnd, setPeriodEnd] = useState("");
  const [priorPeriodEnd, setPriorPeriodEnd] = useState("");
  const [pdfError, setPdfError] = useState("");
  const result = work.job?.result as ResearchResult | null;
  const submit = (event: React.FormEvent) => {
    event.preventDefault();
    void work.start({ kind: "research", research: { ticker, question, as_of: asOf, mode,
      ...(periodEnd ? { period, period_end: periodEnd } : {}),
      ...(priorPeriodEnd ? { prior_period_end: priorPeriodEnd } : {}) } });
  };
  return <div className="space-y-6">
    <form onSubmit={submit} className="rounded-lg border bg-card p-4 md:p-6 space-y-4">
      <h2 className="text-xl font-semibold">Ask a research question</h2>
      <div className="grid gap-4 sm:grid-cols-3">
        <div className="space-y-2"><Label htmlFor="research-ticker">Company ticker</Label><Input id="research-ticker" required maxLength={15} value={ticker} disabled={work.busy} onChange={e => setTicker(e.target.value.toUpperCase())} placeholder="MSFT" /></div>
        <div className="space-y-2"><Label htmlFor="as-of">Evidence available as of</Label><Input id="as-of" type="date" required value={asOf} max={new Date().toISOString().slice(0, 10)} onChange={e => setAsOf(e.target.value)} disabled={work.busy} /></div>
        <div className="space-y-2"><Label htmlFor="research-mode">Research mode</Label><select id="research-mode" className="w-full h-10 rounded-md border bg-background px-3" value={mode} onChange={e => setMode(e.target.value)} disabled={work.busy}><option value="standard">Standard budget</option><option value="deep">Deep research</option></select></div>
      </div>
      <div className="space-y-2"><Label htmlFor="question">Question</Label><Textarea id="question" minLength={3} maxLength={2000} required value={question} onChange={e => setQuestion(e.target.value)} disabled={work.busy} placeholder="What risks does the filing describe?" /></div>
      <details><summary className="cursor-pointer text-sm text-muted-foreground">Financial reporting periods (required for numeric questions)</summary>
        <div className="grid gap-4 mt-3 sm:grid-cols-3">
          <div className="space-y-2"><Label htmlFor="period-kind">Period type</Label><select id="period-kind" value={period} disabled={work.busy} onChange={e => setPeriod(e.target.value)} className="w-full h-10 rounded-md border bg-background px-3"><option value="quarter">Quarter</option><option value="annual">Annual</option><option value="instant">Balance sheet date</option></select></div>
          <div className="space-y-2"><Label htmlFor="period-end">Period end</Label><Input id="period-end" type="date" max={asOf} disabled={work.busy} value={periodEnd} onChange={e => setPeriodEnd(e.target.value)} /></div>
          <div className="space-y-2"><Label htmlFor="prior-end">Prior period end (comparisons)</Label><Input id="prior-end" type="date" max={periodEnd || asOf} disabled={work.busy} value={priorPeriodEnd} onChange={e => setPriorPeriodEnd(e.target.value)} /></div>
        </div>
      </details>
      <Button disabled={work.busy || !ticker.trim() || question.trim().length < 3} type="submit">{work.busy ? "Research running…" : "Start research"}</Button>
    </form>
    <JobProgress {...work} reconnect={() => void work.reconnect()} cancel={() => void work.cancel()} />
    {result && <section className="rounded-lg border bg-card p-4 md:p-6 space-y-4" aria-label="Research result">
      <div className="flex flex-wrap justify-between gap-2"><h2 className="text-xl font-semibold">{result.ticker || "Company needed"} · {result.status}</h2><span className="text-sm text-muted-foreground">Available as of {result.as_of}</span></div>
      <p>{result.answer}</p>
      {result.clarifications.map((text, i) => <p key={i} className="text-sm text-amber-600">{text}</p>)}
      {result.claims.map(claim => <article key={claim.claim_id} className="border-t pt-3 space-y-2">
        <p className="text-xs text-muted-foreground">{claim.claim_id} · {claim.status} · {claim.reason_code.replace(/_/g, " ")}</p>
        <p>{claim.text}</p>
        {claim.evidence_ids.map(id => {
          const source = result.evidence.find(row => row.evidence_id === id);
          return source && <details key={id} className="text-sm rounded-md bg-muted/40 p-3"><summary className="cursor-pointer">Source excerpt · {source.available_date || "date unavailable"}{source.period_end ? ` · period ended ${source.period_end}` : ""}</summary>
            <p className="whitespace-pre-wrap mt-2">{source.text}</p>
            {/^https?:\/\//i.test(source.source_url) && <a className="text-accent underline break-all" href={source.source_url} target="_blank" rel="noopener noreferrer">Open source</a>}
          </details>;
        })}
      </article>)}
      {result.errors.map((error, i) => <p key={i} role="alert" className="text-sm text-destructive">{error.step}: {error.message}</p>)}
      <details className="text-sm"><summary className="cursor-pointer">Tool outcomes and usage</summary><ul>{result.tools.map(tool => <li key={tool.task_id}>{tool.tool.replace(/_/g, " ")}: {tool.status}{tool.message ? ` · ${tool.message}` : ""}</li>)}</ul>
        <p>Estimated OpenAI cost: ${result.telemetry.estimated_cost_usd?.toFixed(5) || "0"}{result.telemetry.usage_complete === false ? " · usage incomplete" : ""}</p></details>
      <p className="text-xs text-muted-foreground">Support checks source consistency and arithmetic. A quoted excerpt does not establish truth or completeness.</p>
      {result.research_id && <Button variant="outline" onClick={async () => { setPdfError(""); try { await downloadPdf(`/research/${result.research_id}.pdf?ticker=${encodeURIComponent(result.ticker || "")}`, `${result.ticker}_research.pdf`); } catch (reason) { setPdfError(reason instanceof Error ? reason.message : "PDF unavailable."); } }}>Download cited research PDF</Button>}
      {pdfError && <p role="alert" className="text-destructive">{pdfError}</p>}
    </section>}
  </div>;
}

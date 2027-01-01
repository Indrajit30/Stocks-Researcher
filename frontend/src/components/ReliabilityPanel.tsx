import { ApiError } from "@/lib/api";
import { explainReportError } from "@/lib/diagnostics";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { AlertTriangle, ChevronDown, Settings } from "lucide-react";
import { useState } from "react";

interface ReliabilityPanelProps {
  timings?: Record<string, number>;
  errors?: ApiError[];
}

export function ReliabilityPanel({ timings, errors = [] }: ReliabilityPanelProps) {
  const [isOpen, setIsOpen] = useState(errors.length > 0);
  const sortedTimings = Object.entries(timings || {}).sort(([, a], [, b]) => b - a);
  if (!sortedTimings.length && !errors.length) return null;
  const total = timings?.report_total;

  return (
    <Card className="animate-fade-in">
      <Collapsible open={isOpen} onOpenChange={setIsOpen}>
        <CardHeader className="py-3">
          <CollapsibleTrigger className="flex items-center justify-between w-full hover:bg-muted/50 -mx-2 px-2 py-1 rounded transition-colors">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              <Settings className="h-4 w-4 text-muted-foreground" />
              Reliability & Diagnostics
              {errors.length > 0 && <Badge variant="destructive" className="text-xs">{errors.length} warning{errors.length > 1 ? "s" : ""}</Badge>}
            </CardTitle>
            <ChevronDown className={`h-4 w-4 text-muted-foreground transition-transform ${isOpen ? "rotate-180" : ""}`} />
          </CollapsibleTrigger>
        </CardHeader>
        <CollapsibleContent>
          <CardContent className="pt-0 space-y-4">
            {errors.length > 0 && <div className="space-y-3">
              <p className="text-sm text-muted-foreground">Your report is available, but some information could not be included.</p>
              {errors.map((error, idx) => {
                const { title, explanation, impact } = explainReportError(error);
                return <div key={idx} className="p-3 rounded bg-destructive/10 border border-destructive/20 space-y-1 text-sm">
                  <h4 className="font-medium flex items-center gap-2"><AlertTriangle className="h-4 w-4 shrink-0" />{title}</h4>
                  <p>{explanation}</p>
                  <p className="text-muted-foreground">{impact}</p>
                </div>;
              })}
            </div>}
            {total !== undefined && <p className="text-sm text-muted-foreground">Report prepared in {(total / 1000).toFixed(1)} seconds.</p>}
            <details className="text-xs text-muted-foreground">
              <summary className="cursor-pointer">Technical details</summary>
              <div className="mt-3 space-y-3">
                {errors.length > 0 && <ul className="space-y-1">{errors.map((error, idx) => <li key={idx} className="font-mono break-words">{error.step} · {error.error_type}{error.http_status ? ` · HTTP ${error.http_status}` : ""}</li>)}</ul>}
                {sortedTimings.length > 0 && <div>
                  <p className="mb-2">Some steps run in parallel; their times do not add up to the total.</p>
                  {sortedTimings.map(([key, value]) => <div key={key} className="flex items-center justify-between gap-4 py-1">
                    <span className="font-mono break-all">{key}</span>
                    <span className="shrink-0">{value >= 1000 ? `${(value / 1000).toFixed(2)}s` : `${value.toFixed(0)}ms`}</span>
                  </div>)}
                </div>}
              </div>
            </details>
          </CardContent>
        </CollapsibleContent>
      </Collapsible>
    </Card>
  );
}

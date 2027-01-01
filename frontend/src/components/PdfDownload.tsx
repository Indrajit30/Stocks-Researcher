import { Button } from "@/components/ui/button";
import { downloadPdf, getPdfDownloadUrl } from "@/lib/api";
import { useState } from "react";
import { Download } from "lucide-react";

interface PdfDownloadProps {
  ticker: string;
  refresh: boolean;
  reindex: boolean;
  reportId?: string;
}

export function PdfDownload({ ticker, refresh, reindex, reportId }: PdfDownloadProps) {
  const downloadUrl = getPdfDownloadUrl(ticker, refresh, reindex, reportId);
  const [error, setError] = useState("");

  return (
    <div><Button
      variant="outline"
      size="lg"
      className="gap-2"
      onClick={async () => { setError(""); try { await downloadPdf(downloadUrl, `${ticker}_report.pdf`); } catch (reason) { setError(reason instanceof Error ? reason.message : "PDF unavailable."); } }}
    >
        <Download className="h-4 w-4" />
        Download PDF One-Pager
    </Button>{error && <p role="alert" className="text-sm text-destructive">{error}</p>}</div>
  );
}

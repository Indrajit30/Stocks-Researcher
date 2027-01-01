// Explain confirmed metadata; an unspecified HTTPError cannot establish a cause.
interface ReportError { step: string; error_type: string; http_status?: number }

const labels: Record<string, string> = {
  financial_snapshot: "Financial statements", profile: "Company information",
  news: "Recent news", metrics: "Financial metrics", filing_metadata: "Filing information",
  sec_metadata: "SEC filing information", filing_preparation: "Filing analysis",
  report: "Report generation", executive_synthesis: "Executive summary",
  capex: "Investment and financing analysis", rag_0: "Quarterly highlights",
  rag_1: "Investment analysis", rag_2: "Risk analysis", rag_3: "Business drivers",
};

export function explainReportError(error: ReportError) {
  const title = labels[error.step] || "Part of the report";
  const provider = error.step === "financial_snapshot" || error.step === "profile" ? "FMP" : error.step === "news" ? "The news provider" : "The data provider";
  let explanation: string;
  if (error.http_status === 402) {
    explanation = `${provider} requires a subscription that includes this data for this company. Check your data subscription before trying again.`;
  } else if (error.http_status === 401 || error.http_status === 403) {
    explanation = `${provider} denied access to this data. Check that your API key is valid and your account has access.`;
  } else if (error.http_status === 429) {
    explanation = `${provider} received too many requests or your request allowance was reached. Wait a little, check your provider allowance, then try again.`;
  } else if (/timeout/i.test(error.error_type) || error.http_status === 408 || error.http_status === 504) {
    explanation = `${provider} took too long to respond. Try again in a moment.`;
  } else if (error.http_status && error.http_status >= 500) {
    explanation = `${provider} is having a temporary problem. Try again later.`;
  } else if (error.http_status === 404) {
    explanation = `${provider} could not find the requested data. Check the company ticker and try again.`;
  } else if (error.error_type === "RequestCancelled") {
    explanation = "This request was cancelled before it finished. Generate the report again when you are ready.";
  } else if (error.error_type === "BudgetExceeded") {
    explanation = "This part of the report stopped after reaching a time or usage limit. Try again with a smaller request.";
  } else if (/connection|network/i.test(error.error_type)) {
    explanation = `We could not connect to the service needed for ${title.toLowerCase()}. Check your connection and try again.`;
  } else {
    explanation = `We could not load ${title.toLowerCase()}. The exact cause was not recorded. Try refreshing the report; if this continues, check the data-provider settings.`;
  }
  const impact = error.step === "financial_snapshot" ? "Some financial metrics are missing; other report sections may still be available." : `${title} may be missing or incomplete.`;
  return { title, explanation, impact };
}

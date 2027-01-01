import { test, expect } from "@playwright/test";

test.beforeEach(async ({ page }) => {
  // Do not contact fonts, providers or external data from the browser fixtures.
  await page.route(/^https?:\/\/(?!127\.0\.0\.1:4173)/, route => route.abort());
});

test("research reconnect resumes one job, renders source status and downloads its PDF", async ({ page }) => {
  let submissions = 0, streams = 0, reads = 0;
  const result = { ticker: "HOLD", as_of: "2024-11-15", research_id: "snapshot_1", status: "complete",
    answer: "Revenue was 123 USD.", clarifications: [], errors: [], tools: [], telemetry: { estimated_cost_usd: 0.01234, usage_complete: true },
    claims: [{ claim_id: "c1", text: "Revenue was 123 USD.", status: "supported", reason_code: "numeric_match", confidence_signals: [],
      numbers: [{ value: "123", unit: "USD", period_end: "2024-09-30" }], evidence_ids: ["e1"] }],
    evidence: [{ evidence_id: "e1", text: "Quarterly revenue: 123 USD.", source_url: "https://example.test/filing", available_date: "2024-11-05", period_end: "2024-09-30" }] };
  const job = { id: "job_123", kind: "research", status: "running", seq: 1, expires: 2556057600, result: null };
  await page.route("**/mock-api/**", async route => {
    const request = route.request(), url = new URL(request.url());
    if (url.pathname.endsWith("/research/jobs") && request.method() === "POST") {
      submissions++;
      expect(request.headers().authorization).toBe("Bearer browser-fixture-key");
      expect(request.headers()["idempotency-key"]).toBeTruthy();
      await route.fulfill({ status: 202, json: job });
    } else if (url.pathname.endsWith("/events")) {
      streams++;
      if (streams === 1) await route.fulfill({ contentType: "text/event-stream", body: 'id: 1\nevent: stage\ndata: {"job_id":"job_123","seq":1,"type":"stage","stage":"collect","status":"running"}\n\n' });
      else {
        expect(url.searchParams.get("after")).toBe("1");
        await route.fulfill({ contentType: "text/event-stream", body: 'id: 2\nevent: final\ndata: {"job_id":"job_123","seq":2,"type":"final","stage":"finalize","status":"complete"}\n\n' });
      }
    } else if (url.pathname.endsWith(".pdf")) {
      expect(url.searchParams.get("ticker")).toBe("HOLD");
      await route.fulfill({ contentType: "application/pdf", body: "%PDF-1.4\nFixture only" });
    } else {
      reads++;
      await route.fulfill({ json: reads === 1 ? job : { ...job, status: "complete", result, seq: 2 } });
    }
  });
  await page.goto("/");
  await page.getByText("Workspace access", { exact: true }).click();
  await page.locator('input[type="password"]').fill("browser-fixture-key");
  await page.getByRole("button", { name: "Custom research", exact: true }).click();
  await page.getByLabel("Company ticker", { exact: true }).fill("HOLD");
  await page.getByLabel("Question", { exact: true }).fill("What was quarterly revenue?");
  await page.getByRole("button", { name: "Start research", exact: true }).click();
  await expect(page.getByRole("heading", { name: "HOLD · complete" })).toBeVisible();
  await expect(page.locator('section[aria-label="Research progress"]')).toHaveCount(0);
  await page.getByText("Tool outcomes", { exact: true }).click();
  await expect(page.getByText(/Estimated OpenAI cost|usage incomplete|0\.01234/)).toHaveCount(0);
  await page.getByText("Source excerpt ·", { exact: false }).click();
  await expect(page.getByRole("link", { name: "Open source" })).toHaveAttribute("href", "https://example.test/filing");
  await expect(page.getByText("c1 · supported · numeric match")).toBeVisible();
  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download cited research PDF" }).click();
  expect((await downloadPromise).suggestedFilename()).toBe("HOLD_research.pdf");
  expect(submissions).toBe(1); expect(streams).toBe(2);
  await page.setViewportSize({ width: 375, height: 812 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("standard report preserves visual sections and explicitly labels unverified output", async ({ page }) => {
  const report = { ticker: "HOLD", asof: "2024-11-15", status: "partial", report_id: "report_snapshot", company: { name: "Fixture Holdings" },
    metrics: {}, filing: {}, sections: [], _errors: [{ step: "financial_snapshot", error_type: "HTTPError", http_status: 402, message: "Stage unavailable." }],
    _timings_ms: { report_total: 24500, llm: 47700 },
    verification: { enabled: false, status: "not_run" }, cache_status: "miss" };
  const job = { id: "report_job", kind: "report", status: "partial", seq: 1, result: report, expires: 2556057600 };
  await page.route("**/mock-api/**", route => route.request().url().includes("/events") ? route.fulfill({ contentType: "text/event-stream", body: 'id: 1\nevent: final\ndata: {"seq":1,"job_id":"report_job","type":"final","stage":"finalize","status":"partial"}\n\n' }) : route.fulfill({ json: job }));
  await page.goto("/");
  await page.getByPlaceholder("Enter ticker (e.g., MSFT)").fill("HOLD");
  await page.getByRole("button", { name: /Generate Report/ }).click();
  await expect(page.getByRole("heading", { name: "Fixture Holdings" })).toBeVisible();
  await expect(page.getByText(/AI-generated analysis; claims have not been independently verified/)).toBeVisible();
  await expect(page.getByRole("button", { name: /Download PDF One-Pager/ })).toBeVisible();
  await expect(page.locator('section[aria-label="Research progress"]')).toHaveCount(0);
  await expect(page.getByText(/Recent stages|retained until|Reconnect to job|verification pending/)).toHaveCount(0);
  await expect(page.getByText(/FMP requires a subscription that includes this data/)).toBeVisible();
  await expect(page.getByText(/Some financial metrics are missing/)).toBeVisible();
  await expect(page.getByText("Report prepared in 24.5 seconds.")).toBeVisible();
  await expect(page.getByText(/financial_snapshot · HTTPError/)).not.toBeVisible();
  await page.getByText("Technical details", { exact: true }).click();
  await expect(page.getByText(/financial_snapshot · HTTPError · HTTP 402/)).toBeVisible();
});

test("a network drop affecting both events and status recovers without resubmission", async ({ page }) => {
  let submissions = 0, streams = 0, reads = 0;
  const job = { id: "recover_job", kind: "research", status: "running", seq: 0, expires: 2556057600, result: null };
  const result = { ticker: "HOLD", as_of: "2024-11-15", status: "abstained", answer: "No supported answer.", claims: [], evidence: [], errors: [], tools: [], clarifications: [], telemetry: {} };
  await page.route("**/mock-api/**", async route => {
    if (route.request().method() === "POST") { submissions++; await route.fulfill({ status: 202, json: job }); }
    else if (route.request().url().includes("/events")) {
      streams++;
      if (streams === 1) await route.abort();
      else await route.fulfill({ contentType: "text/event-stream", body: 'id: 1\nevent: final\ndata: {"seq":1,"job_id":"recover_job","type":"final","stage":"finalize","status":"abstained"}\n\n' });
    } else {
      reads++;
      if (reads === 1) await route.abort();
      else await route.fulfill({ json: { ...job, status: "abstained", result, seq: 1 } });
    }
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Custom research", exact: true }).click();
  await page.getByLabel("Company ticker", { exact: true }).fill("HOLD");
  await page.getByLabel("Question", { exact: true }).fill("What risks are disclosed?");
  await page.getByRole("button", { name: "Start research", exact: true }).click();
  await expect(page.getByRole("heading", { name: "HOLD · abstained" })).toBeVisible();
  expect(submissions).toBe(1); expect(streams).toBe(2);
});

test("failed requests keep a helpful message without exposing internal job details", async ({ page }) => {
  const job = { id: "failed_job", kind: "report", status: "failed", seq: 1, result: null, expires: 2556057600 };
  await page.route("**/mock-api/**", route => route.request().url().includes("/events") ? route.fulfill({ contentType: "text/event-stream", body: 'id: 1\nevent: error\ndata: {"job_id":"failed_job","seq":1,"type":"error","stage":"queue","status":"failed"}\n\n' }) : route.fulfill({ json: job }));
  await page.goto("/");
  await page.getByPlaceholder("Enter ticker (e.g., MSFT)").fill("HOLD");
  await page.getByRole("button", { name: /Generate Report/ }).click();
  await expect(page.getByRole("alert").filter({ hasText: "We couldn’t finish this request" })).toBeVisible();
  await expect(page.getByText(/failed_job|retained until|Recent stages/)).toHaveCount(0);
});

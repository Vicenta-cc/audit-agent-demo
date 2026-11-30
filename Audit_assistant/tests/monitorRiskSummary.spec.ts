import { expect, test } from "@playwright/test";
import { computeTaskStats, mapJobsToMonitorTasks } from "../src/services/jobs";
import type { AuditResult, RawJob } from "../src/types/jobs";
import { activateAuthenticatedUser } from "../src/services/apiClient";

const oldJob: RawJob = {
  id: "old", status: "completed", platform: "dy",
  task_stats: { ingested_count: 1400, completed_analysis_count: 1280, queued_analysis_count: 80,
    analyzing_count: 10, failed_analysis_count: 30, pending_analysis_count: 110 },
  risk_summary: { status: "risk", risk_count: 1200, review_count: 80, high_count: 1100, medium_count: 100, low_count: 0 }
};

test("full monitor totals survive latest 100 from another job and preserve pending semantics", () => {
  const latest: AuditResult[] = Array.from({ length: 100 }, (_, id) => ({ id, job_id: "new", decision: "reject", risk_level: "high" }));
  const [task] = mapJobsToMonitorTasks([oldJob], latest);
  expect(task.metrics).toEqual({ crawled: 1400, analyzed: 1280, waiting: 90, failed: 30, outputs: 1200, highRisk: 1100 });
  expect(task.recentOutputs).toHaveLength(0);
  expect(computeTaskStats([task]).confirmedRiskCount).toBe(1200);
});

test("missing aggregate remains unknown instead of taking zero or sampled risks", () => {
  const [task] = mapJobsToMonitorTasks([{ ...oldJob, risk_summary: undefined }], [
    { id: 1, job_id: "old", decision: "reject", risk_level: "high" }
  ]);
  expect(task.metrics.outputs).toBeNull();
  expect(task.metrics.highRisk).toBeNull();
  expect(computeTaskStats([task]).confirmedRiskCount).toBeNull();

});

test("review-only results are not confirmed risks and empty jobs have known zero", () => {
  const [task] = mapJobsToMonitorTasks([{ ...oldJob, risk_summary: {
    status: "review", risk_count: 0, review_count: 1, high_count: 0, medium_count: 0, low_count: 0
  } }], [{ job_id: "old", decision: "review", risk_level: "low" }]);
  expect(task.metrics.outputs).toBe(0);
  expect(task.recentOutputs).toHaveLength(0);
  expect(computeTaskStats([task]).confirmedRiskCount).toBe(0);
  expect(computeTaskStats([]).confirmedRiskCount).toBe(0);
});


test("account changes clear both old and current monitor caches", () => {
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const values = new Map<string, string>([
    ["xhs-audit-active-user-id:v1", "alice"],
    ["saasv2:monitor-tasks:snapshot:v1", "old"],
    ["saasv2:monitor-tasks:snapshot:v2", "current"],
    ["unrelated", "preserve"]
  ]);
  const storage = {
    get length() { return values.size; },
    key: (index: number) => [...values.keys()][index] ?? null,
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value); },
    removeItem: (key: string) => { values.delete(key); }
  };
  Object.defineProperty(globalThis, "window", { configurable: true, value: { sessionStorage: storage } });
  try {
    activateAuthenticatedUser("bob");
    expect(values.has("saasv2:monitor-tasks:snapshot:v1")).toBe(false);
    expect(values.has("saasv2:monitor-tasks:snapshot:v2")).toBe(false);
    expect(values.get("unrelated")).toBe("preserve");
  } finally {
    if (previousWindow) Object.defineProperty(globalThis, "window", previousWindow);
    else Reflect.deleteProperty(globalThis, "window");
  }
});

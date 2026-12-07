import { test, expect } from "@playwright/test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { normalizeComments, matchesCommentRisk, CommentRiskBadge } from "../src/features/task-outputs/TaskOutputDetailPage";

test("confirmed child remains risky and failed; legacy failed high stays pending", () => {
  for (const level of ["high", "medium"] as const) {
    const base = { comment_id: "c", content: "example", audit_status: "failed", risk_level: "high", risk_score: 90 };
    const [trusted, legacy, mismatch] = normalizeComments([
      { ...base, media_contract_version: "comment-media-v1", findings: [{ comment_id: "c", audit_status: "completed", evidence_id: "comment:c/finding:1", rule_id: "r", risk_level: level }] },
      base, { ...base, media_contract_version: "unknown" }
    ]);
    expect(matchesCommentRisk(trusted, level)).toBe(true);
    expect(matchesCommentRisk(trusted, "failed")).toBe(true);
    const badge = renderToStaticMarkup(<CommentRiskBadge comment={trusted} />);
    expect(badge).toContain("审核失败");
    expect(badge).toContain(level === "high" ? "90分" : "60分");
    for (const row of [legacy, mismatch]) {
      expect(row.riskScore).toBeNull();
      expect(matchesCommentRisk(row, "high")).toBe(false);
      expect(matchesCommentRisk(row, "failed")).toBe(true);
    }
  }
});

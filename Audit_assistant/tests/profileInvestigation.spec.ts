import { expect, test } from "@playwright/test";
import { commentProfileUrl } from "../src/services/focusUsers";
import { createProfileInvestigation } from "../src/services/investigationCreation";

test("profile entries use workspace creation and an editable prompt without submitting analysis", async () => {
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const previousFetch = globalThis.fetch;
  Object.defineProperty(globalThis, "window", { configurable: true, value: { XHS_AUDIT_API_BASE: "https://example.invalid" } });
  const calls: Record<string, unknown>[] = [];
  let status = 201;
  let verified = { id: "focus-main", display_name: "服务端账号", profile_url: "https://www.douyin.com/user/canonical-main" };
  globalThis.fetch = async (url, options) => {
    expect(String(url)).toBe("https://example.invalid/api/investigation-workspaces");
    expect(options?.method).toBe("POST");
    const request = JSON.parse(String(options?.body));
    calls.push(request);
    return new Response(JSON.stringify(status === 201 ? { workspace_session_id: `workspace-${calls.length}`,
      monitored_target: request.monitored_user_id ? verified : request.profile_target ? { id: request.profile_target.profile_url, ...request.profile_target } : null } : { detail: "服务暂不可用" }), { status });
  };
  try {
    const commenter = { name: "同名用户", platform: "dy", profileUrl: "https://www.douyin.com/user/comment-a?from=post" };
    const first = await createProfileInvestigation(commenter);
    expect(first.prompt).toBe("请调查「同名用户」的抖音主页：https://www.douyin.com/user/comment-a");
    expect(calls[0]).toEqual({ workspace_key: "", profile_target: { display_name: "同名用户", profile_url: "https://www.douyin.com/user/comment-a" } });
    // A relation id must never be sent as the parent monitored user's id.
    const related = await createProfileInvestigation({ ...commenter, platform: "抖音", profileUrl: "https://www.douyin.com/user/comment-b" });
    expect(related.prompt).toContain("/user/comment-b");
    expect(related.workspace.workspace_session_id).not.toBe(first.workspace.workspace_session_id);
    expect(calls[1]).toEqual({ workspace_key: "", profile_target: { display_name: "同名用户", profile_url: "https://www.douyin.com/user/comment-b" } });
    const focused = await createProfileInvestigation({ ...commenter, monitoredUserId: "focus-main" });
    expect(calls[2]).toEqual({ workspace_key: "", monitored_user_id: "focus-main" });
    expect(focused.prompt).toBe("请调查「服务端账号」的抖音主页：https://www.douyin.com/user/canonical-main");
    for (const profileUrl of ["", "https://example.com/user/other", "javascript:alert(1)", "https://www.douyin.com/user/12345"]) {
      await expect(createProfileInvestigation({ ...commenter, profileUrl })).rejects.toThrow("缺少可用");
    }
    await expect(createProfileInvestigation({ ...commenter, platform: "xhs" })).rejects.toThrow("仅支持");
    expect(calls).toHaveLength(3);
    status = 503;
    await expect(createProfileInvestigation(commenter)).rejects.toThrow("服务暂不可用");
    status = 201;
    expect((await createProfileInvestigation(commenter)).prompt).toContain("comment-a");
    verified = { ...verified, id: "wrong-owner-target" };
    await expect(createProfileInvestigation({ ...commenter, monitoredUserId: "focus-main" })).rejects.toThrow("未返回当前账号");
    expect((await createProfileInvestigation()).prompt).toBe("");
    expect(calls.at(-1)).toEqual({ workspace_key: "" });
  } finally {
    globalThis.fetch = previousFetch;
    if (previousWindow) Object.defineProperty(globalThis, "window", previousWindow);
    else Reflect.deleteProperty(globalThis, "window");
  }
});


test("comment links reuse canonical profile validation and support sec_uid-only records", () => {
  expect(commentProfileUrl({ sec_uid: "sec-comment-a" })).toBe("https://www.douyin.com/user/sec-comment-a");
  expect(commentProfileUrl({ sec_uid: "sec-comment-a", profile_url: "https://www.douyin.com/user/wrong-user" })).toContain("/sec-comment-a");
  expect(commentProfileUrl({ profile_url: "https://example.com/user/invalid", user_url: "https://www.douyin.com/user/sec-fallback?from=comment" })).toBe("https://www.douyin.com/user/sec-fallback");
  for (const sec_uid of ["12345", "none", "../sec-fake", "sec-fake?query", ""]) expect(commentProfileUrl({ sec_uid })).toBe("");
  expect(commentProfileUrl({ profile_url: "javascript:alert(1)" })).toBe("");
});

import { expect, test } from "@playwright/test";
import { addPublisherToFocusUsers } from "../src/services/jobs";

test("publisher entry sends the source result ID and selected topic and propagates errors for retry", async () => {
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const previousFetch = globalThis.fetch;
  const calls: RequestInit[] = [];
  Object.defineProperty(globalThis, "window", { configurable: true, value: { XHS_AUDIT_API_BASE: "https://example.invalid" } });
  let status = 503;
  globalThis.fetch = async (url, options) => {
    expect(String(url)).toBe("https://example.invalid/api/monitored-users/from-audit-result");
    calls.push(options!);
    return new Response(JSON.stringify(status === 200 ? { item: { id: "publisher-1" }, folder: { id: "topic-1", title: "文旅" } } : { detail: "服务暂不可用" }), { status });
  };
  try {
    await expect(addPublisherToFocusUsers(46, "文旅")).rejects.toThrow("服务暂不可用");
    status = 200;
    await expect(addPublisherToFocusUsers(46, "文旅")).resolves.toEqual({ monitored_user_id: "publisher-1", folder: { id: "topic-1", title: "文旅" } });
    expect(calls).toHaveLength(2);
    expect(calls[1].method).toBe("POST");
    expect(JSON.parse(String(calls[1].body))).toEqual({ audit_result_id: 46, topic_title: "文旅" });
    await expect(addPublisherToFocusUsers(NaN, "文旅")).rejects.toThrow("缺少有效的审核结果编号");
    expect(calls).toHaveLength(2);
    globalThis.fetch = async () => new Response(JSON.stringify({ item: {} }));
    await expect(addPublisherToFocusUsers(46, "文旅")).rejects.toThrow("未取得重点用户编号");
  } finally {
    globalThis.fetch = previousFetch;
    if (previousWindow) Object.defineProperty(globalThis, "window", previousWindow);
    else Reflect.deleteProperty(globalThis, "window");
  }
});

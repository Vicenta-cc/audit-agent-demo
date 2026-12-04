import { expect, test } from "@playwright/test";
import { buildOcrText } from "../src/features/task-outputs/recognitionText";

test("all no-risk OCR text is retained, including repeated frames and zero timestamps", () => {
  const result = buildOcrText({ risk_level: "none", video_results: [{ ocr_metrics: { enabled: true }, timeline_frames: [
    { timestamp: 0, ocr_text: "普通路牌", ocr_engine: "test" },
    { timestamp: "2.5", ocr_text: "普通路牌", ocr_engine: "test" },
    { timestamp: 3661, ocr_text_zh: "仅有译文" }
  ] }] });
  expect(result.entries).toHaveLength(3);
  expect(result.entries.map(row => row.label)).toEqual(["00:00", "00:02", "01:01:01"]);
  expect(result.entries.map(row => row.source)).toEqual(["普通路牌", "普通路牌", ""]);
  expect(result.entries[2].translation).toBe("仅有译文");
  expect(result.preview).toBe("00:00 · 普通路牌");
});

test("disabled OCR is not mistaken for a successfully empty frame just because engine is saved", () => {
  const result = buildOcrText({ video_results: [{ ocr_metrics: { enabled: false }, timeline_frames: [
    { timestamp: 0, ocr_engine: "qwen", ocr_text: "" }, { timestamp: 2, ocr_engine: "qwen" }
  ] }] });
  expect(result.entries).toHaveLength(1);
  expect(result.entries[0].message).toBe("本次未执行文字识别");
  expect(result.preview).toBe("本次未执行文字识别");
});

test("completed empty, missing records, failure, and partial text remain distinct", () => {
  const result = buildOcrText({ video_results: [{ ocr_metrics: { enabled: true }, timeline_frames: [
    { timestamp: 0, ocr_engine: "qwen" },
    { timestamp: 2 },
    { timestamp: 4, ocr_error: "secret internal path" },
    { timestamp: 6, ocr_error: "secret provider response", ocr_text: "保留下来的文字" }
  ] }] });
  expect(result.entries.map(row => row.message)).toEqual([
    "未识别到文字", "暂无识别结果", "文字识别失败，结果可能不完整", "文字识别失败，结果可能不完整"
  ]);
  expect(result.entries[3].source).toBe("保留下来的文字");
  expect(JSON.stringify(result)).not.toContain("secret");
});

test("legacy engine metadata and absent times do not fabricate successful OCR or zero seconds", () => {
  const result = buildOcrText({ video_results: [{ timeline_frames: [{ ocr_engine: "qwen" }, { timestamp: null, ocr_text: "老记录" }] }] });
  expect(result.entries[0]).toMatchObject({ label: "时间未知", message: "暂无识别结果" });
  expect(result.entries[1]).toMatchObject({ label: "时间未知", source: "老记录" });
});

test("image OCR is independent of disabled video OCR and preserves translations", () => {
  const result = buildOcrText({ image_analyses: [
    { index: 0, ocr_text: "图片原文", ocr_text_zh: "图片译文" }, { index: 1, ocr_text: "" },
    { index: 2, ocr_text: "部分原文", ocr_error: "internal failure" }
  ], video_results: [{ ocr_metrics: { enabled: false }, timeline_frames: [] }] });
  expect(result.entries[0]).toMatchObject({ label: "图片 1", source: "图片原文", translation: "图片译文", message: "" });
  expect(result.entries[1].message).toBe("暂无识别结果");
  expect(result.entries[2].source).toBe("部分原文");
  expect(result.entries[3].message).toBe("本次未执行文字识别");
});

test("raw records win over mirrored index content even when raw arrays are empty", () => {
  const result = buildOcrText({ image_analyses: [], video_results: [{ timeline_frames: [] }],
    timeline_frames: [{ ocr_text: "top-level mirror" }],
    evidence_index: { image_units: [{ ocr_text: "image mirror" }], timeline_frames: [{ ocr_text: "frame mirror" }] }
  });
  expect(result.entries).toHaveLength(1);
  expect(JSON.stringify(result)).not.toContain("mirror");
  expect(buildOcrText({ timeline_frames: [], evidence_index: { timeline_frames: [{ ocr_text: "mirror" }] } }).entries).toEqual([]);
});

test("older saved index records are available without appending risk-only evidence", () => {
  const result = buildOcrText({ evidence_index: { image_units: [{ index: 0, ocr_text: "原图文字" }], timeline_frames: [{ timestamp: 5, ocr_text: "旧帧文字" }] },
    evidence_items: [{ primary_modality: "ocr", ocr_text: "风险摘录，不是全文" }] });
  expect(result.entries.map(row => row.source)).toEqual(["原图文字", "旧帧文字"]);
  expect(JSON.stringify(result)).not.toContain("风险摘录");
});

test("multiple videos are labeled independently and support saved track enablement", () => {
  const result = buildOcrText({ video_results: [
    { index: 0, ocr_track: { metrics: { enabled: true } }, timeline_frames: [{ timestamp: 0, ocr_engine: "qwen" }] },
    { index: 2, timeline_frames: [{ timestamp: 0, ocr_text: "另一视频" }] }
  ] });
  expect(result.entries.map(row => row.label)).toEqual(["视频 1 · 00:00", "视频 3 · 00:00"]);
  expect(result.entries[0].message).toBe("未识别到文字");
  const legacy = buildOcrText({ timeline_frames: [{ video_index: 0, timestamp: 1, ocr_text: "甲" }, { video_index: 1, timestamp: 2, ocr_text: "乙" }] });
  expect(legacy.entries.map(row => row.label)).toEqual(["视频 1 · 00:01", "视频 2 · 00:02"]);
  const index = buildOcrText({ evidence_index: { timeline_frames: [
    { video_source: "video:1", timestamp: 0, ocr_text: "甲" },
    { video_source: "video:3", timestamp: 0, ocr_text: "乙" }
  ] } });
  expect(index.entries.map(row => row.label)).toEqual(["视频 1 · 00:00", "视频 3 · 00:00"]);
});

test("empty and translation-only previews are explicit", () => {
  expect(buildOcrText({})).toEqual({ entries: [], emptyMessage: "暂无保存的 OCR 识别结果", preview: "暂无保存的 OCR 识别结果" });
  expect(buildOcrText({ image_analyses: [{ ocr_text_zh: "译文" }] }).preview).toBe("图片 1 · 译文");
});


test("mixed raw and legacy video payloads choose a representation per video", () => {
  const result = buildOcrText({ video_results: [
    { index: 0, timeline_frames: [{ timestamp: 0, ocr_text: "原始视频一" }] },
    { index: 1 }, { index: 2, timeline_frames: [] }
  ], evidence_index: { timeline_frames: [
    { video_source: "video:1", timestamp: 0, ocr_text: "重复视频一" },
    { source: "video:2/frame:f0001", timestamp: 2, ocr_text: "保存的视频二" },
    { video_source: "video:3", timestamp: 3, ocr_text: "空数组不回填" }
  ] } });
  expect(result.entries.map(row => row.source)).toEqual(["原始视频一", "保存的视频二", ""]);
  expect(result.entries[1].label).toBe("视频 2 · 00:02");
});

test("successful empty image OCR differs from unknown or failed saved results", () => {
  const result = buildOcrText({ image_analyses: [
    { ocr_text: "", ocr_engine: "qwen", ocr_error: "" },
    { ocr_text: "", ocr_engine: "qwen" },
    { ocr_text: "", ocr_engine: "qwen", ocr_error: "private provider error" }
  ] });
  expect(result.entries.map(row => row.message)).toEqual(["未识别到文字", "暂无识别结果", "文字识别失败，结果可能不完整"]);
  expect(buildOcrText({ evidence_index: { image_units: [{ ocr_engine: "qwen", ocr_text: "" }] } }).entries[0].message).toBe("暂无识别结果");
});

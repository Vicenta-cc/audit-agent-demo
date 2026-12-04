import type { AuditMediaAsset, AuditResult } from "../../types/jobs";
import { formatEvidenceTime } from "./evidenceTime";

export interface OcrTextEntry {
  id: string;
  label: string;
  source: string;
  translation: string;
  message: string;
}

export interface OcrTextView {
  entries: OcrTextEntry[];
  emptyMessage: string;
  preview: string;
}

const text = (value: unknown): string => typeof value === "string" ? value.trim() : "";
const ordinal = (value: unknown, fallback: number): number =>
  typeof value === "number" && Number.isInteger(value) && value >= 0 ? value + 1 : fallback;

function recognizedText(item: { ocr_text?: string; ocr_text_zh?: string; ocr_error?: string }) {
  return {
    source: text(item.ocr_text),
    translation: text(item.ocr_text_zh),
    message: text(item.ocr_error) ? "文字识别失败，结果可能不完整" : ""
  };
}

// Raw recognition records are independent of risk evidence. Select a single
// representation instead of concatenating its mirrored evidence-index copy.
export function buildOcrText(result: AuditResult): OcrTextView {
  const entries: OcrTextEntry[] = [];
  const images = result.image_analyses ?? result.evidence_index?.image_units ?? [];
  images.forEach((image, index) => {
    const content = recognizedText(image);
    entries.push({
      id: `image-${index}`,
      label: `图片 ${ordinal(image.index, index + 1)}`,
      ...content,
      // Unlike video scanning, the image OCR path exits before recording an
      // engine when disabled. Require its explicit error field too: the older
      // evidence-index mirror omits OCR errors and cannot prove completion.
      message: content.message || (!content.source && !content.translation
        ? text(image.ocr_engine) && "ocr_error" in image && image.ocr_error === ""
          ? "未识别到文字" : "暂无识别结果"
        : "")
    });
  });

  const videos = result.video_results || [];
  const addFrames = (frames: AuditMediaAsset[], videoIndex: number, multiple: boolean, enabled?: boolean) => {
    const videoLabel = `视频 ${videoIndex}`;
    if (enabled === false && !frames.some(frame => text(frame.ocr_text) || text(frame.ocr_text_zh))) {
      entries.push({ id: `video-${videoIndex}`, label: videoLabel, source: "", translation: "", message: "本次未执行文字识别" });
      return;
    }
    if (!frames.length) {
      entries.push({ id: `video-${videoIndex}`, label: videoLabel, source: "", translation: "", message: "暂无识别结果" });
      return;
    }
    frames.forEach((frame, index) => {
      const content = recognizedText(frame);
      const time = formatEvidenceTime(frame.timestamp);
      const message = content.message || (content.source || content.translation ? "" : enabled === false
        ? "本次未执行文字识别"
        : enabled === true && text(frame.ocr_engine) ? "未识别到文字" : "暂无识别结果");
      entries.push({
        id: `video-${videoIndex}-frame-${index}`,
        label: `${multiple ? `${videoLabel} · ` : ""}${time === "--" ? "时间未知" : time}`,
        ...content,
        message
      });
    });
  };

  // Select raw or saved-index frames per video, never both. An explicit []
  // is authoritative; an absent array can use that video's older saved copy.
  const fallbackGroups = new Map<number, AuditMediaAsset[]>();
  const fallbackFrames = result.timeline_frames ?? result.evidence_index?.timeline_frames ?? [];
  fallbackFrames.forEach(frame => {
    const savedVideo = /^video:([1-9]\d*)$/.exec(text(frame.video_source))
      || /^video:([1-9]\d*)\//.exec(text(frame.source));
    const number = ordinal(frame.video_index, savedVideo ? Number(savedVideo[1]) : 1);
    const group = fallbackGroups.get(number) || [];
    group.push(frame);
    fallbackGroups.set(number, group);
  });
  if (videos.length) {
    videos.forEach((video, index) => {
      const number = ordinal(video.index, index + 1);
      addFrames(video.timeline_frames ?? fallbackGroups.get(number) ?? [], number, videos.length > 1,
        video.ocr_metrics?.enabled ?? video.ocr_track?.metrics?.enabled);
    });
  } else {
    fallbackGroups.forEach((frames, number) => addFrames(frames, number, fallbackGroups.size > 1));
  }

  const emptyMessage = "暂无保存的 OCR 识别结果";
  const firstText = entries.find(entry => entry.source || entry.translation);
  const preview = firstText ? `${firstText.label} · ${firstText.source || firstText.translation}`
    : entries[0]?.message || emptyMessage;
  return { entries, emptyMessage, preview };
}

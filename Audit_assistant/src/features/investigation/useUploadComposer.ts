import { useEffect, useRef, useState } from "react";
import { uploadInvestigationAttachment } from "../../services/investigationCreation";
import type { UploadedAttachment } from "../../types/investigationCreation";

export interface PendingUpload {
  key: string;
  sessionId: string;
  file: File;
  status: "queued" | "uploading" | "ready" | "failed";
  attachment?: UploadedAttachment;
  error?: string;
  retryable?: boolean;
}

// Files stay in the parent while navigating between conversations. Nothing is
// persisted in browser storage; sent files are recovered from authorized messages.
export function useUploadComposer(owner: unknown) {
  const [items, setItems] = useState<PendingUpload[]>([]);
  const itemsRef = useRef(items);
  const controllers = useRef(new Map<string, AbortController>());
  const alive = useRef(true);
  const generation = useRef(0);
  const update = (change: (current: PendingUpload[]) => PendingUpload[]) => {
    if (!alive.current) return;
    itemsRef.current = change(itemsRef.current);
    setItems(itemsRef.current);
  };
  useEffect(() => {
    alive.current = true;
    generation.current++;
    update(() => []);
    return () => {
      alive.current = false;
      generation.current++;
      controllers.current.forEach(controller => controller.abort());
      controllers.current.clear();
      itemsRef.current = [];
    };
  }, [owner]);

  useEffect(() => {
    for (const item of itemsRef.current) {
      if (controllers.current.size >= 2) break;
      if (item.status !== "queued" || controllers.current.has(item.key)) continue;
      const controller = new AbortController();
      const currentGeneration = generation.current;
      controllers.current.set(item.key, controller);
      update(current => current.map(entry => entry.key === item.key ? { ...entry, status: "uploading" } : entry));
      void uploadInvestigationAttachment(item.sessionId, item.file, item.key, controller.signal)
        .then(attachment => {
          if (controller.signal.aborted || generation.current !== currentGeneration) return;
          update(current => current.map(entry => entry.key === item.key ? { ...entry, attachment, status: "ready" } : entry));
        }).catch(error => {
          if (controller.signal.aborted || generation.current !== currentGeneration) return;
          update(current => current.map(entry => entry.key === item.key ? {
            ...entry, status: "failed", retryable: true, error: error instanceof Error ? error.message : "上传失败，请重试"
          } : entry));
        }).finally(() => {
          if (controllers.current.get(item.key) === controller) controllers.current.delete(item.key);
          if (generation.current === currentGeneration) update(current => [...current]);
        });
    }
  }, [items]);

  const remove = (keys: string[]) => {
    keys.forEach(key => { controllers.current.get(key)?.abort(); controllers.current.delete(key); });
    update(current => current.filter(item => !keys.includes(item.key)));
  };
  return {
    items,
    get: (sessionId: string) => itemsRef.current.filter(item => item.sessionId === sessionId),
    add: (sessionId: string, files: File[]) => update(current => [...current, ...files.map(file => {
      const video = /\.(mp4|mov)$/i.test(file.name) || file.type.startsWith("video/");
      const supported = /\.(jpe?g|png|webp|mp4|mov)$/i.test(file.name);
      const error = !supported ? "请选择 JPEG、PNG、WebP 图片或 MP4、MOV 视频"
        : file.size > (video ? 1024 : 50) * 1024 * 1024 ? (video ? "视频不能超过 1 GiB" : "图片不能超过 50 MiB") : undefined;
      return { key: crypto.randomUUID(), sessionId, file, status: error ? "failed" as const : "queued" as const, retryable: !error, error };
    })]),
    retry: (key: string) => update(current => current.map(item => item.key === key && item.status === "failed" && item.retryable ? { ...item, status: "queued", error: undefined } : item)),
    remove,
    clear: (sessionId: string) => remove(itemsRef.current.filter(item => item.sessionId === sessionId).map(item => item.key))
  };
}

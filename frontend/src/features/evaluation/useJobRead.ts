import { useEffect, useState } from "react";
import { apiGet, ApiError } from "../../shared/api";

type Read<T> = { url: string; data?: T; updated?: number; error?: string };

export function useJobRead<T>(url: string, interval: number, revision: string | number = 0) {
  const [last, setLast] = useState<Read<T>>();
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let busy = false;
    async function read() {
      clearTimeout(timer);
      if (busy || document.hidden || controller.signal.aborted) return;
      busy = true;
      let nextInterval = interval;
      try {
        const data = await apiGet<T>(url, controller.signal);
        if (controller.signal.aborted) return;
        if (data && typeof data === "object" && "state" in data && data.state === "unavailable") {
          throw new Error("unavailable");
        }
        setLast({ url, data, updated: Date.now() });
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
          nextInterval = 0;
          setLast({ url, error: error.status === 404 ? "所选作业或文件不存在。" : "没有权限读取此内容。" });
          return;
        }
        nextInterval = interval || 5000;
        setLast(previous => ({ ...(previous?.url === url ? previous : {}), url, error: "读取暂时失败，将自动重试。" }));
      } finally {
        busy = false;
        if (!controller.signal.aborted && !document.hidden && nextInterval) {
          timer = setTimeout(read, nextInterval);
        }
      }
    }
    void read();
    document.addEventListener("visibilitychange", read);
    return () => {
      controller.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", read);
    };
  }, [url, interval, revision]);
  return last?.url === url ? last : undefined;
}

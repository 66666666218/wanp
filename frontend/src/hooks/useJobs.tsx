import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { api } from "../api";
import type { Job } from "../types";

interface JobCtx {
  job: Job | null;
  running: boolean;
  dismissed: boolean;
  dismiss: () => void;
  refresh: () => void;
}

const Ctx = createContext<JobCtx>({
  job: null,
  running: false,
  dismissed: false,
  dismiss: () => {},
  refresh: () => {},
});

const KIND_LABEL: Record<string, string> = {
  rewrite: "洗稿",
  decide: "智能决策出稿",
  push_all: "批量投草稿",
  nurture: "养号稿",
  merge_today: "每日合并多图文",
};

export function kindLabel(k: string): string {
  return KIND_LABEL[k] || k;
}

export function JobProvider({ children }: { children: ReactNode }) {
  const [job, setJob] = useState<Job | null>(null);
  const [dismissed, setDismissed] = useState(false);
  const timer = useRef<number | null>(null);
  const alive = useRef(true);
  const lastId = useRef<string | null>(null);

  const poll = useCallback(async () => {
    try {
      const r = await api.jobs(1);
      const cur = r.running ?? r.items[0] ?? null;
      if (!alive.current) return;
      // 换了新任务就重新展开浮层 —— 不能放在 setState updater 里做副作用
      if (cur && cur.id !== lastId.current) {
        lastId.current = cur.id;
        setDismissed(false);
      }
      setJob(cur);
      timer.current = window.setTimeout(poll, r.running ? 1200 : 4000);
    } catch {
      timer.current = window.setTimeout(poll, 5000);
    }
  }, []);

  useEffect(() => {
    alive.current = true;
    poll();
    return () => {
      alive.current = false;
      if (timer.current) window.clearTimeout(timer.current);
    };
  }, [poll]);

  const refresh = useCallback(() => {
    if (timer.current) window.clearTimeout(timer.current);
    poll();
  }, [poll]);

  const running = job?.state === "running" || job?.state === "queued";

  return (
    <Ctx.Provider value={{ job, running, dismissed, dismiss: () => setDismissed(true), refresh }}>
      {children}
    </Ctx.Provider>
  );
}

export function useJob(): JobCtx {
  return useContext(Ctx);
}

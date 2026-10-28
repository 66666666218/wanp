import { useEffect, useRef, useState } from "react";
import { kindLabel, useJob } from "../hooks/useJobs";
import { Meter } from "./ui";

export default function JobDock() {
  const { job, running, dismissed, dismiss } = useJob();
  const [min, setMin] = useState(false);
  const logRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = logRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [job?.logs.length]);

  if (!job || dismissed) return null;

  const stale = !running && job.finished_at > 0 && Date.now() / 1000 - job.finished_at > 900;
  if (stale) return null;

  const ok = job.state === "done";
  const failed = job.state === "error";

  return (
    <div className={`job-dock${min ? " min" : ""}`}>
      <div className="job-dock-head" onClick={() => setMin((v) => !v)}>
        <span className={`tag ${ok ? "ok" : failed ? "err" : "info"}`}>
          {ok ? "完成" : failed ? "失败" : running ? "进行中" : job.state}
        </span>
        <span className="st">{kindLabel(job.kind)}</span>
        <span style={{ flex: 1 }} />
        <button
          className="x-btn"
          onClick={(e) => {
            e.stopPropagation();
            dismiss();
          }}
          title="收起"
        >
          ×
        </button>
      </div>

      {!min && (
        <div className="job-dock-body">
          <div className="meter" style={{ marginBottom: 6 }}>
            <span style={{ color: "var(--muted)", fontSize: 12 }}>
              {job.total > 0 ? `${job.done}/${job.total}` : ""}
            </span>
            <Meter value={job.percent} />
            <span style={{ fontSize: 12 }}>{job.percent}%</span>
          </div>
          <div style={{ fontSize: 12.5, color: failed ? "var(--danger)" : "var(--muted)" }}>
            {failed ? job.error : job.message}
          </div>

          {ok && job.result && Object.keys(job.result).length > 0 && (
            <div style={{ fontSize: 12, marginTop: 8, color: "var(--green-dark)" }}>
              {String(
                (job.result as Record<string, unknown>).note ??
                  `出稿 ${(job.result as Record<string, unknown>).articles ?? 0} 篇 / ` +
                    `${(job.result as Record<string, unknown>).tasks ?? 0} 版` +
                    ((job.result as Record<string, unknown>).pushed ? " · 已投草稿" : ""),
              )}
            </div>
          )}

          {job.logs.length > 0 && (
            <div className="job-logs" ref={logRef}>
              {job.logs.map((l, i) => (
                <div key={i}>{l}</div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

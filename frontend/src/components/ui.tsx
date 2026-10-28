import type { ReactNode } from "react";
import type { Factor } from "../types";

export function Tag({ kind = "", children }: { kind?: "" | "ok" | "warn" | "err" | "info" | "plain"; children: ReactNode }) {
  return <span className={`tag ${kind}`}>{children}</span>;
}

export function Card({
  title,
  sub,
  extra,
  children,
}: {
  title?: ReactNode;
  sub?: ReactNode;
  extra?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="card">
      {(title || extra) && (
        <div className="card-head">
          {title && <h2>{title}</h2>}
          {sub && <span className="sub">{sub}</span>}
          <span className="spacer" />
          {extra}
        </div>
      )}
      {children}
    </section>
  );
}

export function Stat({
  label,
  value,
  unit,
  accent,
}: {
  label: string;
  value: ReactNode;
  unit?: string;
  accent?: boolean;
}) {
  return (
    <div className={`stat${accent ? " accent" : ""}`}>
      <div className="k">{label}</div>
      <div className="v">
        {value}
        {unit && <span className="u">{unit}</span>}
      </div>
    </div>
  );
}

export function Meter({ value, max = 100, color }: { value: number; max?: number; color?: string }) {
  const pct = Math.max(0, Math.min(100, (value / (max || 1)) * 100));
  return (
    <div className="bar">
      <i style={{ width: `${pct}%`, background: color }} />
    </div>
  );
}

function scoreColor(v: number): string {
  if (v >= 70) return "#07c160";
  if (v >= 40) return "#d4a72c";
  return "#cf222e";
}

export function FactorBars({ factors }: { factors: Factor[] }) {
  return (
    <div>
      {factors.map((f) => (
        <div className="factor" key={f.key} title={`${f.label}：${f.note}（权重 ${f.weight}，贡献 ${f.contrib.toFixed(1)}）`}>
          <span className="fl">{f.label}</span>
          <Meter value={f.score} color={scoreColor(f.score)} />
          <span className="fv">{Math.round(f.score)}</span>
        </div>
      ))}
    </div>
  );
}

export function Empty({ title, hint }: { title: string; hint?: string }) {
  return (
    <div className="empty">
      <b>{title}</b>
      {hint}
    </div>
  );
}

export function Notice({ kind = "", children }: { kind?: "" | "warn" | "err" | "ok"; children: ReactNode }) {
  return <div className={`notice ${kind}`}>{children}</div>;
}

export function Loading({ rows = 3 }: { rows?: number }) {
  return (
    <div style={{ display: "grid", gap: 10, padding: "6px 0" }}>
      {Array.from({ length: rows }).map((_, i) => (
        <div key={i} className="skeleton" style={{ width: `${88 - i * 12}%` }} />
      ))}
    </div>
  );
}

const PATHS: Record<string, string> = {
  dashboard: "M3 10.5 12 3l9 7.5M5.5 9.5V20h13V9.5",
  decide: "M12 3v3m0 12v3M3 12h3m12 0h3M6 6l2 2m8 8 2 2m0-12-2 2M8 16l-2 2M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6z",
  pick: "M4 6h16M4 12h16M4 18h10",
  tasks: "M7 4h10a2 2 0 0 1 2 2v14l-7-3-7 3V6a2 2 0 0 1 2-2z",
  nurture: "M12 21v-7m0 0c0-3.9 3.1-7 7-7 0 3.9-3.1 7-7 7zm0 0c0-3.9-3.1-7-7-7 0 3.9 3.1 7 7 7z",
  account: "M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM4 21c0-4 3.6-6 8-6s8 2 8 6",
  identity: "M12 11a2 2 0 0 1 2 2v3m-4-5a4 4 0 0 1 8 0v4m-12-4a8 8 0 0 1 16 0v5",
  proxy: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18",
  onboard: "M5 21V4m0 0h11l-2 4 2 4H5",
  team: "M9 11a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM2 20c0-3.3 3-5 7-5s7 1.7 7 5M17 11a2.5 2.5 0 1 0 0-5M17.5 15c2.6.4 4.5 1.9 4.5 5",
  alert: "M18 8a6 6 0 1 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4",
  backup: "M4 7c0-1.7 3.6-3 8-3s8 1.3 8 3-3.6 3-8 3-8-1.3-8-3zM4 7v5c0 1.7 3.6 3 8 3s8-1.3 8-3V7M4 12v5c0 1.7 3.6 3 8 3s8-1.3 8-3v-5",
  settings: "M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM19.4 15a1.6 1.6 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.6 1.6 0 0 0-1.8-.3 1.6 1.6 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1A1.6 1.6 0 0 0 9 19.4a1.6 1.6 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.6 1.6 0 0 0 .3-1.8 1.6 1.6 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1A1.6 1.6 0 0 0 4.6 9a1.6 1.6 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1A1.6 1.6 0 0 0 9 4.6 1.6 1.6 0 0 0 10 3.1V3a2 2 0 1 1 4 0v.1a1.6 1.6 0 0 0 1 1.5 1.6 1.6 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.6 1.6 0 0 0-.3 1.8v.1a1.6 1.6 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.6 1.6 0 0 0-1.5 1z",
};

export function Icon({ name, size = 16 }: { name: string; size?: number }) {
  return (
    <svg className="nav-ico" width={size} height={size} viewBox="0 0 24 24" fill="none"
      stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
      <path d={PATHS[name] || PATHS.dashboard} />
    </svg>
  );
}

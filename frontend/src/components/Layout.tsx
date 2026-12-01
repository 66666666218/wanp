import type { ReactNode } from "react";
import { NavLink, useLocation, useNavigate } from "react-router-dom";
import { Icon } from "./ui";
import JobDock from "./JobDock";
import { useJob } from "../hooks/useJobs";
import { useAccount } from "../hooks/useAccount";
import { useAuth } from "../auth";

const NAV = [
  { to: "/", label: "概览", icon: "dashboard", title: "概览" },
  { to: "/mp/accounts", label: "账号续期", icon: "account", title: "账号与自动续期" },
  { to: "/mp/identity", label: "身份指纹", icon: "identity", title: "每号独立身份" },
  { to: "/mp/proxies", label: "代理池", icon: "proxy", title: "代理池与健康检查" },
  { to: "/alerts", label: "告警中心", icon: "alert", title: "告警与处理" },
  { to: "/decide", label: "智能决策", icon: "decide", title: "今天该发什么" },
  { to: "/candidates", label: "选稿洗稿", icon: "pick", title: "从 redian 挑选题" },
  { to: "/tasks", label: "成稿管理", icon: "tasks", title: "成稿 / 投草稿箱" },
  { to: "/publish", label: "定时发表", icon: "decide", title: "到点自动发表 / 群发（默认关闭）" },
  { to: "/automation", label: "自动流水线", icon: "onboard", title: "出稿 → 合并 → 发表 → 养号 一键开关" },
  { to: "/nurture", label: "养号稿", icon: "nurture", title: "原创养号稿（不带任何链接）" },
  { to: "/onboarding", label: "首次引导", icon: "onboard", title: "从代理到 permit=1" },
  { to: "/team", label: "团队与授权", icon: "team", title: "授权、成员与审计" },
  { to: "/license", label: "云端卡密", icon: "team", title: "卡密激活、到期与心跳" },
  { to: "/backups", label: "备份恢复", icon: "backup", title: "数据库备份与恢复" },
  { to: "/settings", label: "设置自检", icon: "settings", title: "配置与连通性" },
];

/** 顶栏账号切换器：所有会写数据的操作都跟着它走 */
function AccountSwitch() {
  const { items, currentId, current, loading, setCurrentId } = useAccount();
  const nav = useNavigate();

  if (loading && items.length === 0) return <span className="tag plain">账号加载中…</span>;

  if (items.length === 0) {
    return (
      <button className="tag warn" style={{ border: 0, cursor: "pointer" }}
        onClick={() => nav("/settings")}
        title="还没有可用的公众号，去设置页添加">
        未配置公众号 · 去添加
      </button>
    );
  }

  return (
    <label className="acct-switch" title={current?.configured === false ? "这个号还没配 AppID/AppSecret，投草稿会失败" : "当前投放目标账号"}>
      <span className="dot" data-ok={current?.configured ? "1" : "0"} />
      <select
        value={currentId ?? ""}
        onChange={(e) => setCurrentId(Number(e.target.value))}
      >
        {items.map((a) => (
          <option key={a.id} value={a.id}>
            {a.name}
            {a.is_default ? " · 默认" : ""}
            {a.configured ? "" : "（未配凭证）"}
          </option>
        ))}
      </select>
    </label>
  );
}

export default function Layout({ children }: { children: ReactNode }) {
  const loc = useLocation();
  const { running } = useJob();
  const { status, logout } = useAuth();
  const current = NAV.find((n) => (n.to === "/" ? loc.pathname === "/" : loc.pathname.startsWith(n.to)));
  const isMp = loc.pathname.startsWith("/mp") || loc.pathname === "/onboarding";
  const isSystem = loc.pathname.startsWith("/team") || loc.pathname.startsWith("/backups")
    || loc.pathname.startsWith("/alerts") || loc.pathname.startsWith("/license");

  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-dot">支</div>
          <div>
            <div className="brand-name">二创工作台</div>
            <div className="brand-sub">gzhzdfw</div>
          </div>
        </div>

        {NAV.map((n) => (
          <NavLink key={n.to} to={n.to} end={n.to === "/"}
            className={({ isActive }) => `nav-item${isActive ? " on" : ""}`}>
            <Icon name={n.icon} />
            {n.label}
          </NavLink>
        ))}

        <div className="sidebar-foot">
          默认<b>只投草稿</b>
          <br />
          自动发表到「自动流水线」开
        </div>
      </aside>

      <div className="main">
        <header className="topbar">
          <h1>{current?.title || "工作台"}</h1>
          <span className="spacer" />
          {isSystem ? <span className="tag plain">系统 · 本地</span>
            : isMp ? <span className="tag plain">mp 登录态 · 本地 DB</span> : <AccountSwitch />}
          {running && <span className="tag info">任务进行中</span>}
          {status?.user ? (
            <span className="row tight" style={{ gap: 6 }}>
              <span className="tag ok">{status.user.display_name || status.user.username}</span>
              <span className="tag plain">{status.user.role_name}</span>
              <button className="btn ghost sm" onClick={() => logout()}>退出</button>
            </span>
          ) : status?.token_ok ? (
            <span className="tag plain">API_TOKEN</span>
          ) : (
            <span className="tag plain">本地 · 免登录</span>
          )}
        </header>
        <div className="content">{children}</div>
      </div>

      <JobDock />
    </div>
  );
}

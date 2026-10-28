import { Component, type ReactNode } from "react";

interface Props {
  children: ReactNode;
}

interface State {
  error: Error | null;
}

/**
 * 兜底错误边界。
 *
 * 没有它时, 任意一个页面 render 抛异常(比如后端某次改字段名), 整站直接白屏,
 * 用户看到的是"什么都点不动", 完全不知道发生了什么。有了它至少能看见报错原文,
 * 并且可以一键重载 —— 后端已经在跑, 重载通常就能恢复。
 */
export default class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  render() {
    const e = this.state.error;
    if (!e) return this.props.children;
    return (
      <div className="card">
        <h2 style={{ fontSize: 15, margin: "0 0 10px" }}>页面出错了</h2>
        <p style={{ fontSize: 13, color: "var(--muted)", margin: "0 0 12px" }}>
          后端服务没挂，是这一页渲染时抛了异常。重载一般就能恢复；反复出现请把这个报错发给维护者。
        </p>
        <pre
          style={{
            background: "#f6f7f9",
            border: "1px solid var(--border)",
            borderRadius: 8,
            padding: "10px 12px",
            fontSize: 12,
            lineHeight: 1.6,
            overflow: "auto",
            maxHeight: 260,
            whiteSpace: "pre-wrap",
          }}
        >
          {e.message}
          {e.stack ? "\n\n" + e.stack : ""}
        </pre>
        <div className="row" style={{ marginTop: 12 }}>
          <button className="btn" onClick={() => location.reload()}>
            重新加载
          </button>
          <button className="btn ghost" onClick={() => this.setState({ error: null })}>
            返回上一页
          </button>
        </div>
      </div>
    );
  }
}

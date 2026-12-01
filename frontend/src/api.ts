import type {
  AccountsResponse,
  AlertsResponse,
  AuditEntry,
  AuthStatus,
  AuthUser,
  BackupItem,
  Candidate,
  CheckResult,
  CloudLicenseResp,
  CloudLicenseStatus,
  ConfigResponse,
  DecideApplyPayload,
  DecisionsResponse,
  Job,
  JobsResponse,
  LicenseStatus,
  LlmEngineInfo,
  LlmTestResult,
  MpAccountsResponse,
  PayOrderResp,
  PayPlansResp,
  PayStatusResp,
  MpHealth,
  MpIdentityResponse,
  MpIsolationResponse,
  MpJob,
  MpProxiesResponse,
  MergeBatch,
  MergeStatus,
  GenerationStatus,
  MpReport,
  NurturePayload,
  NurtureResponse,
  OutboundIp,
  ProbeResponse,
  PublishSchedule,
  PublishStatus,
  Quota,
  RenewSchedulerStatus,
  SourceHealth,
  SwitchesResult,
  SwitchesStatus,
  RewritePayload,
  Stats,
  TasksResponse,
} from "./types";

const TOKEN_KEY = "gzh_api_token";

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export function getToken(): string {
  return localStorage.getItem(TOKEN_KEY) || "";
}

export function setToken(t: string): void {
  if (t) localStorage.setItem(TOKEN_KEY, t);
  else localStorage.removeItem(TOKEN_KEY);
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;

  let res: Response;
  try {
    res = await fetch(`/api${path}`, { ...init, headers: { ...headers, ...(init?.headers || {}) } });
  } catch {
    throw new ApiError(0, "连不上后端服务：请确认 python -m server.main 还在跑");
  }

  if (!res.ok) {
    let detail = `请求失败 (${res.status})`;
    try {
      const data = await res.json();
      detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail ?? data);
    } catch {
      /* 非 JSON 响应, 保留默认文案 */
    }
    if (res.status === 401 && detail.startsWith("请求失败")) detail = "登录已失效，请重新登录";
    throw new ApiError(res.status, detail);
  }
  return (await res.json()) as T;
}

const q = (o: Record<string, string | number | boolean>) =>
  new URLSearchParams(
    Object.entries(o).map(([k, v]) => [k, String(v)]),
  ).toString();

export const api = {
  health: () => request<{ ok: boolean; version: string; frontend_built: boolean; auth_required: boolean }>("/health"),
  stats: (accountId?: number | null) =>
    request<Stats>(
      `/stats${accountId !== undefined && accountId !== null ? `?${q({ account_id: accountId })}` : ""}`,
    ),
  config: (accountId?: number | null) =>
    request<ConfigResponse>(
      `/config${accountId !== undefined && accountId !== null ? `?${q({ account_id: accountId })}` : ""}`,
    ),
  quota: (accountId?: number | null) =>
    request<Quota>(
      `/quota${accountId !== undefined && accountId !== null ? `?${q({ account_id: accountId })}` : ""}`,
    ),
  check: () => request<CheckResult>("/check", { method: "POST" }),
  outboundIp: () => request<OutboundIp>("/wx/outbound-ip"),
  probeAccounts: (deep = true) => request<ProbeResponse>(`/accounts/probe?deep=${deep ? 1 : 0}`),
  sourceHealth: (days = 7) => request<SourceHealth>(`/source/health?days=${days}`),

  candidates: (p: { days: number; keyword?: string; only_swapped?: boolean; limit?: number }) =>
    request<{ items: Candidate[]; total: number; excluded: number }>(`/candidates?${q({
      days: p.days,
      keyword: p.keyword || "",
      only_swapped: p.only_swapped ?? true,
      limit: p.limit ?? 40,
    })}`),

  rewrite: (body: RewritePayload) =>
    request<{ job_id: string; state: string }>("/rewrite", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  decisions: (days: number, pool = 0, accountId?: number | null) =>
    request<DecisionsResponse>(
      `/decisions?${q({
        days,
        pool,
        ...(accountId !== undefined && accountId !== null ? { account_id: accountId } : {}),
      })}`,
    ),

  decideApply: (body: DecideApplyPayload) =>
    request<{ job_id: string; state: string }>("/decisions/apply", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  decisionsHistory: (hours = 24, limit = 40) =>
    request<{ items: unknown[]; summary: Record<string, number> }>(
      `/decisions/history?${q({ hours, limit })}`,
    ),

  tasks: (limit = 300, kind = "resource", accountId?: number | null) =>
    request<TasksResponse>(
      `/tasks?${q({
        limit,
        kind,
        ...(accountId !== undefined && accountId !== null ? { account_id: accountId } : {}),
      })}`,
    ),

  pick: (aid: number, variant: number) =>
    request<{ ok: boolean }>(`/tasks/${aid}/pick`, {
      method: "POST",
      body: JSON.stringify({ variant }),
    }),

  push: (aid: number, variant: number, accountId?: number | null) =>
    request<{
      ok: boolean;
      media_id: string;
      verified: boolean;
      message: string;
      account_id: number;
      account_name: string;
    }>(`/tasks/${aid}/push`, {
      method: "POST",
      body: JSON.stringify({
        variant,
        ...(accountId !== undefined && accountId !== null ? { account_id: accountId } : {}),
      }),
    }),

  pushAll: (onlySafe = true, accountId?: number | null) =>
    request<{ job_id: string; total: number }>("/tasks/push-all", {
      method: "POST",
      body: JSON.stringify({
        only_safe: onlySafe,
        ...(accountId !== undefined && accountId !== null ? { account_id: accountId } : {}),
      }),
    }),

  remove: (aid: number) => request<{ ok: boolean; deleted: number }>(`/tasks/${aid}`, { method: "DELETE" }),

  rescan: (limit = 300) => request<Record<string, number>>(`/tasks/rescan?${q({ limit })}`, { method: "POST" }),

  /* ------------------------------------------------------------ 多账号 */
  accounts: () => request<AccountsResponse>("/accounts"),

  addAccount: (body: {
    name: string;
    appid: string;
    appsecret: string;
    author: string;
    note: string;
    enabled: boolean;
  }) => request<{ ok: boolean; id: number }>("/accounts", { method: "POST", body: JSON.stringify(body) }),

  updateAccount: (
    aid: number,
    body: Partial<{
      name: string;
      appid: string;
      appsecret: string;
      author: string;
      note: string;
      enabled: boolean;
    }>,
  ) => request<{ ok: boolean }>(`/accounts/${aid}`, { method: "POST", body: JSON.stringify(body) }),

  deleteAccount: (aid: number) => request<{ ok: boolean }>(`/accounts/${aid}`, { method: "DELETE" }),

  setDefaultAccount: (aid: number) =>
    request<{ ok: boolean; default_id: number }>(`/accounts/${aid}/default`, { method: "POST" }),

  /* ------------------------------------------------------------ 养号稿 */
  nurture: (limit = 12, accountId?: number | null) =>
    request<NurtureResponse>(
      `/nurture?${q({
        limit,
        ...(accountId !== undefined && accountId !== null ? { account_id: accountId } : {}),
      })}`,
    ),

  nurtureCreate: (body: NurturePayload) =>
    request<{ job_id: string; total: number }>("/nurture", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  jobs: (limit = 10) => request<JobsResponse>(`/jobs?${q({ limit })}`),
  job: (id: string) => request<Job>(`/jobs/${id}?log_tail=120`),

  /* ------------------------------------------------------------ mp 登录态 / 续期 */
  mpHealth: () => request<MpHealth>("/mp/health"),

  mpAccounts: (days = 14, tag = "") =>
    request<MpAccountsResponse>(`/mp/accounts?${q({ days, ...(tag ? { tag } : {}) })}`),

  mpTags: () => request<{ items: { tag: string; count: number }[] }>("/mp/tags"),

  mpSetTags: (id: number, tags: string) =>
    request<{ ok: boolean; tags: string; tags_list: string[] }>(`/mp/accounts/${id}/tags`, {
      method: "POST",
      body: JSON.stringify({ tags }),
    }),

  mpBulkAccounts: (
    ids: number[],
    body: { enabled?: boolean | null; add_tags?: string; remove_tags?: string },
  ) =>
    request<{ ok: boolean; changed: number }>("/mp/accounts/bulk", {
      method: "POST",
      body: JSON.stringify({ ids, ...body }),
    }),

  mpIsolation: (includeDisabled = false) =>
    request<MpIsolationResponse>(
      `/mp/isolation?${q({ include_disabled: includeDisabled })}`,
    ),

  mpEnable: (aid: number, enabled: boolean, note = "") =>
    request<{ ok: boolean; enabled: boolean }>(`/mp/accounts/${aid}/enable`, {
      method: "POST",
      body: JSON.stringify({ enabled, note }),
    }),

  mpDelete: (aid: number) =>
    request<{ ok: boolean; note: string }>(`/mp/accounts/${aid}`, { method: "DELETE" }),

  mpImport: (body: {
    cookie: string;
    name?: string;
    group?: string;
    ua?: string;
    proxy?: string;
    dry_run?: boolean;
    require_permit?: boolean;
  }) =>
    request<{
      ok: boolean;
      dry_run?: boolean;
      account: unknown;
      permit: boolean;
      write_ok?: boolean;
      require_permit_ok?: boolean;
      message: string;
      reason?: string;
    }>("/mp/import", { method: "POST", body: JSON.stringify(body) }),

  mpLogin: (body: {
    account_id?: number;
    name?: string;
    group?: string;
    ua?: string;
    proxy?: string;
    timeout?: number;
    require_permit?: boolean;
  }) =>
    request<{ job_id: string; state: string }>("/mp/login", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  mpJob: (id: string) => request<MpJob>(`/mp/jobs/${id}`),

  /** 二维码图片直链（<img src> 用，带时间戳防缓存） */
  mpJobQr: (id: string) => `/api/mp/jobs/${id}/qr?t=${Date.now()}`,

  mpIdentity: () => request<MpIdentityResponse>("/mp/identity"),

  mpRefreshProfile: (body: {
    account_id: number;
    group?: string;
    ua?: string;
    proxy?: string;
  }) =>
    request<{ ok: boolean; account: unknown; warning: string }>(
      "/mp/refresh-profile",
      { method: "POST", body: JSON.stringify(body) },
    ),

  mpSwitch: (account_id: number, force = true) =>
    request<{
      ok: boolean;
      reason: string;
      text: string;
      permit: boolean;
      write_ok: boolean;
      switched: boolean;
      ret: number;
      notes: string[];
    }>("/mp/renew/switch", {
      method: "POST",
      body: JSON.stringify({ account_id, force }),
    }),

  mpReport: (days = 14) => request<MpReport>(`/mp/renew/report?${q({ days })}`),

  mpScheduler: () => request<RenewSchedulerStatus>("/mp/scheduler"),

  mpSchedulerRun: () =>
    request<{ ok: boolean; started: boolean; reason?: string }>("/mp/scheduler/run", {
      method: "POST",
    }),

  mpProxies: () => request<MpProxiesResponse>("/mp/proxies"),

  mpAddProxy: (body: { label: string; url: string; group?: string; note?: string }) =>
    request<{ ok: boolean; id: number }>("/mp/proxies", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  mpImportProxies: (text: string, group = "") =>
    request<{
      ok: boolean;
      created: number;
      updated: number;
      skipped: number;
      count: number;
      errors: string[];
    }>("/mp/proxies/import", {
      method: "POST",
      body: JSON.stringify({ text, group }),
    }),

  mpUpdateProxy: (
    id: number,
    body: { expires_on?: string | null; extract_url?: string | null; note?: string | null },
  ) =>
    request<{ ok: boolean; days_left: number | null }>(`/mp/proxies/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  mpDeleteProxy: (pid: number) =>
    request<{ ok: boolean }>(`/mp/proxies/${pid}`, { method: "DELETE" }),

  mpCheckProxies: (ids: number[] = []) =>
    request<{
      items: {
        id: number;
        label: string;
        url: string;
        status: string;
        latency_ms: number;
        exit_ip: string;
        error: string;
      }[];
      count: number;
      failed: number;
    }>("/mp/proxies/check", { method: "POST", body: JSON.stringify({ ids }) }),

  mpAssignProxy: (account_id: number, proxy_id: number) =>
    request<{ ok: boolean; account?: unknown; warning: string }>("/mp/proxies/assign", {
      method: "POST",
      body: JSON.stringify({ account_id, proxy_id }),
    }),

  // ---------------------------------------------------------------- 告警
  alerts: (status = "active", level = "", limit = 200) =>
    request<AlertsResponse>(
      `/alerts?${q({ status, limit, ...(level ? { level } : {}) })}`,
    ),

  syncAlerts: () =>
    request<{ ok: boolean; created: number; updated: number; resolved: number; active: number }>(
      "/alerts/sync",
      { method: "POST" },
    ),

  ackAlert: (id: number) =>
    request<{ ok: boolean }>(`/alerts/${id}/ack`, { method: "POST" }),

  resolveAlert: (id: number) =>
    request<{ ok: boolean }>(`/alerts/${id}/resolve`, { method: "POST" }),

  muteAlert: (id: number, hours = 12) =>
    request<{ ok: boolean }>(`/alerts/${id}/mute`, {
      method: "POST",
      body: JSON.stringify({ hours }),
    }),

  // ---------------------------------------------------------------- 授权 / 团队 / 备份
  license: () => request<LicenseStatus>("/license"),

  activateLicense: (key: string) =>
    request<{ ok: boolean } & LicenseStatus>("/license/activate", {
      method: "POST",
      body: JSON.stringify({ key }),
    }),

  deactivateLicense: () =>
    request<{ ok: boolean } & LicenseStatus>("/license", { method: "DELETE" }),

  authStatus: () => request<AuthStatus>("/auth/status"),

  login: (username: string, password: string) =>
    request<{ ok: boolean; token: string; user: AuthUser }>("/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    }),

  logout: () => request<{ ok: boolean }>("/auth/logout", { method: "POST" }),

  teamUsers: () =>
    request<{ items: AuthUser[]; roles: { role: string; name: string }[] }>("/team/users"),

  teamAddUser: (body: {
    username: string;
    password: string;
    role: string;
    display_name?: string;
    note?: string;
  }) =>
    request<{ ok: boolean; user: AuthUser }>("/team/users", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  teamPatchUser: (
    id: number,
    body: {
      role?: string;
      enabled?: boolean;
      display_name?: string;
      password?: string;
      note?: string;
    },
  ) =>
    request<{ ok: boolean; user: AuthUser }>(`/team/users/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  teamDeleteUser: (id: number) =>
    request<{ ok: boolean }>(`/team/users/${id}`, { method: "DELETE" }),

  teamBootstrap: (body: { username: string; password: string; display_name?: string }) =>
    request<{ ok: boolean; token: string; user: AuthUser }>("/team/bootstrap", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  teamAudit: (limit = 100) =>
    request<{ items: AuditEntry[] }>(`/team/audit?${q({ limit })}`),

  backups: () =>
    request<{ items: BackupItem[]; dir: string; keep: number }>("/backups"),

  createBackup: (reason = "manual") =>
    request<{ ok: boolean; item: BackupItem }>("/backups", {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),

  restoreBackup: (name: string) =>
    request<{
      ok: boolean;
      restored: string[];
      safety_backup: string;
      counts: Record<string, number>;
      note: string;
    }>(`/backups/${encodeURIComponent(name)}/restore`, {
      method: "POST",
      body: JSON.stringify({ confirm: true }),
    }),

  deleteBackup: (name: string) =>
    request<{ ok: boolean }>(`/backups/${encodeURIComponent(name)}`, {
      method: "DELETE",
    }),

  // ---------------------------------------------------------------- 定时发表
  /** 调度器状态 + 双开关 + 累计已群发数 */
  publishStatus: () => request<PublishStatus>("/publish/status"),

  publishSchedules: (status = "", accountId?: number | null) =>
    request<{ items: PublishSchedule[]; count: number }>(
      `/publish/schedules?${q({
        status,
        limit: 200,
        ...(accountId !== undefined && accountId !== null ? { account_id: accountId } : {}),
      })}`,
    ),

  /** 建定时；mass 必须带 confirm_mass=true，且 PUBLISH_ALLOW_MASS=1 */
  createPublishSchedule: (body: {
    account_id: number;
    appmsgid: string;
    mode: "publish" | "mass";
    at: string;
    task_id?: number;
    confirm_mass?: boolean;
    notify?: boolean;
  }) =>
    request<{ ok: boolean; id: number; due_at: number; title: string; account_id: number; mode: string }>(
      "/publish/schedules",
      { method: "POST", body: JSON.stringify(body) },
    ),

  cancelPublishSchedule: (id: number) =>
    request<{ ok: boolean }>(`/publish/schedules/${id}/cancel`, { method: "POST" }),

  runPublishNow: (id: number) =>
    request<{
      ok: boolean;
      verdict: string;
      step?: string;
      error?: string;
      mode?: string;
      title?: string;
      account_id?: number;
    }>(`/publish/schedules/${id}/now`, { method: "POST" }),

  // ---------------------------------------------------------------- 每日合并
  /** 合并调度器状态 + 今日统计 */
  publishMergeStatus: () => request<MergeStatus>("/publish/merge/status"),

  publishMergeBatches: (date = "", status = "", limit = 50) =>
    request<{ items: MergeBatch[]; count: number }>(
      `/publish/merge/batches?${q({ date, status, limit })}`,
    ),

  /** 立即合并今天的（异步）。会建多图文草稿、删原单篇、排定时 —— 不可逆 */
  runPublishMerge: (body: { account_id?: number; dry_run?: boolean }) =>
    request<{ job_id: string; account_id: number; dry_run: boolean }>(
      "/publish/merge/run",
      { method: "POST", body: JSON.stringify(body) },
    ),

  // ---------------------------------------------------------------- 自动流水线开关
  /** 各开关 + 调度线程真实状态 */
  getSwitches: () => request<SwitchesStatus>("/switches"),

  /** 切换开关（写 .env 持久化 + 热生效 + 起停线程）。
   *  打开总闸/群发必须 confirm=true —— 到点会真的发出去。 */
  setSwitches: (body: {
    wx_freepublish?: boolean;
    publish_mass?: boolean;
    merge?: boolean;
    nurture_publish?: boolean;
    generation?: boolean;
    confirm?: boolean;
  }) =>
    request<SwitchesResult>("/switches", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  /** 每日出稿调度器状态 */
  generationStatus: () => request<GenerationStatus>("/generation/status"),

  /** 立即跑一轮出稿（异步）；force=true 忽略到点与今日已跑 */
  runGeneration: (force = false) =>
    request<{ job_id: string; status: GenerationStatus }>(
      `/generation/run?force=${force ? "true" : "false"}`,
      { method: "POST" },
    ),

  /** 下载备份（带 Bearer，不能直接用 <a href>） */
  downloadBackup: async (name: string) => {
    const headers: Record<string, string> = {};
    const token = getToken();
    if (token) headers.Authorization = `Bearer ${token}`;
    const res = await fetch(`/api/backups/${encodeURIComponent(name)}/download`, { headers });
    if (!res.ok) throw new ApiError(res.status, "下载失败");
    const blob = await res.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = name;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  },
};

// 云端卡密（复用已部署的 license_server）
export const cloudLicenseApi = {
  status: () => request<CloudLicenseResp>("/cloud/license"),
  activate: (card_key: string) =>
    request<CloudLicenseResp>("/cloud/license/activate", {
      method: "POST",
      body: JSON.stringify({ card_key }),
    }),
  heartbeat: () =>
    request<{ ok: boolean; status: CloudLicenseStatus }>("/cloud/license/heartbeat", {
      method: "POST",
    }),
  deactivate: () => request<{ ok: boolean }>("/cloud/license", { method: "DELETE" }),
  // 自助购买(易支付自动发卡; 后端透传 license-server)
  payPlans: () => request<PayPlansResp>("/cloud/pay/plans"),
  payOrder: (plan: string, pay_type: "alipay" | "wxpay") =>
    request<PayOrderResp>("/cloud/pay/order", {
      method: "POST",
      body: JSON.stringify({ plan, pay_type }),
    }),
  payStatus: (orderNo: string) =>
    request<PayStatusResp>(`/cloud/pay/order/${orderNo}`),
};

// 出稿引擎(收费统一云端: 发行版只用云端代理, self 仅开发模式)
export const llmApi = {
  engine: () => request<LlmEngineInfo>("/llm/engine"),
  setEngine: (mode: "cloud" | "self", api_key = "", base_url = "", model = "") =>
    request<{ ok: boolean; mode: string; changed_keys: string[]; note: string }>(
      "/llm/engine",
      { method: "POST", body: JSON.stringify({ mode, api_key, base_url, model }) },
    ),
  test: (api_key = "", base_url = "", model = "") =>
    request<LlmTestResult>("/llm/test", {
      method: "POST",
      body: JSON.stringify({ api_key, base_url, model }),
    }),
};

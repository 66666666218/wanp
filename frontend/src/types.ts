export type Action = "publish" | "hold" | "skip";

export interface Stats {
  candidates: number;
  swapped: number;
  pending: number;
  total_articles: number;
  rewritten: number;
  drafted: number;
  failed: number;
  picked: number;
  tokens: number;
  cost: string;
  quota_used: number;
  quota_cap: number;
  drafted_today: number;
}

/** 外部请求与额度 —— 回答"采集会不会吃额度" */
export interface QuotaItem {
  key: "fetch" | "image" | "wx_api" | "llm";
  label: string;
  note: string;
  call: number;
  cache: number;
  fail: number;
}

export interface Quota {
  date: string;
  items: QuotaItem[];
  totals: { call: number; cache: number; fail: number };
  history: { date: string; call: number; cache: number }[];
  wx: {
    draft_limit: number;
    material_limit: number;
    material_cached: number;
    token_cached: boolean;
    configured: boolean;
    account_id?: number | null;
    account_name?: string;
  };
  facts: string[];
}

export interface Candidate {
  article_id: number;
  title: string;
  url: string;
  author: string;
  score: number;
  read_num: number;
  swapped: boolean;
  content_len: number;
  repost: number;
  res_repost: number;
  res_key: string;
  publish_at: string;
  my_links: number;
  pan_links: number;
}

export interface Factor {
  key: string;
  label: string;
  score: number;
  weight: number;
  contrib: number;
  note: string;
}

export interface Evidence {
  term: string;
  count: number;
  weight: number;
  samples: string[];
}

export interface DemandInfo {
  score: number;
  level: "none" | "weak" | "medium" | "strong";
  corpus: number;
  evidences: Evidence[];
}

export interface DecisionItem {
  article_id: number;
  title: string;
  url: string;
  author: string;
  score: number;
  grade: string;
  action: Action;
  action_cn: string;
  category: string;
  variants: number;
  style: string;
  theme: string;
  blocks: string[];
  /** 不否决、但要看一眼的提醒(类目扎堆顺延 / 名额已排满 / 破例放出) */
  notes: string[];
  factors: Factor[];
  pros: string[];
  cons: string[];
  brief: string;
  chain: string;
  read_num: number;
  res_repost: number;
  repost: number;
  demand: DemandInfo | null;
}

export interface DemandSource {
  key: string;
  label: string;
  weight: number;
  rows: number;
  stale: boolean;
}

export interface DecisionsResponse {
  items: DecisionItem[];
  summary: {
    total: number;
    publish: number;
    hold: number;
    skip: number;
    qualified: number;
    /** 建议发的类目分布, 如「模板素材×2、电子书×1」 */
    cat_dist: string;
    /** 带提醒的条数 */
    noted: number;
    /** 候选拉取失败原因（云端 429/503 等）；空串 = 正常 */
    candidate_error: string;
  };
  quota: { used: number; cap: number; drafted: number; full: boolean };
  thresholds: {
    pass: number;
    hold: number;
    cooldown_days: number;
    demand_days: number;
    /** 同一轮同类别最多几篇, 0 = 不限制 */
    max_per_cat: number;
  };
  sources: DemandSource[];
  days: number;
}

export interface TaskVariant {
  id: number;
  article_id: number;
  variant_no: number;
  account_id: number;
  kind: string;
  style: string;
  theme: string;
  src_title: string;
  new_title: string;
  digest: string;
  mode: string;
  swap_count: number;
  image_count: number;
  word_count: number;
  /** 原文基准字数与来源: 选稿时判断"这是拿全文还是拿摘要洗的" */
  src_chars: number;
  src_kind: string;
  /** 事实核对: 成稿有、原文没有的硬事实 / 原文有、成稿没提的硬事实 */
  facts: string[];
  facts_missing: string[];
  orig_score: number;
  orig_level: string;
  flavor_score: number;
  tokens: number;
  compliance: string;
  dup: string;
  status: string;
  picked: boolean;
  draft_media_id: string;
  pushed_accounts: string[];
  /** 链接归属审计: 正文里必须是我方网盘链接 */
  link?: { mine: number; foreign: number; ok: boolean; note: string };
  error: string;
  updated_at: number;
  has_html: boolean;
  has_md: boolean;
  preview_url: string;
  html_url: string;
  md_url: string;
}

export interface TaskGroup {
  article_id: number;
  src_title: string;
  variants: TaskVariant[];
  best_variant: number;
  drafted: boolean;
  dup?: boolean;
  count: number;
  account_id?: number;
  account_name?: string;
}

export interface TasksResponse {
  items: TaskGroup[];
  total_articles: number;
  total_versions: number;
  kind?: string;
  account_id?: number | null;
}

/* ---------------------------------------------------------------- 多账号 */
export interface AccountStats {
  rewritten: number;
  drafted: number;
  nurture: number;
}

export interface Account {
  id: number;
  name: string;
  appid: string;
  appid_tail: string;
  secret_set: boolean;
  author: string;
  enabled: boolean;
  is_default: boolean;
  note: string;
  source: "env" | "db";
  configured: boolean;
  stats?: AccountStats;
}

export interface AccountsResponse {
  items: Account[];
  default_id: number | null;
  count: number;
  env_id: number;
  env_configured: boolean;
}

/* ---------------------------------------------------------------- 养号稿 */
export interface NurtureStatus {
  enabled: boolean;
  interval_days: number;
  last_at: number;
  last_text: string;
  due: boolean;
  next_at: number;
  next_text: string;
  days_left: number;
  count: number;
  directions: number;
}

export interface NurtureItem {
  id: number;
  article_id: number;
  title: string;
  digest: string;
  direction: string;
  theme: string;
  status: string;
  account_id: number;
  account_name: string;
  word_count: number;
  flavor_score: number;
  compliance: string;
  tokens: number;
  draft_media_id: string;
  error: string;
  updated_at: number;
  preview_url: string;
}

export interface NurtureResponse {
  status: NurtureStatus;
  items: NurtureItem[];
}

export interface Job {
  id: string;
  kind: string;
  state: "queued" | "running" | "done" | "error";
  message: string;
  total: number;
  done: number;
  percent: number;
  error: string;
  result: Record<string, unknown>;
  logs: string[];
  created_at: number;
  finished_at: number;
}

export interface JobsResponse {
  items: Job[];
  running: Job | null;
}

// 自助购买(易支付自动发卡)
export interface PayPlan {
  plan: string;
  name: string;
  money: string;
  days: number;
}

export interface PayPlansResp {
  enabled: boolean;
  product: string;
  contact: string;
  plans: PayPlan[];
}

export interface PayOrderResp {
  order_no: string;
  pay_url: string;
  money: string;
  name: string;
}

export interface PayStatusResp {
  order_no: string;
  status: "pending" | "paid" | "expired";
  plan: string;
  money: string;
  card_key?: string;
}

// 出稿引擎(收费统一云端: cloud=云端代理 / self=自配 Key 仅开发模式)
export interface LlmEngineInfo {
  mode: "cloud" | "self";
  /** 发行版 true: 出稿强制云端，前端不显示自配 Key 入口 */
  locked: boolean;
  provider: string;
  model: string;
  base_url: string;
  api_key_set: boolean;
  api_key_masked: string;
  cost_per_article: string;
}

export interface LlmTestResult {
  ok: boolean;
  latency_ms?: number;
  model?: string;
  reply?: string;
  status?: number;
  error?: string;
}

export interface ConfigResponse {
  llm: {
    provider: string;
    model: string;
    api_key_set: boolean;
    temperature: number;
    base_url: string;
  };
  wx: {
    appid_set: boolean;
    appid_tail: string;
    secret_set: boolean;
    author: string;
    freepublish: boolean;
    material_cache: number;
    token_cached: boolean;
    draft_limit: number;
    account_count?: number;
    account_id?: number | null;
    account_name?: string;
  };
  multi_account?: {
    per_account_progress: boolean;
    cross_account_cooldown: boolean;
    cross_account_dedup: boolean;
    default_account_id: number;
  };
  nurture?: { enabled: boolean; interval_days: number; words: number };
  agent: {
    daily_quota: number;
    used_today: number;
    cooldown_days: number;
    demand_days: number;
    pass_line: number;
    hold_line: number;
    pool: number;
  };
  paths: {
    redian_db: string;
    redian_db_exists: boolean;
    outputs: string;
    db: string;
  };
  server: { host: string; port: number; auth_required: boolean };
  usage: { tokens: number; cost: string };
}

export interface CheckResult {
  redian: { ok: boolean; message: string; path: string };
  llm: { ok: boolean; message: string };
  wx: { ok: boolean; message: string; draft_used?: number; draft_limit?: number; draft_error?: string };
  demand: DemandSource[];
  demand_error?: string;
}

export interface RewritePayload {
  ids: number[];
  variants: number;
  style: string;
  theme: string;
  instruction: string;
  push: boolean;
  days: number;
  limit: number;
  mode: string;
  account_id: number;
}

export interface DecideApplyPayload {
  days: number;
  push: boolean;
  force: boolean;
  limit: number;
  variants: number;
  account_id: number;
}

export interface NurturePayload {
  direction: string;
  variants: number;
  push: boolean;
  force: boolean;
  account_id: number;
}

export interface OutboundIp {
  ipv4: string[];
  ipv6: string[];
  ips: string[];
  by_source: Record<string, string>;
  consistent: boolean;
  hint: string;
  multi_account_note: string;
}

export interface ProbeItem {
  account_id: number;
  name: string;
  source: string;
  configured: boolean;
  appid_tail: string;
  token_ok: boolean;
  token_error: string;
  ip_whitelist_ok: boolean;
  certified: boolean;
  draft_count: number;
  draft_limit: number;
  material_cached: number;
  verdict: string;
  next_step: string;
  notes: string[];
}

export interface ProbeResponse {
  items: ProbeItem[];
  summary: string;
  labels: Record<string, string>;
  ok: boolean;
}

export interface SourceHealth {
  db: string;
  exists: boolean;
  ok: boolean;
  size_mb: number;
  file_mtime: string;
  file_age: string;
  articles: { total: number; in_window: number; today: number; latest: string; latest_age: string };
  swapped: { in_window: number; pending: number };
  benchmarks: number;
  resources: number;
  demand: { label: string; rows: number; latest: string; age: string; stale: boolean }[];
  warnings: string[];
  days: number;
}


/* ------------------------------------------------------------ mp 登录态 / 续期 */
export interface MpProfileBrief {
  viewport: string;
  device_scale_factor?: number;
  hardware_concurrency?: number;
  device_memory?: number;
  webgl_vendor?: string;
  webgl_renderer?: string;
  geolocation?: { latitude: number; longitude: number; accuracy: number };
  vendor?: string;
}

export interface MpRenewLast {
  id: number;
  account_id: number;
  action: string;
  ok: number;
  reason: string;
  permit: number;
  ret: number;
  last_login_ts: number;
  age_h: number | null;
  days_left: number | null;
  write_ok: number;
  switched: number;
  changed: number;
  duration_ms: number;
  note: string;
  created_at: number;
}

export interface MpAccount {
  id: number;
  name: string;
  nickname: string;
  label: string;
  bizuin: string;
  enabled: boolean;
  renew_owner: string;
  has_fingerprint: boolean;
  ua: string;
  proxy: string;
  proxy_group: string;
  tags: string;
  tags_list: string[];
  profile: MpProfileBrief;
  note: string;
  updated_at: number;
  last?: MpRenewLast | null;
  /** 最近一次**真正打到服务端**的流水；`last` 可能是退避行（没探测过） */
  last_probe?: MpRenewLast | null;
  next_action?: string;
  consecutive_fail?: number;
  issues?: string[];
  identity_ok?: boolean;
}

export interface MpAccountsResponse { items: MpAccount[]; count: number }

export interface MpJob {
  id: string;
  kind: string;
  state: "queued" | "running" | "waiting_scan" | "done" | "error";
  message: string;
  error: string;
  result: Record<string, unknown>;
  has_qr: boolean;
  logs: string[];
  created_at: number;
  finished_at: number;
}

export interface MpProxy {
  id: number;
  label: string;
  url: string;
  group: string;
  status: string;
  latency_ms: number;
  exit_ip: string;
  last_check: number;
  enabled: boolean;
  expires_on: string;
  days_left: number | null;
  has_extract_url: boolean;
  note: string;
}

export interface MpProxiesResponse {
  items: MpProxy[];
  count: number;
  counts: Record<string, number>;
}

export interface MpIdentityResponse {
  items: MpAccount[];
  bad: number;
  count: number;
}

export interface MpReportAccount {
  account_id: number;
  label: string;
  attempts: number;
  ok: number;
  switched: number;
  qr_attempts: number;
  qr_ok: number;
  consecutive_fail: number;
  last: MpRenewLast | null;
  next_action: string;
  lifetimes_h: number[];
}

export interface MpReport {
  days: number;
  total: number;
  ok: number;
  deaths: number;
  lifetimes_h: number[];
  accounts: MpReportAccount[];
}

export interface MpHealth {
  accounts: {
    total: number;
    enabled: number;
    with_fingerprint: number;
    with_proxy: number;
    no_fingerprint: number;
  };
  proxies: { total: number; counts: Record<string, number> };
  renew: { accounts: number; failed: number };
  safety: string;
}

export interface LicenseStatus {
  activated: boolean;
  valid: boolean;
  edition: string;
  edition_name: string;
  issued_to: string;
  expires: string;
  days_left: number | null;
  machine: string;
  machine_ok: boolean;
  limits: { max_accounts: number; max_users: number; team: boolean };
  enforced: boolean;
  error: string;
  summary: string;
  note?: string;
}

export interface AuthUser {
  id: number;
  username: string;
  display_name: string;
  role: "admin" | "operator" | "viewer";
  role_name: string;
  enabled: boolean;
  created_at: number;
  last_login: number;
  note: string;
}

export interface AuthStatus {
  has_users: boolean;
  login_required: boolean;
  api_token_required: boolean;
  token_ok: boolean;
  user: AuthUser | null;
  local: boolean;
  license: string;
}

export interface AuditEntry {
  id: number;
  actor: string;
  action: string;
  target: string;
  detail: string;
  ip: string;
  created_at: number;
}

export interface BackupItem {
  name: string;
  size: number;
  created_at: number;
  reason: string;
  counts: Record<string, number>;
  files: string[];
  download_url: string;
}

export interface MpIsolationItem {
  id: number;
  label: string;
  enabled: boolean;
  proxy: string;
  proxy_group: string;
  fingerprint: boolean;
  ua: string;
  profile: MpProfileBrief;
  own_issues: string[];
  issues: string[];
  conflicts_with: number[];
  score: number;
  level: "high" | "medium" | "low" | "clear";
}

export interface MpIsolationPair {
  a_id: number;
  b_id: number;
  a_label: string;
  b_label: string;
  score: number;
  level: "high" | "medium" | "low";
  issues: string[];
}

export interface MpIsolationResponse {
  items: MpIsolationItem[];
  pairs: MpIsolationPair[];
  summary: {
    high: number;
    medium: number;
    low: number;
    clear: number;
    accounts: number;
    pairs: number;
  };
  weights: Record<string, number>;
  note: string;
}

export interface AlertItem {
  id: number;
  dedupe_key: string;
  level: "info" | "warn" | "err";
  kind: string;
  title: string;
  detail: string;
  account_id: number;
  proxy_id: number;
  status: "open" | "acked" | "resolved";
  muted_until: number;
  acked_by: string;
  acked_at: number;
  created_at: number;
  updated_at: number;
}

export interface AlertsResponse {
  items: AlertItem[];
  count: number;
  summary: {
    err: number;
    warn: number;
    info: number;
    open: number;
    acked: number;
    active: number;
  };
  sync: { created: number; updated: number; resolved: number; active: number };
}

export interface RenewSchedulerStatus {
  enabled: boolean;
  thread_alive: boolean;
  running: boolean;
  interval_min: number;
  started_at: number;
  last_run: number;
  last_finished: number;
  next_run: number;
  last_error: string;
  last_results: {
    account_id: number;
    label: string;
    ok: boolean;
    reason: string;
    text: string;
    switched: boolean;
    days_left: number | null;
  }[];
  note: string;
}

export interface CloudLicenseStatus {
  active: boolean;
  valid: boolean;
  product: string;
  card_tail: string;
  machine_code: string;
  expires_at: string;
  days_left: number | null;
  reason: string;
  last_check: number;
}

export interface CloudLicenseResp {
  ok: boolean;
  status: CloudLicenseStatus;
  server: string;
  product: string;
}

/* ------------------------------------------------------------ 定时发表 */
export interface PublishSchedule {
  id: number;
  account_id: number;
  appmsgid: string;
  task_id: number;
  article_id: number;
  html_path: string;
  title: string;
  mode: "publish" | "mass";
  confirm_mass: boolean;
  /** 发表确认窗里勾「群发通知」 */
  notify: boolean;
  /** 多图文时被合并的 rewrite_tasks.id（逗号分隔） */
  source_task_ids: string;
  due_at: number;
  status: "pending" | "running" | "sent" | "failed" | "unknown" | "canceled" | string;
  attempts: number;
  next_try_at: number;
  clicked_at: number;
  /** 是否已真的点过提交按钮 —— true 就永不自动重试 */
  clicked: boolean;
  lease_until: number;
  last_error: string;
  result: string;
  sent_at: number;
  created_by: string;
  created_at: number;
  updated_at: number;
}

export interface PublishStats {
  pending: number;
  running: number;
  sent: number;
  failed: number;
  unknown: number;
  canceled: number;
  /** 累计已群发篇数 —— ★ 不是「本月剩余额度」 */
  mass_sent: number;
  next_due: number;
}

export interface PublishStatus {
  enabled: boolean;
  allow_freepublish: boolean;
  allow_mass: boolean;
  thread_alive: boolean;
  running: boolean;
  scan_sec: number;
  max_attempts: number;
  started_at: number;
  last_run: number;
  last_finished: number;
  last_error: string;
  last_results: { id: number; ok: boolean; verdict: string; error?: string; title?: string }[];
  stats: PublishStats;
  note: string;
}

/* ------------------------------------------------------------ 自动开关 */
export interface SwitchesStatus {
  switches: {
    wx_freepublish: boolean;
    publish_mass: boolean;
    merge: boolean;
    nurture_publish: boolean;
    generation: boolean;
  };
  threads: {
    generation: boolean;
    publish: boolean;
    merge: boolean;
    nurture_publish: boolean;
  };
  auto_tag: string;
  dangerous: string[];
  note: string;
}

export interface SwitchesResult extends SwitchesStatus {
  ok: boolean;
  changed: string[];
  started: Record<string, boolean>;
  stopped: Record<string, boolean>;
  restart_required: boolean;
}

/** 每日出稿调度器（GET /generation/status）。 */
export interface GenerationStatus {
  enabled: boolean;
  generation_at: string;
  push: boolean;
  limit: number;
  variants: number;
  all_accounts: boolean;
  last_day: string;
  thread_alive: boolean;
  running: boolean;
  started_at: number;
  last_run: number;
  last_finished: number;
  last_error: string;
  last_result: {
    day?: string;
    targets?: number;
    tasks?: number;
    push?: boolean;
    results?: { account_id: number; tasks: number; ok: boolean; error?: string }[];
  };
  note: string;
}

/* ------------------------------------------------------------ 每日合并 */
export interface MergeBatch {
  id: number;
  account_id: number;
  merge_date: string;
  item_count: number;
  source_task_ids: string;
  source_appmsgids: string;
  merged_appmsgid: string;
  schedule_id: number;
  status: "pending" | "merged" | "scheduled" | "sent" | "failed" | "unknown" | "skipped" | string;
  error: string;
  created_at: number;
  updated_at: number;
  /** 被合并的稿件标题（后端按 source_task_ids 回查） */
  titles: string[];
}

export interface MergeStats {
  date: string;
  accounts: number;
  /** 合并完成但没排定时（真实流程不会停在这里） */
  merged: number;
  /** 排程已真的发出（finish_schedule 跟随批次状态） */
  sent: number;
  failed: number;
  unknown: number;
  pending: number;
  scheduled: number;
  items: number;
}

export interface UntaggedAccount {
  id: number;
  name: string;
  tags: string;
}

export interface MergeStatus {
  enabled: boolean;
  untagged_accounts: UntaggedAccount[];
  auto_merge: boolean;
  allow_freepublish: boolean;
  allow_mass: boolean;
  mode: "publish" | "mass";
  merge_at: string;
  send_at: string;
  merge_max: number;
  merge_window_days: number;
  notify_first: boolean;
  scan_sec: number;
  thread_alive: boolean;
  running: boolean;
  started_at: number;
  last_run: number;
  last_finished: number;
  last_error: string;
  last_results: {
    ok: boolean;
    status: string;
    account_id: number;
    account_name: string;
    item_count: number;
    merged_appmsgid: string;
    schedule_id: number;
    deleted: string[];
    errors: string[];
    titles: string[];
    message: string;
    date?: string;
  }[];
  stats: MergeStats;
  note: string;
}

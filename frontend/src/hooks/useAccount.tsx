import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";
import { api } from "../api";
import type { Account } from "../types";

/** 当前选中的公众号 —— 顶栏切换器与各页面共用
 *
 * 为什么放在全局而不是每页各存一份：
 * 顶栏切了号，下面的页面必须跟着变（洗稿出稿、投递、养号稿都落到这个号），
 * 各存一份会出现"顶栏显示 B 号、实际投进了 A 号"这种致命错位。
 */

const KEY = "gzh_account_id";

interface Ctx {
  items: Account[];
  /** 当前选中的账号 id；还没加载出来时为 null */
  currentId: number | null;
  current: Account | null;
  envConfigured: boolean;
  loading: boolean;
  error: string;
  setCurrentId: (id: number) => void;
  reload: () => Promise<void>;
}

const AccountCtx = createContext<Ctx>({
  items: [],
  currentId: null,
  current: null,
  envConfigured: false,
  loading: true,
  error: "",
  setCurrentId: () => {},
  reload: async () => {},
});

export function AccountProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<Account[]>([]);
  const [defaultId, setDefaultId] = useState<number | null>(null);
  const [envConfigured, setEnvConfigured] = useState(false);
  const [currentId, setId] = useState<number | null>(() => {
    const raw = localStorage.getItem(KEY);
    return raw === null ? null : Number(raw);
  });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const reload = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const r = await api.accounts();
      setItems(r.items);
      setDefaultId(r.default_id);
      setEnvConfigured(r.env_configured);
      // 本地存的号若已不存在（被删除），退回默认号
      setId((prev) => {
        if (prev !== null && r.items.some((a) => a.id === prev)) return prev;
        return r.default_id;
      });
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    reload();
  }, [reload]);

  const setCurrentId = useCallback((id: number) => {
    localStorage.setItem(KEY, String(id));
    setId(id);
  }, []);

  const current = useMemo(
    () => items.find((a) => a.id === currentId) ?? null,
    [items, currentId],
  );
  // 后端把 0 号当"默认账号"，前端没选过号时也要有一个确定的目标
  const effective = currentId ?? defaultId ?? (items.length ? items[0].id : 0);

  const value = useMemo<Ctx>(
    () => ({
      items,
      currentId: effective,
      current: current ?? items.find((a) => a.id === effective) ?? null,
      envConfigured,
      loading,
      error,
      setCurrentId,
      reload,
    }),
    [items, current, effective, envConfigured, loading, error, setCurrentId, reload],
  );

  return <AccountCtx.Provider value={value}>{children}</AccountCtx.Provider>;
}

export function useAccount(): Ctx {
  return useContext(AccountCtx);
}

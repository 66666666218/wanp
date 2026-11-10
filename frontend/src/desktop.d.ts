// Electron preload 暴露的桌面能力（浏览器里不存在）。
export {};

declare global {
  interface Window {
    desktop?: {
      platform: string;
      version: string;
      openDataDir: () => Promise<string>;
      openLogs: () => Promise<string>;
      openMpEditor: (accountId: number) => Promise<{ ok: boolean; error?: string; reused?: boolean }>;
    };
  }
}

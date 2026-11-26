// 开机自启 + 用户偏好
//
// 用户的核心痛点是「重启电脑后忘了启动软件 → 自动续期没跑 → 号掉线」。
// 安装版后端本来就默认开自动续期（GZH_AUTO_RENEW=1），所以只需要保证
// 软件在开机时被拉起，并用 --hidden 让它安静地待在托盘里。
//
// 关于 Electron 31 在 Windows 上的实现细节（已核对 browser_win.cc）：
//  · 注册表项名取 settings.name，缺省是 AppUserModelID。
//  · **openAtLogin 只读 AUMID 命名的那一项**（browser_win.cc 里
//    `key.ReadValue(GetAppUserModelID(), ...)`），跟传的 name 无关 ——
//    实测 name != AUMID 时读回永远是 false。所以项名必须等于 AUMID。
//  · path + args 用单个空格拼接、**不加引号**，含空格的路径必须自己包。
//  · getLoginItemSettings 的 openAtLogin 是整串全等比较，读写必须传
//    完全一致的 path/args，否则勾选态永远是 false。
//  · openAtLogin 不读 StartupApproved（任务管理器里禁用过它仍返回 true），
//    要看 executableWillLaunchAtLogin 才知道是否真会启动。
//  · Windows 没有 openAsHidden（macOS 专属且已废弃），隐藏启动只能自己传
//    --hidden 并在主进程里解析。
const fs = require("fs");

const HIDDEN_FLAG = "--hidden";

/**
 * @param {object} deps
 * @param {Electron.App} deps.app
 * @param {boolean} deps.isDev
 * @param {string} deps.aumid             必须是 setAppUserModelId 用过的同一个值
 * @param {() => string} deps.prefsFile   偏好文件路径（依赖运行时才确定的 HOME）
 * @param {(msg: string) => void} deps.log
 */
function createAutostart({ app, isDev, aumid, prefsFile, log }) {
  // 开发模式默认不写系统注册表，免得开发机被 electron.exe 自启项污染；
  // 设 GZHZDFW_DEV_LOGIN_ITEM=1 时才真写，用于验证。
  const wantsReal = () => !isDev || process.env.GZHZDFW_DEV_LOGIN_ITEM === "1";

  function readPrefs() {
    try {
      return JSON.parse(fs.readFileSync(prefsFile(), "utf8")) || {};
    } catch (_) {
      return {};
    }
  }

  function writePrefs(patch) {
    try {
      const next = { ...readPrefs(), ...patch };
      fs.writeFileSync(prefsFile(), JSON.stringify(next, null, 2), "utf8");
    } catch (e) {
      log("写偏好设置失败: " + e);
    }
  }

  // 项名必须等于 AUMID，否则 openAtLogin 永远读不到（见文件头）。
  // Electron 31 只有 setAppUserModelId 没有 getter，所以由调用方传进来。
  function itemName() {
    return aumid;
  }

  function loginItemOptions() {
    // 开发时 execPath 是 electron.exe，必须把 app 路径作为第一个参数，
    // 否则开机会起一个默认的 Electron 壳而不是本应用。
    const args = isDev ? [app.getAppPath(), HIDDEN_FLAG] : [HIDDEN_FLAG];
    const exe = process.execPath;
    return {
      path: /\s/.test(exe) ? `"${exe}"` : exe,
      args,
      name: itemName(),
    };
  }

  function enabled() {
    if (!wantsReal()) return readPrefs().autoStart === true;
    try {
      const s = app.getLoginItemSettings(loginItemOptions());
      // executableWillLaunchAtLogin 会考虑任务管理器里的禁用状态
      return !!s.openAtLogin && s.executableWillLaunchAtLogin !== false;
    } catch (_) {
      return false;
    }
  }

  function set(on) {
    writePrefs({ autoStart: !!on });
    if (!wantsReal()) {
      log(`开机自启（开发模式仅记偏好）: ${on ? "开" : "关"}`);
      return;
    }
    try {
      // enabled: true 会清掉 StartupApproved 里的禁用标记，用户在任务管理器
      // 里关过之后重新勾选也能恢复。
      app.setLoginItemSettings({ ...loginItemOptions(), openAtLogin: !!on, enabled: true });
      log(`开机自启已${on ? "开启" : "关闭"}`);
    } catch (e) {
      log("设置自启失败: " + e);
    }
  }

  function shouldAsk() {
    // 开发模式也弹，方便验证引导流程；此时 set() 只记偏好、不动注册表
    return !readPrefs().autoStartAsked;
  }

  function markAsked() {
    writePrefs({ autoStartAsked: true });
  }

  // 2.2.1 及更早的托盘勾选调用的是 setLoginItemSettings({openAtLogin})，没传
  // name，当时 exe 资源是 Electron 默认信息，所以项名是 electron.app.Electron，
  // 且不带 --hidden。升级后若不清掉，开机会同时起两个实例（后一个被单实例锁
  // 踢掉，但会闪一下窗口）。迁移时尊重用户原来的选择。
  // 用 launchItems 按 exe 路径扫：它会列出 HKCU/HKLM Run 下所有项。
  function migrateLegacy() {
    // 只在安装版做：开发机上的 electron.exe 可能被别的 Electron 项目注册过，
    // 「按 exe 路径扫」会误删别人的自启项。
    if (isDev) return;
    try {
      const mine = itemName();
      const items = app.getLoginItemSettings().launchItems || [];
      const exe = process.execPath.toLowerCase();
      const legacy = items.filter((it) => {
        const p = String(it.path || "").replace(/^"|"$/g, "").toLowerCase();
        return p === exe && it.name !== mine;
      });
      if (!legacy.length) return;
      for (const it of legacy) {
        app.setLoginItemSettings({ openAtLogin: false, name: it.name });
        log(`已删除旧版自启项 ${it.name}`);
      }
      set(true); // 换成本应用的新项（带 --hidden）
      markAsked(); // 用户早就选过了，别再问一次
    } catch (e) {
      log("迁移旧版自启项失败: " + e);
    }
  }

  return { readPrefs, writePrefs, enabled, set, shouldAsk, markAsked, migrateLegacy };
}

module.exports = { createAutostart, HIDDEN_FLAG };
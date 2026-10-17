# 参考：网盘层（简介 / 夸克原图 / 去引流）

> 从 MEMORY.md 拆出来的——这三段是**查资料时才需要**的细节，不是每次开工都要看的纪律。
> 主文件只留一行指针，避免整个 MEMORY.md 被撑到注入时被截断。

## 网盘简介（需求方口径：发出去的资源必须带简介）

- 三盘同一目录名 **`监控简介`**；百度 `list_dir` 只认绝对路径 `/监控简介`，`clean_intro._resolve_intro_path()` 做名字→路径。
  百度/迅雷内 `简介.doc`(2.98MB)+3 图；夸克内 `热点监控第一时间获取.doc`(3.28MB)+3 图。图 = `招抖音代发小助手.jpg`/`网盘热点监控.jpg`/`招兼职代发日入200-500.jpg`。
- 键 `PAN_INTRO_{QUARK,BAIDU,XUNLEI}_DIR`，值是**盘内目录名不是路径**。上传 `tools/upload_intro.py {quark,baidu,xunlei} <文件> [--name]`：
  夸克 host 是 **`{bucket}.pds.quark.cn`**（接口给的 `pds.quark.cn` 无 DNS），PUT 后必须 `CompleteMultipartUpload` 再 `finish` 否则 `43001`；
  百度分片走 `d.pcs.baidu.com`（form+bdstoken，单片 ≤4MB）；迅雷 `upload_type` 必须是**整数 2**，OSS 表单 POST 返 204 即成功。
- ⚠️ `captcha_invalid` 自愈靠 `xt._json(r)`（转成 `_CaptchaExpired`）；裸 `r.json()` 让 `_with_captcha_retry` **永不触发**，症状＝「迅雷上传/删除过一阵子神秘失效」，易误读成"没有删除原语"。第二参必须传 `cred`（续同一个号）。
- ✅ 迅雷删除 `DELETE /drive/v1/files/{id}`（`/trash` 不是删除接口，404 视作成功）；上传**幂等** ⇒ 换图必须**先删后传**（`tools/xunlei_replace_intro.py`）。`XunleiCleanClient.delete_files` 仍**跳过**（口径未定）。
- 夸克原图**拿不到**：`file/download` 一取就 403 `RequestDeniedByCallback`（OSS 前回调 `drive-auth…/checkplay` 校验 referer/cookie/ip/x-ulrp，换 4 域名+cookie+全套头都过不去）；`thumbnail`/`quick` 401、`sharepage` 404、`sp` 签名锁死。**只有 `preview_url`**（≈120KB webp），要原图只能让用户发。
- 判可扫性用 **zbar**：OpenCV `QRCodeDetector` 对圆点彩色码+logo 识别差，解不出≠图糊。`qm.qq.com/q/…` 是 QQ 加好友码，**微信扫不出来**。
- Layer 2：`PUBLISH_CLEAN_DRYRUN=false`（回退改 true）；只读预览 `tools/dryrun_clean.py {quark,baidu,xunlei} <目录名>`。
  ⚠️ 百度「加简介」唯一通路是**建链时并进分享**（`BaiduOwnSource.pool()` 把简介路径并进 `share_paths`），`opera=copy` 路由是死的（`copy_supported=False`），别再试。
  ⚠️ `监控简介` 能过 `looks_like_resource` 但**不是资源**，三盘都跳过它及内容（抓到过 `简介.doc` 被选中建链）。
  `promo.PROTECT_NAMES` 3 个写死（`简介.doc`/`热点监控第一时间获取.doc`/`招兼职代发日入200-500.jpg`）：STRONG_PATTERNS 含 `代发日入` 会误伤，而"运行时现取名单"在凭据故障时会凭空消失。
  ⚠️ 判引流前先分清「我们自己的业务词」——整组「代发」都可能是我们的。**动删除前先确认归属。** 迅雷「加简介」在 `xunlei.share_existing()` 内完成，「去引流」仍跳过。

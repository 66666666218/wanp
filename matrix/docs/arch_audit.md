# 架构体检报告

## 1. 模块规模（上帝文件）

| 模块 | 行数 | 定义数 |
|---|---:|---:|
| `tests.smoke` | 7986 | 238 |
| `vendor.xunlei_transfer` | 1254 | 62 |
| `tools.desktop_launcher` | 876 | 42 |
| `app.services.pan_bridge` | 875 | 16 |
| `tools.login_capture` | 816 | 15 |
| `vendor.quark_transfer` | 790 | 37 |
| `vendor.baidupan_transfer` | 761 | 31 |
| `app.services.pan_accounts` | 744 | 35 |
| `app.adapters.zhihu` | 674 | 19 |
| `app.adapters.tieba` | 666 | 20 |
| `app.services.strategist` | 659 | 37 |
| `app.services.warmer` | 601 | 16 |

合计 83 个模块 / 30128 行。

## 2. 依赖：循环与越层

循环依赖：无。

越层调用：无。

## 3. 假接线：没人用的定义 + 没人读的配置

零引用定义：无。

Settings 字段 76 个，其中 **0 个全库没人读**（假配置）：


## 4. 重复实现：函数体完全同构的多份拷贝

- `vendor.baidupan_transfer:_is_dir_flag` ‖ `tools.vendor_patches.baidupan_local:_is_dir_flag`
- `vendor.baidupan_transfer:_share_list_error` ‖ `tools.vendor_patches.baidupan_local:_share_list_error`
- `vendor.baidupan_transfer:quota_info` ‖ `tools.vendor_patches.baidupan_local:quota_info`
- `vendor.baidupan_transfer:_share_list_root` ‖ `tools.vendor_patches.baidupan_local:_share_list_root`
- `vendor.baidupan_transfer:_share_list` ‖ `tools.vendor_patches.baidupan_local:_share_list`
- `vendor.baidupan_transfer:walk_share` ‖ `tools.vendor_patches.baidupan_local:walk_share`
- `vendor.baidupan_transfer:list_share_files` ‖ `tools.vendor_patches.baidupan_local:list_share_files`
- `vendor.weibo_search:WeiboSearchError.__init__` ‖ `vendor.zhihu_search:ZhihuSearchError.__init__`
- `tests.smoke:_FakeCffi2.request` ‖ `tests.smoke:_FakeCffi2.get`
- `tests.smoke:Session.post` ‖ `tests.smoke:_fake_post_rl`

## 5. 长函数（>120 行，通常一件事里混了好几件）

- `tests.smoke:85` `main` (7897 行)
- `vendor.quark_transfer:83` `QuarkTransfer` (706 行)
- `app.adapters.zhihu:58` `ZhihuAdapter` (602 行)
- `app.adapters.tieba:133` `TiebaAdapter` (533 行)
- `vendor.baidupan_transfer:122` `BaiduPanClient` (421 行)
- `tools.doctor:36` `main` (412 行)
- `app.services.strategist:231` `Strategist` (309 行)
- `app.infra.browser:192` `BrowserSession` (254 行)
- `app.adapters.weibo:30` `WeiboAdapter` (232 行)
- `app.services.pan_health:55` `run_checks` (196 行)
- `tools.arch_audit:272` `main` (194 行)
- `app.services.pan_bridge:380` `bridge` (188 行)

（类不算长函数，只是体量信号；上面标 class 的请当作“上帝类”看）

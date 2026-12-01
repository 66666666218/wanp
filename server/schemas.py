"""API 请求模型

响应统一用 dict 返回(sqlite 行字段会随迁移变化, 硬套 response_model 容易与
实际字段脱节导致 500)。请求侧严格校验 —— 那才是真正需要挡住脏输入的地方。
"""
from __future__ import annotations

from pydantic import BaseModel, Field


class RewriteIn(BaseModel):
    ids: list[int] = Field(default_factory=list, description="要洗的 article_id, 空则按候选顺序")
    variants: int = Field(3, ge=1, le=5)
    style: str = Field("auto", description="auto / practical / hype / deep")
    theme: str = Field("auto", description="auto / green / blue / warm")
    instruction: str = ""
    push: bool = Field(False, description="洗完直接投草稿箱")
    days: int = Field(7, ge=1, le=90)
    limit: int = Field(3, ge=1, le=20)
    mode: str = Field("auto", description="auto / rewrite / expand")
    account_id: int = Field(0, description="出稿/投放的目标公众号; 0 = .env 默认账号")


class DecideApplyIn(BaseModel):
    days: int = Field(7, ge=1, le=90)
    push: bool = False
    force: bool = Field(False, description="忽略每日配额")
    limit: int = Field(0, ge=0, le=20, description="0 = 不额外限制")
    variants: int = Field(0, ge=0, le=5, description="0 = 听决策")
    account_id: int = Field(0, description="出稿/投放的目标公众号; 0 = .env 默认账号")


class PickIn(BaseModel):
    variant: int = Field(..., ge=1)


class PushIn(BaseModel):
    variant: int = Field(..., ge=1)
    account_id: int | None = Field(None, description="投到哪个号; 空 = 该任务记录的目标号")


class PushAllIn(BaseModel):
    only_safe: bool = True
    account_id: int | None = Field(None, description="只投这个号; 空 = 全部账号")


# ---------------------------------------------------------------- 多账号
class AccountIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=40)
    appid: str = ""
    appsecret: str = ""
    author: str = ""
    note: str = ""
    enabled: bool = True


class AccountPatch(BaseModel):
    """改账号。appsecret 留空 = 不改动(避免编辑时被清空)。"""

    name: str | None = None
    appid: str | None = None
    appsecret: str | None = None
    author: str | None = None
    note: str | None = None
    enabled: bool | None = None


# ---------------------------------------------------------------- 养号稿
class NurtureIn(BaseModel):
    direction: str = Field("", description="自定义立意; 空 = 从方向池里挑")
    variants: int = Field(1, ge=1, le=3)
    push: bool = Field(False, description="生成后直接投草稿箱")
    force: bool = Field(False, description="忽略 3 天间隔, 立即生成")
    account_id: int = Field(0, description="目标公众号")


class NurtureBacklogIn(BaseModel):
    account_id: int = Field(0, description="目标公众号")
    limit: int = Field(0, ge=0, le=20,
                       description="本次最多投几篇; 0 = 今日剩余额度")
    force: bool = Field(False, description="无视每日额度(排障用, 会被风控)")


# ---------------------------------------------------------------- mp 登录态 / 续期
class MpImportIn(BaseModel):
    cookie: str = Field(..., min_length=10, description="完整 Cookie 字符串")
    name: str = ""
    group: str = Field("", description="代理分组")
    ua: str = ""
    proxy: str = ""
    dry_run: bool = False
    require_permit: bool = True


class MpLoginIn(BaseModel):
    account_id: int = Field(0, description="覆盖已有号；0 = 按扫码结果新增/匹配")
    name: str = ""
    group: str = ""
    ua: str = ""
    proxy: str = ""
    timeout: int = Field(300, ge=60, le=900)
    require_permit: bool = True


class MpRefreshProfileIn(BaseModel):
    account_id: int
    group: str = ""
    ua: str = ""
    proxy: str = ""


class MpEnableIn(BaseModel):
    enabled: bool
    note: str = ""


class MpProxyIn(BaseModel):
    label: str = ""
    url: str = Field(..., min_length=8, description="socks5://user:pass@host:port")
    group: str = ""
    note: str = ""


class MpProxyCheckIn(BaseModel):
    ids: list[int] = Field(default_factory=list, description="空 = 全部")


class MpProxyAssignIn(BaseModel):
    account_id: int
    proxy_id: int = Field(..., ge=0, description="0 = 清空（本机 IP）")


class MpSwitchIn(BaseModel):
    account_id: int
    force: bool = True


# ---------------------------------------------------------------- 授权 / 团队 / 备份
class LicenseActivateIn(BaseModel):
    key: str = Field(..., min_length=20, description="发行方签发的授权码")


class TeamLoginIn(BaseModel):
    username: str = Field(..., min_length=2, max_length=32)
    password: str = Field(..., min_length=1, max_length=200)


class TeamBootstrapIn(BaseModel):
    username: str = Field(..., min_length=2, max_length=32)
    password: str = Field(..., min_length=8, max_length=200)
    display_name: str = ""
    token: str = Field("", description="公网部署时的 BOOTSTRAP_TOKEN")


class TeamUserIn(BaseModel):
    username: str = Field(..., min_length=2, max_length=32)
    password: str = Field(..., min_length=8, max_length=200)
    role: str = Field("operator", description="admin / operator / viewer")
    display_name: str = ""
    note: str = ""


class TeamUserPatchIn(BaseModel):
    role: str | None = None
    enabled: bool | None = None
    display_name: str | None = None
    password: str | None = Field(None, min_length=8, max_length=200)
    note: str | None = None


class BackupCreateIn(BaseModel):
    reason: str = Field("manual", max_length=40)


class BackupRestoreIn(BaseModel):
    confirm: bool = Field(False, description="必须显式 true，防止误触")


class MpTagsIn(BaseModel):
    tags: str = Field("", max_length=300, description="逗号分隔；空 = 清空")


class MpBulkIn(BaseModel):
    ids: list[int] = Field(..., min_length=1, max_length=200)
    enabled: bool | None = None
    add_tags: str = Field("", max_length=300)
    remove_tags: str = Field("", max_length=300)


class MpProxyImportIn(BaseModel):
    text: str = Field(..., min_length=1, description="每行一条；支持 label,url,group,expires")
    group: str = Field("", description="未写分组时的默认组")


class MpProxyMetaIn(BaseModel):
    expires_on: str | None = Field(None, description="YYYY-MM-DD；空串 = 清空")
    extract_url: str | None = Field(None, description="服务商提取/续期链接；不返回前端")
    note: str | None = None


class AlertMuteIn(BaseModel):
    hours: float = Field(12, ge=0.1, le=720, description="静默小时数")


# ---------------------------------------------------------------- 定时发表
class PublishScheduleIn(BaseModel):
    """建一条定时发表。

    ★ mode=mass 时必须同时给 confirm_mass=true —— 群发推全部粉丝，
      每号每天一次（以账号实际权限为准），要求前端做二次勾选，后端再校验一次。
    """

    account_id: int = Field(0, description="目标公众号 id；0 = 默认 mp 号")
    appmsgid: str = Field(..., min_length=1, max_length=64,
                          description="草稿箱里的 appmsgid")
    mode: str = Field("publish", pattern="^(publish|mass)$",
                      description="publish = 发表(进推荐流) / mass = 群发")
    at: str = Field("", max_length=40,
                    description='YYYY-MM-DD HH:MM；空 = 尽快(1 分钟后)')
    task_id: int = Field(0, ge=0, description="rewrite_tasks.id，用于补标题/白名单")
    confirm_mass: bool = Field(False, description="群发必须显式 true")
    notify: bool = Field(False, description="发表时在确认窗勾「群发通知」(仅 mode=publish)")


# ---------------------------------------------------------------- 自动开关
class SwitchesIn(BaseModel):
    """设置页切换自动流水线开关。未出现的键不动。

    ★ 打开 `wx_freepublish` / `publish_mass` 会真的在到点自动发表/群发，
      必须带 `confirm=True`；关闭不需要。
    """

    wx_freepublish: bool | None = Field(
        None, description="总闸 WX_ALLOW_FREEPUBLISH：允许真的点「发表」")
    publish_mass: bool | None = Field(
        None, description="群发开关 PUBLISH_ALLOW_MASS：依赖总闸")
    merge: bool | None = Field(
        None, description="每日自动合并 PUBLISH_AUTO_MERGE")
    nurture_publish: bool | None = Field(
        None, description="养号稿每日单发 NURTURE_PUBLISH_ENABLED")
    generation: bool | None = Field(
        None, description="每日出稿 GENERATION_AUTO")
    confirm: bool = Field(False, description="打开危险开关时必须显式 true")


# ---------------------------------------------------------------- 每日合并
class MergeRunIn(BaseModel):
    """立即把今天各号待合并的草稿合成多图文（异步任务）。"""

    account_id: int = Field(0, ge=0, description="只合并这个号；0 = 全部启用号")
    dry_run: bool = Field(False, description="只列出将合并哪些篇，不建草稿不删原稿")

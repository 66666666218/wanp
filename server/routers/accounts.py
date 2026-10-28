"""多账号路由: 列表 / 新增 / 修改 / 删除 / 设默认"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from core import accounts, db
from server.schemas import AccountIn, AccountPatch

router = APIRouter(tags=["accounts"])


def _view(a: accounts.Account) -> dict:
    d = accounts.public(a)
    try:
        d["stats"] = db.account_stats(a.id)
    except Exception:  # noqa: BLE001
        d["stats"] = {"rewritten": 0, "drafted": 0, "nurture": 0}
    return d


@router.get("/accounts")
def list_accounts() -> dict:
    """账号列表。**永远不回显 appsecret**，只回是否已配置 + AppID 后 4 位。

    `env_configured` 单独回一个布尔：.env 里没填凭证时 id=0 这个虚拟账号
    不会出现在 items 里（列表只列真实存在的账号），前端据此显示"还没配号"的引导。
    """
    items = [_view(a) for a in accounts.list_accounts()]
    d = accounts.default_account()
    from config.settings import settings

    return {"items": items, "default_id": (d.id if d else None), "count": len(items),
            "env_id": accounts.ENV_ID,
            "env_configured": bool(settings.wx_appid and settings.wx_appsecret)}


@router.post("/accounts")
def add_account(body: AccountIn) -> dict:
    aid = accounts.add(body.name, body.appid, body.appsecret, body.author,
                       body.note, body.enabled)
    # 第一个落库的账号自动设成默认，省一步手动操作
    if len([a for a in accounts.list_accounts() if a.id != accounts.ENV_ID]) == 1:
        accounts.set_default(aid)
    return {"ok": True, "id": aid}


@router.post("/accounts/{aid}")
def update_account(aid: int, body: AccountPatch) -> dict:
    if accounts.get(aid) is None:
        raise HTTPException(404, detail="账号不存在")
    ok = accounts.update(aid, **body.model_dump(exclude_unset=True))
    if not ok:
        raise HTTPException(
            400,
            detail="没有可更新的字段" if aid != accounts.ENV_ID else
            ".env 默认账号请在 .env 里改, 或在网站上新增一个账号")
    return {"ok": True}


@router.delete("/accounts/{aid}")
def delete_account(aid: int) -> dict:
    if aid == accounts.ENV_ID:
        raise HTTPException(400, detail=".env 默认账号不能删除, 请直接改 .env")
    if not accounts.delete(aid):
        raise HTTPException(404, detail="账号不存在")
    return {"ok": True, "note": "历史成稿记录保留, 只解绑了账号配置"}


@router.post("/accounts/{aid}/default")
def make_default(aid: int) -> dict:
    if accounts.get(aid) is None:
        raise HTTPException(404, detail="账号不存在")
    accounts.set_default(aid)
    return {"ok": True, "default_id": aid}


@router.get("/accounts/probe")
def probe_accounts(deep: bool = True, account_id: int | None = None) -> dict:
    """逐号体检：真调接口验证 token 与草稿箱权限。

    ★ deep=True 会**真的**去取 access_token 并读草稿箱条数（每个号 2 次调用），
      所以不自动跑 —— 只在用户点「体检」时触发。deep=False 只查本地配置。
    """
    from publishers import probe as _probe

    items = ([_probe.probe(account_id, deep=deep)] if account_id is not None
             else _probe.probe_all(deep=deep))
    return {
        "items": [r.to_dict() for r in items],
        "summary": _probe.summarize(items),
        "labels": _probe.VERDICT_LABEL,
        "ok": all(r.verdict == "ok" for r in items) and bool(items),
    }

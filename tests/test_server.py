"""后端接口回归测试(FastAPI TestClient)

覆盖三件最容易悄悄坏掉的事:
  1. 只读接口还返回 200 且结构不变(前端靠字段名吃饭)
  2. 鉴权开关真的生效(token 空 = 放行; 非空 = /api/* 要 Bearer)
  3. SPA 兜底与目录穿越 —— 静态托管写错就会把 .env 之类的东西吐出去

不联网、不洗稿、不投草稿。
"""
import types
import unittest
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from config.settings import settings
from server.main import create_app


class ServerTestBase(unittest.TestCase):
    def setUp(self):
        self._token = settings.api_token
        settings.api_token = ""              # 默认走"本机免登录"
        self.c = TestClient(create_app())

    def tearDown(self):
        settings.api_token = self._token


class TestSystem(ServerTestBase):
    def test_health(self):
        r = self.c.get("/api/health")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertTrue(d["ok"])
        self.assertIn("version", d)
        self.assertIn("frontend_built", d)

    def test_stats_shape(self):
        r = self.c.get("/api/stats")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        for k in ("candidates", "swapped", "pending", "rewritten", "drafted",
                  "tokens", "cost", "quota_used", "quota_cap"):
            self.assertIn(k, d)
        self.assertIsInstance(d["quota_cap"], int)

    def test_config_never_leaks_secret(self):
        """凭证只能回"是否配置", 绝不能把明文带出去。"""
        with patch.object(settings, "wx_appid", "wxSECRETappid9999"), \
             patch.object(settings, "wx_appsecret", "SUPER_SECRET_VALUE"), \
             patch.object(settings, "llm_api_key", "sk-LEAKED-KEY"):
            r = self.c.get("/api/config")
            body = r.text
        self.assertEqual(r.status_code, 200)
        for leak in ("SUPER_SECRET_VALUE", "sk-LEAKED-KEY"):
            self.assertNotIn(leak, body)
        # AppID 不是敏感信息, 允许露出后 4 位帮助核对
        self.assertNotIn("wxSECRETappid9999", body)
        self.assertIn("9999", body)

    def test_quota(self):
        r = self.c.get("/api/quota")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        keys = {i["key"] for i in d["items"]}
        self.assertEqual(keys, {"fetch", "image", "wx_api", "llm"})
        self.assertTrue(d["facts"])
        self.assertIn("draft_limit", d["wx"])
        # 采集不该出现在公众号接口那一栏
        wx = next(i for i in d["items"] if i["key"] == "wx_api")
        self.assertIn("投草稿", wx["note"])


class TestReadOnlyRoutes(ServerTestBase):
    def test_candidates(self):
        r = self.c.get("/api/candidates?days=30&limit=5")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertIn("items", d)
        self.assertLessEqual(len(d["items"]), 5)
        if d["items"]:
            it = d["items"][0]
            for k in ("article_id", "title", "url", "swapped", "my_links"):
                self.assertIn(k, it)

    def test_tasks(self):
        r = self.c.get("/api/tasks")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertIn("items", d)
        self.assertIsInstance(d["items"], list)

    def test_jobs(self):
        r = self.c.get("/api/jobs")
        self.assertEqual(r.status_code, 200)
        self.assertIn("items", r.json())

    def test_decisions_small_pool(self):
        r = self.c.get("/api/decisions?pool=3")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertLessEqual(len(d["items"]), 3)
        if d["items"]:
            it = d["items"][0]
            # 八因子 + 热度窗口(heat) + 数据记忆(memory)。★ 前端是按数组遍历画图的,
            # 这里锁数量只是为了"因子被别人误删"能被测试抓到。
            self.assertEqual(len(it["factors"]), 9)
            self.assertIn(it["action"], ("publish", "hold", "skip"))

    def test_unknown_api_is_json_404(self):
        r = self.c.get("/api/nope")
        self.assertEqual(r.status_code, 404)
        self.assertIn("detail", r.json())


class TestAccountsRoutes(ServerTestBase):
    """多账号接口 —— 只测读与"拒绝写"的分支，不在用户真实库里留垃圾。"""

    def test_list_shape(self):
        r = self.c.get("/api/accounts")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        for k in ("items", "default_id", "count", "env_id", "env_configured"):
            self.assertIn(k, d)
        self.assertEqual(d["count"], len(d["items"]))

    def test_never_leaks_secret(self):
        with patch.object(settings, "wx_appid", "wxLEAKappid8888"), \
                patch.object(settings, "wx_appsecret", "LEAK_ME_PLEASE"):
            r = self.c.get("/api/accounts")
        self.assertNotIn("LEAK_ME_PLEASE", r.text)
        self.assertNotIn("wxLEAKappid8888", r.text)      # 连完整 AppID 也不给
        env = next(i for i in r.json()["items"] if i["source"] == "env")
        self.assertTrue(env["secret_set"])
        self.assertEqual(env["appid_tail"], "8888")

    def test_env_account_cannot_be_deleted(self):
        r = self.c.delete("/api/accounts/0")
        self.assertEqual(r.status_code, 400)
        self.assertIn(".env", r.json()["detail"])

    def test_missing_account_404(self):
        self.assertEqual(self.c.delete("/api/accounts/99999").status_code, 404)
        self.assertEqual(self.c.post("/api/accounts/99999/default").status_code, 404)

    def test_add_requires_name(self):
        r = self.c.post("/api/accounts", json={"name": "", "appid": "x"})
        self.assertEqual(r.status_code, 422)


class TestNurtureRoutes(ServerTestBase):
    def test_status_shape(self):
        r = self.c.get("/api/nurture")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        st = d["status"]
        for k in ("enabled", "interval_days", "due", "last_text", "next_text",
                  "days_left", "count", "directions"):
            self.assertIn(k, st)
        self.assertGreaterEqual(st["interval_days"], 1)
        self.assertIsInstance(d["items"], list)

    def test_items_carry_account_name(self):
        d = self.c.get("/api/nurture").json()
        for it in d["items"]:
            self.assertTrue(it["account_name"])          # 前端要显示"这个稿投给哪个号"
            self.assertLess(it["article_id"], 0)         # 养号稿用负数 id

    def test_not_due_returns_400_not_a_job(self):
        """没到期又不 force → 400 并告诉你下次什么时候，不能白排一个任务。"""
        from pipeline import nurture

        with patch.object(nurture, "status", lambda *a, **kw: {
                "enabled": True, "interval_days": 3, "last_at": 1, "last_text": "2026-01-01 10:00",
                "due": False, "next_at": 9, "next_text": "2026-01-04 10:00",
                "days_left": 2, "count": 1, "directions": 24}):
            r = self.c.post("/api/nurture", json={"force": False})
        self.assertEqual(r.status_code, 400)
        self.assertIn("2026-01-04", r.json()["detail"])

    def test_bad_variants_rejected(self):
        r = self.c.post("/api/nurture", json={"variants": 9})
        self.assertEqual(r.status_code, 422)


class TestTasksFilters(ServerTestBase):
    def test_kind_filter(self):
        for kind in ("resource", "nurture", "all"):
            r = self.c.get(f"/api/tasks?limit=5&kind={kind}")
            self.assertEqual(r.status_code, 200, kind)
            self.assertEqual(r.json()["kind"], kind)

    def test_bad_kind_rejected(self):
        self.assertEqual(self.c.get("/api/tasks?kind=bogus").status_code, 422)

    def test_account_filter(self):
        r = self.c.get("/api/tasks?limit=5&account_id=0")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["account_id"], 0)


class TestSpaFallback(ServerTestBase):
    def test_root_and_deep_link(self):
        for path in ("/", "/decide", "/tasks/some-id"):
            r = self.c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn("text/html", r.headers.get("content-type", ""), path)

    def test_no_path_traversal(self):
        for path in ("/.env", "/../.env", "/%2e%2e%2f.env", "/..%2f..%2f.env"):
            r = self.c.get(path)
            # 要么 404, 要么只是 index.html; 绝不能是 .env 的内容
            self.assertNotIn("WX_APPSECRET", r.text, path)
            self.assertNotIn("DEEPSEEK_API_KEY", r.text, path)


class TestAuth(ServerTestBase):
    def test_token_mode(self):
        settings.api_token = "t0ken-for-test"

        # 免鉴权的两个口子
        self.assertEqual(self.c.get("/api/health").status_code, 200)
        self.assertEqual(self.c.get("/api/docs").status_code, 200)

        # 业务接口: 无 token / 错 token 都 401
        self.assertEqual(self.c.get("/api/stats").status_code, 401)
        self.assertEqual(
            self.c.get("/api/stats", headers={"Authorization": "Bearer wrong"}).status_code, 401)
        # 对 token 才放行
        r = self.c.get("/api/stats", headers={"Authorization": "Bearer t0ken-for-test"})
        self.assertEqual(r.status_code, 200)

    def test_static_still_open(self):
        """前端静态资源不拦 —— 否则登录页都加载不出来。"""
        settings.api_token = "t0ken-for-test"
        self.assertEqual(self.c.get("/").status_code, 200)


def test_choose_variant_prefers_picked():
    """批量投放要尊重已选定版, 不能自己按分数重选。"""
    from server.routers.tasks import _choose_variant

    rows = [
        {"variant_no": 1, "picked": False, "compliance": "clean", "orig_score": 99,
         "image_count": 6, "flavor_score": 90},
        {"variant_no": 2, "picked": True, "compliance": "clean", "orig_score": 90,
         "image_count": 2, "flavor_score": 90},
    ]
    assert _choose_variant(rows)["variant_no"] == 2


def test_choose_variant_falls_back_to_best_quality():
    from server.routers.tasks import _choose_variant

    rows = [
        {"variant_no": 1, "picked": False, "compliance": "warn", "orig_score": 99,
         "image_count": 6, "flavor_score": 90},
        {"variant_no": 2, "picked": False, "compliance": "clean", "orig_score": 90,
         "image_count": 2, "flavor_score": 90},
    ]
    assert _choose_variant(rows)["variant_no"] == 2


def test_choose_variant_prefers_fact_clean():
    """事实待核的版本不该因为原创度更高而被优先投。"""
    from server.routers.tasks import _choose_variant

    rows = [
        {"variant_no": 1, "picked": False, "compliance": "clean", "orig_score": 99,
         "image_count": 6, "facts": ["500页"], "facts_missing": [], "flavor_score": 90},
        {"variant_no": 2, "picked": False, "compliance": "clean", "orig_score": 90,
         "image_count": 2, "facts": [], "facts_missing": [], "flavor_score": 90},
    ]
    assert _choose_variant(rows)["variant_no"] == 2


def test_choose_variant_prefers_natural_prose():
    """批量投放的选版必须看文风分: 文风高的版本优先, 哪怕原创分略低。

    ★ 这正是"批量投放绕过 AI 味闸"的回归测试 —— 以前 _choose_variant 自己写了一套
      max(key=), 里面没有 flavor_score。
    """
    from server.routers.tasks import _choose_variant

    rows = [
        {"variant_no": 1, "picked": False, "compliance": "clean", "orig_score": 99,
         "image_count": 6, "facts": [], "facts_missing": [], "flavor_score": 40},
        {"variant_no": 2, "picked": False, "compliance": "clean", "orig_score": 95,
         "image_count": 2, "facts": [], "facts_missing": [], "flavor_score": 92},
    ]
    assert _choose_variant(rows)["variant_no"] == 2


def test_choose_variant_tolerates_missing_fields():
    """精简行(dict 不带 facts/flavor_score 等列)不能让批量投放崩。"""
    from server.routers.tasks import _choose_variant

    rows = [
        {"variant_no": 1, "picked": False, "compliance": "clean", "orig_score": 99},
        {"variant_no": 2, "picked": False, "compliance": "clean", "orig_score": 90},
    ]
    assert _choose_variant(rows)["variant_no"] == 1


# ---------------------------------------------------------------- push-all 质量闸
def _push_all_row(vno, flavor, picked=False, orig=90):
    """_groups 产出的变体行(只放 push_all 用到的字段)。"""
    return {"variant_no": vno, "status": "rewritten", "has_html": True,
            "compliance": "clean", "orig_level": "safe", "new_title": f"成稿{vno}",
            "flavor_score": flavor, "picked": picked, "orig_score": orig,
            "image_count": 2, "facts": [], "facts_missing": []}


def _fake_groups(variants):
    return [{"article_id": 777, "src_title": "原文", "variants": variants}]


def _run_push_all(monkeypatch, groups, min_flavor=60):
    """跑 push_all 的同步部分: 假 _groups、假 job、假 _push_one; 返回 (结果, 被投的版本)。"""
    from fastapi import HTTPException
    from server import jobs as jobs_mod
    from server.routers import tasks as tm

    monkeypatch.setattr(settings, "auto_push_min_flavor", min_flavor)
    monkeypatch.setattr(tm, "_groups", lambda **kw: groups)
    pushed: list[int] = []

    def fake_push_one(aid, variant, acct):
        pushed.append(variant)
        return {"account_name": "号A"}

    monkeypatch.setattr(tm, "_push_one", fake_push_one)

    class DummyJob:
        id = "job-test"

        def __init__(self):
            self.result = {}

        def update(self, **kw):
            pass

    monkeypatch.setattr(jobs_mod.runner, "submit",
                        lambda kind, fn, **kw: (setattr(DummyJob, "result", fn(DummyJob())) or DummyJob()))

    class Body:
        only_safe = True
        account_id = None

    try:
        tm.push_all(Body())
    except HTTPException as e:
        return {"error": e.detail}, pushed
    return {"ok": True}, pushed


def test_push_all_applies_flavor_gate(monkeypatch):
    """批量投放必须与调度器同一道 AI 味闸: 全部版本 AI 味偏重时该篇整体跳过。"""
    groups = _fake_groups([_push_all_row(1, 30), _push_all_row(2, 40)])
    out, pushed = _run_push_all(monkeypatch, groups, min_flavor=60)
    assert "error" in out, "全部重 AI 味应被拦下"
    assert "文风分" in out["error"]
    assert pushed == []


def test_push_all_keeps_natural_versions(monkeypatch):
    """有达标版本时, 只从达标版本里选(不投 AI 味重的那版)。"""
    groups = _fake_groups([_push_all_row(1, 30), _push_all_row(2, 95)])
    out, pushed = _run_push_all(monkeypatch, groups, min_flavor=60)
    assert out.get("ok"), out
    assert pushed == [2], "应投达标的 v2, 而不是 AI 味重的 v1"


def test_push_all_gate_can_be_disabled(monkeypatch):
    """min_flavor=0 关闭闸门, 老数据(flavor 虚低)也能照常投。"""
    groups = _fake_groups([_push_all_row(1, 30)])
    out, pushed = _run_push_all(monkeypatch, groups, min_flavor=0)
    assert out.get("ok"), out
    assert pushed == [1]


if __name__ == "__main__":
    unittest.main()


class TestMpRoutes(ServerTestBase):
    def test_mp_health(self):
        r = self.c.get("/api/mp/health")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertIn("accounts", d)
        self.assertIn("proxies", d)
        self.assertIn("只建草稿", d["safety"])

    def test_mp_accounts_never_leak_secrets(self):
        r = self.c.get("/api/mp/accounts")
        self.assertEqual(r.status_code, 200)
        body = r.text
        self.assertNotIn("slave_sid", body)
        self.assertNotIn("data_ticket", body)
        self.assertNotIn("cookies_blob", body)
        self.assertIn("items", r.json())

    def test_mp_proxies_and_identity(self):
        self.assertEqual(self.c.get("/api/mp/proxies").status_code, 200)
        self.assertEqual(self.c.get("/api/mp/identity").status_code, 200)
        self.assertEqual(self.c.get("/api/mp/renew/report?days=7").status_code, 200)

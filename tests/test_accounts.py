"""多账号数据层测试

运行: python -m unittest discover -s tests -v
覆盖: .env 虚拟账号 / 落库账号增删改 / secret 不回显 / 默认账号优先级 / 统计
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings  # noqa: E402
from core import accounts, db  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gzh_acct_"))
        self._db = settings.db_path
        self._appid = settings.wx_appid
        self._secret = settings.wx_appsecret
        settings.db_path = str(self.tmp / "t.db")
        # 默认把 .env 账号关掉，各用例按需打开
        settings.wx_appid = ""
        settings.wx_appsecret = ""

    def tearDown(self) -> None:
        settings.db_path = self._db
        settings.wx_appid = self._appid
        settings.wx_appsecret = self._secret
        shutil.rmtree(self.tmp, ignore_errors=True)

    def use_env_account(self):
        settings.wx_appid = "wxabcdef1234567890"
        settings.wx_appsecret = "s3cr3t"


class TestAccounts(_Base):
    def test_empty_when_nothing_configured(self):
        self.assertEqual(accounts.list_accounts(), [])
        self.assertIsNone(accounts.default_account())
        self.assertIsNone(accounts.get(accounts.ENV_ID))

    def test_env_default_account_id_is_honored(self):
        """.env 的 DEFAULT_ACCOUNT_ID 在库里没标默认时生效（纯 cron 场景用得上）"""
        a1 = accounts.add("一号")
        a2 = accounts.add("二号")
        old = settings.default_account_id
        try:
            settings.default_account_id = a2
            self.assertEqual(accounts.default_account().id, a2)
            # 库里标了默认就压过 .env
            accounts.set_default(a1)
            self.assertEqual(accounts.default_account().id, a1)
        finally:
            settings.default_account_id = old

    def test_env_account_comes_first(self):
        self.use_env_account()
        accounts.add("资源号")
        accts = accounts.list_accounts()
        self.assertEqual([a.id for a in accts], [accounts.ENV_ID, accts[1].id])
        self.assertEqual(accts[0].source, "env")
        self.assertTrue(accts[0].configured)
        self.assertEqual(accts[1].source, "db")

    def test_add_get_update_delete(self):
        aid = accounts.add("主号", "wxid001", "sec001", author="小编", note="测试")
        a = accounts.get(aid)
        self.assertIsNotNone(a)
        self.assertEqual(a.name, "主号")
        self.assertEqual(a.author, "小编")
        self.assertTrue(a.configured)

        self.assertTrue(accounts.update(aid, name="主号改名"))
        self.assertEqual(accounts.get(aid).name, "主号改名")

        self.assertTrue(accounts.delete(aid))
        self.assertIsNone(accounts.get(aid))

    def test_empty_secret_does_not_wipe(self):
        """编辑账号时 secret 输入框留空 = 不改，不能被清空"""
        aid = accounts.add("主号", "wxid001", "sec001")
        accounts.update(aid, name="改个名", appsecret="")
        a = accounts.get(aid)
        self.assertEqual(a.appsecret, "sec001")
        self.assertEqual(a.name, "改个名")

    def test_env_account_is_read_only(self):
        self.use_env_account()
        self.assertFalse(accounts.update(accounts.ENV_ID, name="改名"))
        self.assertFalse(accounts.delete(accounts.ENV_ID))
        self.assertEqual(accounts.get(accounts.ENV_ID).name, ".env 默认账号")

    def test_update_unknown_id(self):
        self.assertFalse(accounts.update(99999, name="x"))

    def test_default_priority(self):
        self.use_env_account()
        aid = accounts.add("库里的号", "wxid002", "sec002")
        # 没标 default → .env 账号优先
        self.assertEqual(accounts.default_account().id, accounts.ENV_ID)
        # 标了就听标了
        self.assertTrue(accounts.set_default(aid))
        self.assertEqual(accounts.default_account().id, aid)
        # 改回 .env
        self.assertTrue(accounts.set_default(accounts.ENV_ID))
        self.assertEqual(accounts.default_account().id, accounts.ENV_ID)

    def test_no_env_still_has_default(self):
        aid = accounts.add("唯一的号", "wxid003", "sec003")
        self.assertEqual(accounts.default_account().id, aid)

    def test_resolve_falls_back_to_default(self):
        aid = accounts.add("主号", "wxid004", "sec004")
        self.assertEqual(accounts.resolve(None).id, aid)
        self.assertEqual(accounts.resolve(88888).id, aid)      # 不存在的 id 也不炸
        self.assertEqual(accounts.resolve(aid).id, aid)

    def test_placeholder_never_configured(self):
        p = accounts.placeholder()
        self.assertFalse(p.configured)
        self.assertEqual(p.id, accounts.ENV_ID)

    def test_public_never_leaks_secret(self):
        aid = accounts.add("主号", "wxabcdef1234567890", "supersecret")
        d = accounts.public(accounts.get(aid))
        self.assertNotIn("appsecret", d)
        self.assertNotIn("supersecret", str(d))
        self.assertTrue(d["secret_set"])
        self.assertEqual(d["appid_tail"], "7890")
        self.assertIn("*", d["appid"])

    def test_account_stats(self):
        aid = accounts.add("主号")
        for i, (kind, status) in enumerate([("resource", "rewritten"),
                                            ("resource", "drafted"),
                                            ("nurture", "drafted"),
                                            ("resource", "dup")]):
            db.upsert_task(db.Task(article_id=200 + i, variant_no=1, account_id=aid,
                                   kind=kind, md_path="", html_path="", status=status))
        # 另一个号的数据不能算进来
        db.upsert_task(db.Task(article_id=299, variant_no=1, account_id=0, kind="resource",
                               md_path="", html_path="", status="rewritten"))
        st = db.account_stats(aid)
        self.assertEqual(st["rewritten"], 1)
        self.assertEqual(st["drafted"], 2)
        self.assertEqual(st["nurture"], 1)

    def test_duplicate_names_allowed(self):
        """名字只是本地标识，不强制唯一（两个号可能真叫同一个名）"""
        a = accounts.add("同名")
        b = accounts.add("同名")
        self.assertNotEqual(a, b)
        self.assertEqual(len(accounts.list_accounts()), 2)


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""赛道采集词回归（2026-11-24）。

锁的是"用户自建赛道 → 采集真的按这个赛道的词走"这条链路,不是实现细节:

1. 自建赛道的采集词必须进 collect_keywords —— 否则页面上设了「考公」、
   采集却只采兜底的老三样,看着像设置没保存。
2. rotate=False(手动采集口径)必须**全量**返回,不许把刚设的赛道词
   按时段轮转切掉;rotate=True(定时口径)保持原有轮转行为不变。
3. 没启用账号 / 没赛道词时退回兜底词,采集不许停。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Account, AccountProfile, Base, TrackDef  # noqa: E402
from app.services import tracks  # noqa: E402


def _db() -> Session:
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return Session(eng)


_ST = SimpleNamespace(default_keywords="兜底词A 网盘,兜底词B 网盘")


def test_custom_track_keywords_enter_collect() -> None:
    """自建赛道 + 启用号分派 → 该赛道的采集词必须出现在结果里。"""
    db = _db()
    tracks.define_track(db, name="考公", patterns=["考公", "公务员"],
                        keywords=["考公真题 网盘", "行测题库 网盘"])
    acc = Account(platform="tieba", enabled=True)
    db.add(acc)
    db.flush()
    db.add(AccountProfile(account_id=acc.id, domain="考公"))
    db.commit()

    kws = tracks.collect_keywords(db, _ST, rotate=False)
    assert "考公真题 网盘" in kws, kws
    assert "行测题库 网盘" in kws, kws


def test_rotate_false_returns_all_when_many_tracks() -> None:
    """多赛道词超过轮转上限时,rotate=False 仍全量,不切掉任何赛道词。"""
    db = _db()
    kws_wanted = [f"考公资料{i} 网盘" for i in range(12)]
    tracks.define_track(db, name="考公", patterns=["考公"], keywords=kws_wanted)
    acc = Account(platform="tieba", enabled=True)
    db.add(acc)
    db.flush()
    db.add(AccountProfile(account_id=acc.id, domain="考公"))
    db.commit()

    full = tracks.collect_keywords(db, _ST, rotate=False)
    assert len(full) > tracks._COLLECT_CAP, "测试前提:全量应超过轮转上限"
    for k in kws_wanted:
        assert k in full, f"rotate=False 漏了赛道词:{k}"


def test_no_track_falls_back_to_default() -> None:
    """没有启用账号/没分赛道 → 退回兜底词,采集不停。"""
    db = _db()
    assert tracks.collect_keywords(db, _ST, rotate=False) == [
        "兜底词A 网盘", "兜底词B 网盘"]


def test_harvest_api_uses_track_keywords_and_reports_them(monkeypatch) -> None:
    """★ 核心回归:手动采集接口不传词时按账号赛道采,并回显式词与来源。"""
    from app.api import pipeline as pl

    db = _db()
    tracks.define_track(db, name="考公", patterns=["考公"],
                        keywords=["考公真题 网盘"])
    acc = Account(platform="tieba", enabled=True)
    db.add(acc)
    db.flush()
    db.add(AccountProfile(account_id=acc.id, domain="考公"))
    db.commit()

    # 让 settings 指向测试兜底词,并 mock 掉真实采集(不发网络请求)
    monkeypatch.setattr("config.settings.get_settings", lambda: _ST)
    seen = {}

    def fake_harvest(_db, platform, kws, ck, lim, account=None):
        seen["kws"] = kws
        return {"rows": 0}

    monkeypatch.setattr("app.services.harvester.harvest", fake_harvest)

    stat = pl.harvest(pl.HarvestIn(platform="tieba"), db)
    assert "考公真题 网盘" in seen["kws"], seen["kws"]
    assert stat["keywords"] == seen["kws"], stat
    assert stat["keyword_source"] == "账号赛道", stat


def test_harvest_api_respects_explicit_keywords(monkeypatch) -> None:
    """用户显式给词时尊重它,来源标注为「指定关键词」。"""
    from app.api import pipeline as pl

    db = _db()
    monkeypatch.setattr("config.settings.get_settings", lambda: _ST)
    seen = {}

    def fake_harvest(_db, platform, kws, ck, lim, account=None):
        seen["kws"] = kws
        return {"rows": 0}

    monkeypatch.setattr("app.services.harvester.harvest", fake_harvest)

    stat = pl.harvest(pl.HarvestIn(platform="tieba",
                                   keywords=["临时词 网盘"]), db)
    assert seen["kws"] == ["临时词 网盘"]
    assert stat["keyword_source"] == "指定关键词", stat

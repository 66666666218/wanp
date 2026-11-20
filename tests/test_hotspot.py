"""热点桥(sources/hotspot.py)测试(全离线, 不碰真实 redian 库)。

核心要验证的是**匹配与分流**: 热点词能配上同题材文章, 并且按"有没有我方链"
分成 可加急 / 待转存 两条出口。redian 读库部分用注入的假数据替掉。
"""
from __future__ import annotations

from config.settings import settings
from sources import hotspot
from sources.hotspot import HotEvent, Matched


def _ev(title: str, plats=("weibo", "baidu"), pc: int = 2, peak: float = 120000.0):
    return HotEvent(title=title, platforms=list(plats), platform_count=pc,
                    peak_value=peak, last_seen="2026-11-20 10:00:00")


def _art(aid: int, title: str, swapped: bool, reads: int = 50):
    return {"article_id": aid, "title": title, "pan_urls": "https://pan.quark.cn/s/x",
            "my_pan_urls": "https://pan.quark.cn/s/mine" if swapped else "",
            "read_num": reads, "created_at": "2026-11-20 09:00:00",
            "swapped": swapped}


class TestMatch:
    def test_hot_title_matches_same_topic(self):
        evs = [_ev("今天是太阳雨 共享文档")]
        arts = [_art(1, "《今天是太阳雨》共享文档直达入口", swapped=True),
                _art(2, "Win11 调成灰度模式", swapped=True)]
        got = hotspot.match_articles(evs, arts)
        ids = [m.article_id for m in got]
        assert 1 in ids
        assert 2 not in ids, "无关题材不能因为共享 'Win11' 之类就配上"

    def test_ratio_gate_rejects_weak_match(self):
        evs = [_ev("太阳雨")]
        arts = [_art(1, "太阳", swapped=True)]
        assert hotspot.match_articles(evs, arts, ratio=0.9) == []

    def test_each_article_matched_once_to_hottest(self):
        evs = [_ev("今天是太阳雨", pc=3, peak=9e6),
               _ev("今天是太阳雨 共享文档", pc=2, peak=1e5)]
        arts = [_art(7, "《今天是太阳雨》共享文档", swapped=True)]
        got = hotspot.match_articles(evs, arts)
        assert len(got) == 1
        assert got[0].event.platform_count == 3, "同一篇只配热度最高的热点"

    def test_swapped_sorted_first(self):
        evs = [_ev("今天是太阳雨 共享文档")]
        arts = [_art(1, "《今天是太阳雨》共享文档 A", swapped=False),
                _art(2, "《今天是太阳雨》共享文档 B", swapped=True)]
        got = hotspot.match_articles(evs, arts)
        assert got[0].swapped is True


class TestScanSplit:
    """scan 要把结果分成两个桶: 已带链 → ready, 未转存 → pending。"""

    def test_split_ready_and_pending(self, monkeypatch):
        monkeypatch.setattr(settings, "hotspot_bridge", True)
        monkeypatch.setattr(settings, "hotspot_max_events", 5)
        monkeypatch.setattr(hotspot, "recent_events", lambda *a, **k: [
            _ev("今天是太阳雨 共享文档")])
        monkeypatch.setattr(hotspot, "_fetch_articles", lambda *a, **k: [
            _art(1, "《今天是太阳雨》共享文档 入口", swapped=True),
            _art(2, "《今天是太阳雨》共享文档 自取", swapped=False)])
        rep = hotspot.scan(days=3)
        assert [m.article_id for m in rep.ready] == [1]
        assert [m.article_id for m in rep.pending] == [2]
        assert rep  # __bool__

    def test_disabled_returns_empty(self, monkeypatch):
        monkeypatch.setattr(settings, "hotspot_bridge", False)
        assert not hotspot.scan()

    def test_no_events_returns_empty(self, monkeypatch):
        monkeypatch.setattr(settings, "hotspot_bridge", True)
        monkeypatch.setattr(hotspot, "recent_events", lambda *a, **k: [])
        assert not hotspot.scan()

    def test_pending_dedup_by_norm_title(self, monkeypatch):
        monkeypatch.setattr(settings, "hotspot_bridge", True)
        monkeypatch.setattr(settings, "hotspot_max_events", 5)
        monkeypatch.setattr(hotspot, "recent_events", lambda *a, **k: [
            _ev("今天是太阳雨 共享文档")])
        # 两篇标题归一后相同(只差标点), 提醒里应只留一条
        monkeypatch.setattr(hotspot, "_fetch_articles", lambda *a, **k: [
            _art(1, "《今天是太阳雨》共享文档", swapped=False),
            _art(2, "今天是太阳雨 共享文档！", swapped=False)])
        rep = hotspot.scan(days=3)
        assert len(rep.pending) == 1


class TestReports:
    def test_pending_lines_human_readable(self):
        m = Matched(event=_ev("今天是太阳雨"), article_id=9,
                    title="今天是太阳雨 共享文档", swapped=False)
        rep = hotspot.BridgeReport(events=[_ev("x")], pending=[m])
        line = hotspot.pending_lines(rep)[0]
        assert "#9" in line and "太阳雨" in line and "转存" in line

    def test_report_text(self):
        rep = hotspot.BridgeReport(events=[_ev("a")], ready=[Matched(
            event=_ev("a"), article_id=1, title="t", swapped=True)])
        text = hotspot.report_text(rep)
        assert "热点桥" in text and "可加急" in text


class TestBurstHotspotWiring:
    """burst.hotspot_tick 的两条出口都要走通, 且没有 ready/pending 时不写提醒。"""

    def test_tick_emits_ready_and_pending(self, monkeypatch):
        from pipeline import burst

        rep = hotspot.BridgeReport(
            events=[_ev("太阳雨")],
            ready=[Matched(event=_ev("太阳雨"), article_id=1, title="A", swapped=True)],
            pending=[Matched(event=_ev("太阳雨"), article_id=2, title="B", swapped=False)])
        sent: list[str] = []
        monkeypatch.setattr(settings, "burst_enabled", True)
        monkeypatch.setattr(settings, "hotspot_bridge", True)
        monkeypatch.setattr(hotspot, "scan", lambda *a, **k: rep)
        monkeypatch.setattr(burst, "_post_webhook", lambda t: sent.append(t) or True)
        monkeypatch.setattr(burst, "_write_alert", lambda rec: None)
        monkeypatch.setattr(burst, "_load_state",
                            lambda: {"generated": {}, "articles": {}, "alerted": {}})
        monkeypatch.setattr(burst, "_save_state", lambda d: None)

        msgs = burst.hotspot_tick(days=3)
        joined = " ".join(msgs)
        assert "热点" in joined
        assert any("热点加急" in s for s in sent), "ready 应发加急提醒"
        assert any("待转存" in s for s in sent), "pending 应发待转存提醒"

    def test_tick_empty_bridge_no_noise(self, monkeypatch):
        from pipeline import burst

        monkeypatch.setattr(settings, "burst_enabled", True)
        monkeypatch.setattr(settings, "hotspot_bridge", True)
        monkeypatch.setattr(hotspot, "scan", lambda *a, **k: hotspot.BridgeReport())
        sent: list[str] = []
        monkeypatch.setattr(burst, "_post_webhook", lambda t: sent.append(t) or True)
        assert burst.hotspot_tick() == []
        assert sent == []

    def test_hotspot_dedup_per_day(self, monkeypatch):
        """同一热点当天只提醒一次, 不能每 10 分钟刷一遍。"""
        from pipeline import burst

        rep = hotspot.BridgeReport(
            events=[_ev("太阳雨")],
            ready=[Matched(event=_ev("太阳雨"), article_id=1, title="A", swapped=True)])
        state = {"generated": {}, "articles": {}, "alerted": {}, "hotspot_alerted": {}}
        monkeypatch.setattr(settings, "burst_enabled", True)
        monkeypatch.setattr(settings, "hotspot_bridge", True)
        monkeypatch.setattr(hotspot, "scan", lambda *a, **k: rep)
        monkeypatch.setattr(burst, "_load_state", lambda: state)
        monkeypatch.setattr(burst, "_save_state", lambda d: None)
        monkeypatch.setattr(burst, "_post_webhook", lambda t: True)
        monkeypatch.setattr(burst, "_write_alert", lambda rec: None)

        first = burst.hotspot_tick()
        second = burst.hotspot_tick()
        assert first, "第一次应提醒"
        assert second == [], "当天第二次不应再提醒"

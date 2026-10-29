"""按号每日配额（DAILY_QUOTA_OVERRIDES）的解析与取值。"""
from __future__ import annotations

from config.settings import Settings, _parse_quota_overrides


def test_parse_quota_overrides_formats() -> None:
    assert _parse_quota_overrides("5:3,6:3") == {5: 3, 6: 3}
    assert _parse_quota_overrides("5=3， 6:2") == {5: 3, 6: 2}
    assert _parse_quota_overrides("") == {}
    assert _parse_quota_overrides("bad,0:3,-1:2,7:") == {}


def test_quota_for_falls_back_to_global(monkeypatch) -> None:
    monkeypatch.setenv("DAILY_QUOTA", "2")
    monkeypatch.setenv("DAILY_QUOTA_OVERRIDES", "5:3,6:3")
    s = Settings()
    assert s.quota_for(None) == 2      # 全局口径
    assert s.quota_for(1) == 2         # 未覆盖
    assert s.quota_for(5) == 3         # 强号保留 3
    assert s.quota_for(6) == 3
    assert s.quota_for(999) == 2


def test_quota_for_without_overrides(monkeypatch) -> None:
    # 空字符串在 _get 里等价于"未设置"，会回落到 .env；这里直接清掉 .env 层。
    monkeypatch.setattr("config.settings._local_env", {})
    monkeypatch.setenv("DAILY_QUOTA", "2")
    monkeypatch.delenv("DAILY_QUOTA_OVERRIDES", raising=False)
    s = Settings()
    assert s.quota_for(5) == 2

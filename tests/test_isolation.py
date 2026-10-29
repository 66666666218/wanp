"""多号防关联评分：重合维度、分数、禁用号排除。"""
from __future__ import annotations

import json

from core import mp_isolation
from publishers.mp_session import MPAccount


def acct(aid: int, **kw) -> MPAccount:
    base = dict(id=aid, name=f"A{aid}", bizuin=str(aid), enabled=True)
    base.update(kw)
    return MPAccount(**base)


def prof(**kw) -> str:
    base = {
        "viewport": {"width": 1920, "height": 1080},
        "device_scale_factor": 1.0,
        "hardware_concurrency": 8,
        "device_memory": 8,
        "canvas_noise": 3,
        "audio_noise": 0.0001,
        "webgl_vendor": "Google Inc.",
        "webgl_renderer": "ANGLE",
        "geolocation": {"latitude": 31.2, "longitude": 121.4},
    }
    base.update(kw)
    return json.dumps(base, ensure_ascii=False)


def test_identical_accounts_are_high_risk():
    a = acct(1, fingerprint="fp1", ua="ua1", proxy="socks5://u:p@1.1.1.1:1", browser_profile=prof())
    b = acct(2, fingerprint="fp1", ua="ua1", proxy="socks5://u:p@1.1.1.1:1", browser_profile=prof())
    res = mp_isolation.audit([a, b], proxies=[])
    assert res["summary"]["high"] == 2
    assert len(res["pairs"]) == 1
    issues = set(res["pairs"][0]["issues"])
    assert {"登录指纹相同", "代理出口相同", "浏览器指纹档案相同", "UA 相同"} <= issues
    assert res["items"][0]["score"] == 100
    assert res["items"][0]["proxy"] == "socks5://***@1.1.1.1:1"
    assert "u:p" not in res["items"][0]["proxy"]


def test_distinct_accounts_are_clear():
    a = acct(1, fingerprint="fp1", ua="ua1", proxy="socks5://u:p@1.1.1.1:1", browser_profile=prof())
    b = acct(2, fingerprint="fp2", ua="ua2", proxy="socks5://u:p@2.2.2.2:2",
             browser_profile=prof(canvas_noise=9, geolocation={"latitude": 30.0, "longitude": 110.0}))
    res = mp_isolation.audit([a, b], proxies=[])
    assert res["summary"]["clear"] == 2
    assert res["pairs"] == []


def test_same_exit_ip_is_detected():
    a = acct(1, fingerprint="fp1", ua="ua1", proxy="socks5://u:p@1.1.1.1:1", browser_profile=prof())
    b = acct(2, fingerprint="fp2", ua="ua2", proxy="socks5://u:p@2.2.2.2:2",
             browser_profile=prof(canvas_noise=9))
    proxies = [
        {"url": a.proxy, "exit_ip": "8.8.8.8"},
        {"url": b.proxy, "exit_ip": "8.8.8.8"},
    ]
    res = mp_isolation.audit([a, b], proxies=proxies)
    assert res["pairs"]
    assert "出口 IP 相同" in res["pairs"][0]["issues"]


def test_missing_proxy_and_fingerprint_are_own_issues():
    a = acct(1, proxy="", fingerprint="", ua="ua1", browser_profile="")
    res = mp_isolation.audit([a], proxies=[])
    assert res["items"][0]["score"] == mp_isolation.WEIGHTS["no_proxy"] + mp_isolation.WEIGHTS["no_fingerprint"]
    assert "使用本机 IP" in res["items"][0]["issues"]
    assert "无登录指纹" in res["items"][0]["issues"]


def test_disabled_excluded_by_default():
    a = acct(1, fingerprint="fp1", ua="ua1")
    b = acct(2, fingerprint="fp1", ua="ua1", enabled=False)
    res = mp_isolation.audit([a, b], proxies=[])
    assert res["summary"]["accounts"] == 1
    res2 = mp_isolation.audit([a, b], proxies=[], include_disabled=True)
    assert res2["summary"]["accounts"] == 2

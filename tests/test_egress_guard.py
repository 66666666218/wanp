"""出口门禁与 TLS 降级纪律(2026-11-11)。

两条都是"把未知当成坏"和"把风险当兜底"的经典错误形态:

1. **探不通 ≠ 出口脏**。4xx 是平台明确拒(脏),连接重置是线路问题(未知)。
   混成一个 False,一次抖动就能把发帖任务挂起 6 小时 —— 旁路检查变成单点。
2. **降级只在工具坏了时做**。curl_cffi 报 SSLError/ConnectionReset 是"对方
   拒了",降级到 requests 等于拿更弱的指纹再撞一次:自己都在日志里承认
   "TLS 指纹丢失,风控风险上升"。
"""
from __future__ import annotations

import inspect

from app.infra import egress, http


def test_guest_probe_is_tri_state() -> None:
    src = inspect.getsource(egress.guest_probe)
    assert 'return "ok"' in src
    assert 'return "dirty"' in src
    assert 'return "unknown"' in src
    # 不许再有 bool 返回值
    assert "return True" not in src
    assert "return False" not in src


def test_guest_ok_passes_on_unknown() -> None:
    """未知一律放行 —— 与 login_probe、盘链闸同一条纪律。"""
    src = inspect.getsource(egress.guest_ok)
    assert 'state == "dirty"' in src, "脏要拦"
    assert 'state == "ok"' in src
    # unknown 分支必须出现在 dirty 之后,且返回 True
    tail = src.split('state == "dirty"')[1]
    assert "return True" in tail, "unknown 必须放行,不许当脏拦下"
    assert "不可达" in src, "放行时要把『未确认干净』说清楚,不能静默"


def test_connection_errors_do_not_downgrade_tls() -> None:
    """连接类异常不许降级到 requests(那会丢掉 TLS 指纹)。"""
    src = inspect.getsource(http.request)
    # 只允许对"工具不可用"类异常降级
    assert "AttributeError, ImportError, NotImplementedError" in src
    # 不许出现宽口 `except Exception` 后接降级
    assert "except Exception as exc:  # noqa: BLE001\n            _warn_fallback" \
        not in src, "连接类异常被吞掉降级了 —— 指纹会丢"
    assert "impersonate" in src, "降级时必须摘掉 impersonate,否则 requests 报错"


def test_guest_probe_never_raises() -> None:
    """探针本身不许抛异常 —— 门禁调用方只按返回值处置。"""
    src = inspect.getsource(egress.guest_probe)
    assert "except Exception" in src
    assert "return \"unknown\"" in src.split("except Exception")[-1]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    bad = 0
    for fn in fns:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except AssertionError as exc:
            bad += 1
            print(f"  FAIL {fn.__name__}: {exc}")
    print(f"\n{len(fns) - bad}/{len(fns)} 通过")
    raise SystemExit(1 if bad else 0)

"""运行计划面板的后端（`qqdrive.webui.plan`）。

钉四件事：

  ① 任务 XML 里的空 `StartBoundary`（登录触发器等）**不能**被当成 00:00 ——
     否则界面会凭空多出一个"每天 0 点跑一轮"。
  ② 「今天跑过几轮」以 `run.log` 为准，不是任务计划程序的结果码；
     跑到一半断掉的轮次要能认出来（显示"中断"而不是"完成"）。
  ③ 参数只能在范围内改，越界/非整数要给人话（界面上直接显示）。
  ④ 改参数必须**同时**写 `.env` 和 `os.environ` —— 只写文件的话，
     `load_config()` 仍读到旧值（`load_dotenv` 不覆盖已存在的环境变量），
     界面"保存成功"但下一轮照旧。
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from qqdrive.webui import plan as P


def _stamp(hh: int, mm: int = 0, *, as_utc: bool = False) -> str:
    """本地 HH:MM 对应的 ISO 时间串（`as_utc` 按任务 XML 的口径写成 `Z`）。

    ⚠️ 任务写 XML 时用的是 **UTC**（`...16:00:00Z` 其实是东八区的 00:00），
    所以夹具必须跟着两种口径都造一遍，否则测试只在东八区才过。
    """
    dt = datetime(2026, 10, 16, hh, mm).astimezone()
    if as_utc:
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return dt.isoformat()


SAMPLE_XML = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <CalendarTrigger><StartBoundary>{_stamp(0)}</StartBoundary></CalendarTrigger>
    <CalendarTrigger><StartBoundary>{_stamp(3, as_utc=True)}</StartBoundary></CalendarTrigger>
    <CalendarTrigger><StartBoundary>{_stamp(9)}</StartBoundary></CalendarTrigger>
    <CalendarTrigger><StartBoundary>{_stamp(0)}</StartBoundary></CalendarTrigger>
    <LogonTrigger><StartBoundary></StartBoundary></LogonTrigger>
    <TimeTrigger><StartBoundary>0001-01-01T00:00:00</StartBoundary></TimeTrigger>
  </Triggers>
</Task>
"""


# ---------- 触发器解析 ----------

def test_times_parsed_sorted_deduped():
    assert P.times_from_xml(SAMPLE_XML) == ["00:00", "03:00", "09:00"]


def test_utc_z_is_converted_to_local():
    """XML 里 `...Z` 是 UTC，必须转成本地 —— 直接截字符会整整差 8 小时。"""
    expect = datetime.fromisoformat("2026-10-15T16:00:00+00:00").astimezone().strftime("%H:%M")
    got = P.times_from_xml("<StartBoundary>2026-10-15T16:00:00Z</StartBoundary>")
    assert got == [expect]
    assert got != ["16:00"]      # 恰好本机就是 UTC 时不成立，但那时也没什么可转的


def test_empty_boundary_is_not_midnight():
    """登录触发器的空 StartBoundary 不许变成 00:00（会凭空多一轮）。"""
    xml = "<Triggers><LogonTrigger><StartBoundary></StartBoundary></LogonTrigger></Triggers>"
    assert P.times_from_xml(xml) == []


def test_bad_values_ignored():
    xml = ("<StartBoundary>not-a-date</StartBoundary>"
           "<StartBoundary>2026-10-16T</StartBoundary>")
    assert P.times_from_xml(xml) == []


# ---------- 下次运行 ----------

def test_next_run_today():
    r = P.next_run(["00:00", "03:00", "18:00", "21:00"], datetime(2026, 10, 17, 17, 44))
    assert r == {"at": "18:00", "today": True, "in_min": 16}


def test_next_run_tomorrow_when_day_over():
    r = P.next_run(["00:00", "06:00"], datetime(2026, 10, 17, 23, 0))
    assert r["today"] is False
    assert r["at"] == "00:00"
    assert r["in_min"] == 60


def test_next_run_empty():
    assert P.next_run([], datetime(2026, 10, 17, 10, 0)) == {
        "at": "", "today": False, "in_min": 0}


# ---------- 计划任务读不到 ----------

def test_schedule_missing_task(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "TASK_XML", tmp_path / "nope")
    s = P.schedule()
    assert s["installed"] is False
    assert s["rounds"] == 0
    assert P.TASK_NAME in s["note"]


def test_schedule_reads_xml(tmp_path, monkeypatch):
    f = tmp_path / "task"
    f.write_bytes(SAMPLE_XML.encode("utf-16"))
    monkeypatch.setattr(P, "TASK_XML", f)
    s = P.schedule(datetime(2026, 10, 17, 8, 0))
    assert s["installed"] is True
    assert s["times"] == ["00:00", "03:00", "09:00"]
    assert s["rounds"] == 3
    assert s["next"]["at"] == "09:00"


# ---------- 今日进度 ----------

def _r(at: str, ok: int = 0, stages: list[str] | None = None) -> dict:
    return {"started_at": f"2026-10-17 {at}:06", "date": "2026-10-17", "ok": ok,
            "rate_limited": 0, "blocked": 0, "not_joined": 0, "retired": 0,
            "by_account": {}, "stages_seen": stages if stages is not None else ["投放", "存活巡检"]}


@pytest.fixture
def fake_rounds(monkeypatch):
    rows = [
        _r("12:00", 5),
        _r("15:00", 0, ["退役", "纳新", "投放"]),   # 跑到一半被中断
        _r("06:00", 2),
    ]
    monkeypatch.setattr(P.D, "rounds", lambda limit=12: list(rows))
    monkeypatch.setattr(P, "schedule", lambda now=None: {
        "task": P.TASK_NAME, "installed": True,
        "times": ["00:00", "06:00", "12:00", "15:00", "18:00"],
        "rounds": 5, "next": {"at": "18:00", "today": True, "in_min": 16}, "note": ""})
    return rows


def test_progress_states(fake_rounds):
    p = P.day_progress(now=datetime(2026, 10, 17, 17, 44))
    states = {x["time"]: x["state"] for x in p["planned"]}
    assert states["06:00"] == "done"
    assert states["12:00"] == "done"
    assert states["15:00"] == "cut"        # 有投放段但没走到存活巡检
    assert states["00:00"] == "missed"     # 计划里有、日志里没有、时间已过
    assert states["18:00"] == "later"
    assert p["ran"] == 3
    assert p["planned_count"] == 5
    assert p["ok"] == 7


def test_progress_marks_manual_rounds(fake_rounds, monkeypatch):
    rows = fake_rounds + [_r("16:40", 1)]   # 不在计划表里的一次手动补跑
    monkeypatch.setattr(P.D, "rounds", lambda limit=12: list(rows))
    p = P.day_progress(now=datetime(2026, 10, 17, 17, 44))
    assert p["extra"] == ["16:40"]


# ---------- 参数 ----------

_KEYS = [spec[0] for spec in P.SPEC.values()]


@pytest.fixture
def envfile(tmp_path, monkeypatch):
    """临时 `.env` + 干净的 os.environ（改完还原，别污染整场测试）。"""
    root = tmp_path
    (root / ".env").write_text(
        "DAILY_ROLLOUT_TARGETS=10\nPUBLISH_DAILY_LIMIT=3\n# 注释要留着\n", encoding="utf-8")
    monkeypatch.setattr(P.D, "app_root", lambda: str(root))
    saved = {k: os.environ.get(k) for k in _KEYS}
    for k in _KEYS:
        os.environ.pop(k, None)
    yield root
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_params_read(envfile):
    v = P.params()["values"]
    assert v["targets"] == 10
    assert v["limit"] == 3


def test_set_params_writes_env_and_environ(envfile):
    v = P.set_params({"targets": 6, "limit": 2})["values"]
    assert v["targets"] == 6 and v["limit"] == 2
    text = (envfile / ".env").read_text(encoding="utf-8")
    assert "DAILY_ROLLOUT_TARGETS=6" in text
    assert "PUBLISH_DAILY_LIMIT=2" in text
    assert "# 注释要留着" in text                 # 注释不能被吃掉
    assert os.environ["DAILY_ROLLOUT_TARGETS"] == "6"   # 本进程立即生效
    assert os.environ["PUBLISH_DAILY_LIMIT"] == "2"


@pytest.mark.parametrize("bad,msg", [
    ({"targets": 0}, "1~50"),
    ({"targets": 999}, "1~50"),
    ({"limit": "abc"}, "整数"),
])
def test_set_params_rejects(envfile, bad, msg):
    with pytest.raises(P.PlanError) as ei:
        P.set_params(bad)
    assert msg in str(ei.value)


def test_set_params_needs_something(envfile):
    with pytest.raises(P.PlanError):
        P.set_params({})


def test_set_params_keeps_env_untouched_on_error(envfile):
    before = (envfile / ".env").read_text(encoding="utf-8")
    with pytest.raises(P.PlanError):
        P.set_params({"targets": 9, "limit": 0})   # 第二个不合法 ⇒ 一个都不许写
    assert (envfile / ".env").read_text(encoding="utf-8") == before


# ---------- run.log 的写端 ----------
#
# A 方案（计划任务直接跑 `QQ频道运营台.exe --daily`）之后，一轮的开头/结尾
# 由程序自己写 —— 以前是 `tools/daily.bat` 里 `>>` 重定向出来的。
# 这两行是**读端的契约**：`data.rounds()` 按 `===== run at ... =====` 切轮，
# 少一个空格，界面上那一轮就整条消失，而且看起来像"今天没跑"。


def test_round_header_matches_reader():
    """写出来的开头必须能被读端的正则吃下（逐字对齐，不是"差不多"）。"""
    from qqdrive.webui import data as D

    line = P.round_header(datetime(2026, 10, 17, 21, 0, 3))
    m = D._ROUND_RE.match(line.strip())
    assert m is not None
    assert m.group(1) == "2026-10-17 21:00:03"


def test_round_header_zero_pads():
    assert P.round_header(datetime(2026, 1, 2, 3, 4, 5)) == "===== run at 2026-01-02 03:04:05 =====\n"


def test_round_footer():
    """`exit=N`：任务计划程序的结果码只说明进程怎么退出，
    这一轮到底干成了什么，看的是 run.log 里这一段。"""
    assert P.round_footer(0) == "exit=0\n"
    assert P.round_footer(1) == "exit=1\n"


def test_log_path_is_shared_with_reader():
    """写端和读端必须是**同一个**文件，不许各算一遍路径。"""
    from qqdrive.webui import data as D

    assert P.log_path() == D.log_path()


def test_daily_bat_stays_pure_ascii():
    """`tools/daily.bat` 必须纯 ASCII + CRLF + 无 BOM。

    这条已经坏过两次：一次是中文注释（cmd 按 OEM 代码页解析 .bat），
    一次是 LF 行尾（cmd 会把注释和下一行拼歪）。症状都是"某一行 REM
    被当成命令执行"，报错指着注释，根本看不出真因。
    """
    raw = (Path(__file__).resolve().parents[1] / "tools" / "daily.bat").read_bytes()
    raw.decode("ascii")                                  # 有中文就抛 UnicodeDecodeError
    assert raw.count(b"\n") == raw.count(b"\r\n")        # 没有裸 LF
    assert not raw.startswith(b"\xef\xbb\xbf")           # 不带 BOM

"""pytest 全局配置

★ 必须在任何业务模块 import 之前关掉外部请求计量,
  否则跑测试也会往 data/metrics.json 里累加计数(用户看"今日调用次数"就被污染了)。
"""
import os

os.environ["GZH_METRICS"] = "0"

# ★ 借封面会实时抓 mp 文章页（同类高流量封面）。测试必须全离线，
#   所以这里默认关掉；要测借封面逻辑的测试自己 monkeypatch。
os.environ["COVER_BORROW"] = "0"

# ★ 续期流水写库会污染真实 data/gzhzdfw.db；测试默认关掉，需要测流水的用例自己打开。
os.environ["GZH_RENEW_LOG"] = "0"
# ★ 退避状态写 data/mp_renew_state.json 会影响后续用例；测试默认关掉。
os.environ["GZH_RENEW_BACKOFF"] = "0"
# ★ 每日出稿线程默认开着（安装版要闭环），测试里显式关掉，避免用例意外
#   触发 run_round 洗稿；要测出稿调度器的用例自己 monkeypatch settings.generation_auto。
os.environ["GENERATION_AUTO"] = "0"

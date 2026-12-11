#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""token 账单测试：真实 usage → 落库 → #账单 输出。全程不打网络。"""
import os
import sys
import tempfile
import time
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QQ_TZ_OFFSET", "8")

import token_ledger as BILL
import bot_config as C
from bot_admin import Admin

fails = []


def ok(cond, name, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        fails.append(name)


print("1. 价格计算：缓存命中 / 未命中 / 峰谷")
cfg = C.Config.load(os.path.join(tempfile.mkdtemp(), "c.json"))
b = BILL.Bill(cfg)
# 空闲时段（某个周末）
ts_idle = 1752211200.0   # 2025-07-11 16:00 UTC = 周六 00:00 北京，周末=空闲
v = b.calc({"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000,
            "prompt_tokens_details": {"cached_tokens": 500_000}}, ts_idle)
ok(not BILL.is_peak(ts_idle), "周末算空闲")
ok(v["fresh"] == 500_000 and v["cached"] == 500_000, "缓存命中拆开算", str(v))
ok(abs(v["cost"] - (0.5 * 1.05 + 0.5 * 0.021 + 4.2)) < 0.001,
   "空闲价：输入未命中 1.05 / 缓存 0.021 / 输出 4.2", str(v["cost"]))

# 工作日 10:00 北京 = 02:00 UTC，高峰
ts_peak = 1796954400.0
ok(BILL.is_peak(ts_peak), "工作日高峰时段判定")
v2 = b.calc({"prompt_tokens": 1_000_000, "completion_tokens": 0}, ts_peak)
ok(abs(v2["cost"] - 2.1) < 0.001, "高峰输入翻倍 2.1", str(v2["cost"]))

print("\n2. 打标签：嵌套 with 不串号")
BILL.CTX.set(("", "other"))
with BILL.mark("G1", "reply"):
    ok(BILL.CTX.get() == ("G1", "reply"), "外层标签")
    with BILL.mark("G1", "describe"):
        ok(BILL.CTX.get() == ("G1", "describe"), "内层覆盖")
    ok(BILL.CTX.get() == ("G1", "reply"), "内层退出后还原")
try:
    with BILL.mark("G2", "judge"):
        raise RuntimeError("模拟判定失败")
except RuntimeError:
    pass
ok(BILL.CTX.get() == ("", "other"), "异常时也还原，账不串号")

print("\n3. 落库与汇总")
d = tempfile.mkdtemp()
db = os.path.join(d, "bill.db")
now = time.time()
with BILL.mark("G1", "reply"):
    BILL.record(db, {"prompt_tokens": 2000, "completion_tokens": 300,
                     "prompt_tokens_details": {"cached_tokens": 500}},
                "deepseek-flash", cfg, ts=now)
with BILL.mark("G1", "judge"):
    BILL.record(db, {"prompt_tokens": 800, "completion_tokens": 12},
                "deepseek-flash", cfg, ts=now)
with BILL.mark("G2", "reply"):
    BILL.record(db, {"prompt_tokens": 1000, "completion_tokens": 100},
                "deepseek-flash", cfg, ts=now)
BILL.record(db, None, "m", cfg, ts=now)   # usage 为空，不记
s = BILL.summary(db)
ok(s["total"] == 3, "三条入账", str(s["total"]))
ok(s["fresh"] == 3300 and s["cached"] == 500, "输入拆分对", str((s["fresh"], s["cached"])))
ok(s["out"] == 412, "输出合计", str(s["out"]))
ok(s["cost"] > 0, "有花费")
ok({r["tag"] for r in s["by_tag"]} == {"reply", "judge"}, "按用途分组")
g1 = BILL.summary(db, gid="G1")
ok(g1["total"] == 2, "按群过滤", str(g1["total"]))
ok(BILL.summary(db, days=1)["total"] == 3, "近 1 天能查到")
ok(BILL.summary(db, days=0)["total"] == 3, "days=0 查全部")

print("\n4. 记账失败不影响主流程")
BILL.record("/no/such/dir/bill.db", {"prompt_tokens": 10}, "m", cfg)
ok(True, "库路径不存在也不抛异常")

print("\n5. #账单 指令输出")
cfg.put("admins", ["100000001"])
cfg.put("groups", ["G1"])
ad = Admin(cfg, cfg.path, on_bill=lambda days=0, gid=None: BILL.summary(db, days, gid))
out = ad.run("100000001", "#账单", private=True)
ok("账单" in out and "¥" in out, "账单有金额", out[:60])
ok("回复" in out and "判定" in out, "按用途显示中文名")
out7 = ad.run("100000001", "#账单 7 群", private=True)
ok("近 7 天" in out7 and "本群" in out7, "参数解析：天数 + 本群")
empty_db = os.path.join(d, "empty.db")
ad2 = Admin(cfg, cfg.path, on_bill=lambda days=0, gid=None: BILL.summary(empty_db, days, gid))
ok("还没有" in ad2.run("100000001", "#账单", private=True), "空库给提示不报错")
cfg.put("billing.enabled", False)
ad3 = Admin(cfg, cfg.path, on_bill=lambda days=0, gid=None: BILL.summary(db, days, gid))
ok("关着" in ad3.run("100000001", "#账单", private=True), "开关关掉有提示")

print("\n6. 配置升级 v24 → v25")
d2 = tempfile.mkdtemp()
p = os.path.join(d2, "c.json")
json.dump({"version": 24, "reply": {"max_chars": 33}}, open(p, "w", encoding="utf-8"))
c = C.Config.load(p)
ok(c.get("version") == 25, "版本升到 25")
ok(c.get("reply.max_chars") == 33, "手调项保留")
ok(c.get("billing.enabled") is True and c.get("billing.price_out") == 4.2, "新组有默认值")

print()
if fails:
    print(f"{len(fails)} 项失败：{fails}")
    sys.exit(1)
print("全部通过")

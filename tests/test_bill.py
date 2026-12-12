#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""token 账单测试：真实 usage → 落库 → 分时段查询 → 官方余额对账。全程不打网络。"""
import os
import sys
import tempfile
import time
import json
from datetime import datetime, timedelta, timezone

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

print("\n5. 分时段查询：自然日 / 日期区间 / 小时段 / 峰谷")
TZ8 = timezone(timedelta(hours=8))
db2 = os.path.join(d, "period.db")
ts_am = datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc).timestamp()   # 北京 10:00 高峰
ts_pm = datetime(2026, 12, 10, 11, 0, tzinfo=timezone.utc).timestamp()  # 北京 19:00 空闲
day0 = datetime(2026, 12, 10, tzinfo=TZ8).timestamp()
with BILL.mark("G1", "reply"):
    BILL.record(db2, {"prompt_tokens": 1000, "completion_tokens": 100}, "m", cfg, ts=ts_am)
with BILL.mark("G1", "judge"):
    BILL.record(db2, {"prompt_tokens": 200, "completion_tokens": 20}, "m", cfg, ts=ts_pm)
ok(BILL.summary(db2, t0=day0, t1=day0 + 86400)["total"] == 2, "按日查到两条")
ok(BILL.summary(db2, t0=day0 + 86400)["total"] == 0, "区间外查不到")
ok(BILL.summary(db2, hours=(9, 12))["total"] == 1, "小时段 9-12 只剩一条")
ok(BILL.summary(db2, hours=(18, 24))["total"] == 1, "小时段 18-24 只剩一条")
sp = BILL.summary(db2)
ok({r["label"] for r in sp["by_peak"]} == {"高峰", "空闲"}, "峰谷分组",
   str(sp["by_peak"]))
ok({r["label"] for r in sp["by_hour"]} == {"上午 6-12", "晚上 18-24"}, "四时段分组",
   str(sp["by_hour"]))

print("\n6. 官方余额：URL / 快照 / 对账 / 失败兜底")
ok(BILL._balance_url("https://api.deepseek.com/v1") == "https://api.deepseek.com/user/balance",
   "/v1 后缀自动去掉", BILL._balance_url("https://api.deepseek.com/v1"))
ok(not BILL.fetch_balance("", "k")["ok"], "没 key 直接失败不抛")
orig_fetch = BILL.fetch_balance
try:
    seq = [{"ok": True, "total": 100.5, "granted": 0.5, "topped": 100.0,
            "available": True, "currency": "CNY"}]
    BILL.fetch_balance = lambda *a, **kw: seq[0]
    BILL.save_balance(db2, dict(seq[0], total=101.0), ts=now - 3600)
    r = BILL.reconcile(db2, t0=now - 7200, base_url="https://api.deepseek.com/v1",
                       api_key="fake", cfg=cfg, now=now)
    ok(r["ok"] and abs(r["total"] - 100.5) < 1e-6, "拉到余额")
    ok(r["delta"] is not None and abs(r["delta"] - 0.5) < 1e-6, "区间实扣 = 上次 - 本次",
       str(r["delta"]))
    cfg2 = C.Config.load(os.path.join(tempfile.mkdtemp(), "c2.json"))
    cfg2.put("billing.balance_check", False)
    ok(BILL.reconcile(db2, cfg=cfg2, now=now).get("disabled"), "开关关掉不请求")
    seq[0] = {"ok": False, "error": "HTTP 401"}
    ok(not BILL.reconcile(db2, cfg=cfg, now=now)["ok"], "拉取失败正常返回")
finally:
    BILL.fetch_balance = orig_fetch

print("\n7. #账单 指令输出（分时段 + 对账）")
cfg.put("admins", ["100000001"])
cfg.put("groups", ["G1"])
fake_bal = {"ok": True, "total": 88.8, "granted": 0.0, "topped": 88.8,
            "available": True, "delta": 0.12, "since": now - 86400}


def bill_cb(days=0, gid=None, t0=None, t1=None, hours=None):
    r = BILL.summary(db2, days, gid, t0, t1, hours)
    r["balance"] = fake_bal
    return r


ad = Admin(cfg, cfg.path, on_bill=bill_cb)
out = ad.run("100000001", "#账单", private=True)
ok("账单" in out and "¥" in out, "账单有金额", out[:60])
ok("回复" in out and "判定" in out, "按用途显示中文名")
ok("官方对账" in out and "区间实扣" in out and "¥88.80" in out, "带官方余额对账", out)
ok("分时段" in out and "高峰" in out and "空闲" in out, "默认带峰谷拆分")
outp = ad.run("100000001", "#账单 时段", private=True)
ok("上午 6-12" in outp and "晚上 18-24" in outp, "#账单 时段 出四段时间", outp)
outd = ad.run("100000001", "#账单 12-10", private=True)
ok("12-10" in outd and "调用 2 次" in outd, "按日期查询", outd)
outr = ad.run("100000001", "#账单 12-08~12-10", private=True)
ok("12-08 ~ 12-10" in outr, "按日期区间查询", outr)
outh = ad.run("100000001", "#账单 9点-12点", private=True)
ok("9点-12点" in outh and "调用 1 次" in outh, "按小时段查询", outh)
outy = ad.run("100000001", "#账单 昨天", private=True)
# 「昨天」是动态日期，固定测试数据未必落在昨天；这里只验证能解析、不抛异常
ok(isinstance(outy, str) and len(outy) > 0, "昨天能解析不报错", outy[:40])
out7 = ad.run("100000001", "#账单 7 群", private=True)
ok("近 7 天" in out7 and "本群" in out7, "老参数：天数 + 本群")
empty_db = os.path.join(d, "empty.db")
ad2 = Admin(cfg, cfg.path,
            on_bill=lambda days=0, gid=None, t0=None, t1=None, hours=None: BILL.summary(empty_db, days, gid, t0, t1, hours))
ok("还没有" in ad2.run("100000001", "#账单", private=True), "空库给提示不报错")
cfg.put("billing.enabled", False)
ad3 = Admin(cfg, cfg.path, on_bill=bill_cb)
ok("关着" in ad3.run("100000001", "#账单", private=True), "开关关掉有提示")

print("\n8. 配置升级 v24 → 当前版本")
d2 = tempfile.mkdtemp()
p = os.path.join(d2, "c.json")
json.dump({"version": 24, "reply": {"max_chars": 33}}, open(p, "w", encoding="utf-8"))
c = C.Config.load(p)
ok(c.get("version") == C.CONFIG_VERSION, f"版本升到 {C.CONFIG_VERSION}")
ok(c.get("reply.max_chars") == 33, "手调项保留")
ok(c.get("billing.enabled") is True and c.get("billing.price_out") == 4.2, "账单基础项保留")
ok(c.get("billing.balance_check") is True, "新增余额对账开关有默认值")

print()
if fails:
    print(f"{len(fails)} 项失败：{fails}")
    sys.exit(1)
print("全部通过")

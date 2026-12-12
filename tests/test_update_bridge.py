#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""更新桥接测试：状态机 / 原子回报 / 防重复 / 简化日志。全程不打网络、不跑 update.sh。"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import update_bridge as B

fails = []


def ok(cond, name, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        fails.append(name)


d = Path(tempfile.mkdtemp())
p = d / "bridge.json"
log_ok = """[update] 更新 memtk
[ok] sha256 abc
[ok] 更新完成：1.18.3 → 1.18.4
    some docker line
[ver] memtk 1.18.4
"""
log_fail = """[update] 更新 memtk
[fail] sha256 对不上，包可能没传完
    记录值 aaa
    实际值 bbb
Traceback (most recent call last):
  File "x.py", line 1
"""


print("1. 发起请求")
r = B.request("2082207556", p)
ok(r["ok"], "发起成功", str(r))
s = B.read(p)
ok(s["state"] == "pending" and s["qq"] == "2082207556", "状态 pending、记下发起号")

r2 = B.request("999", p)
ok(not r2["ok"], "pending 期间拒绝第二次请求（防重复更新）")

print("\n2. watcher 执行成功")
res = B.watch(p, runner=lambda: (log_ok, 0))
ok(res["ok"] and res["action"] == "ran", "领走并执行", str(res)[:80])
s = B.read(p)
ok(s["state"] == "done" and s["ok"] is True, "状态 done")
ok("1.18.3 → 1.18.4" in s["summary"], "简化日志留了版本行")
ok("some docker line" not in s["summary"], "无关日志被裁掉")
ok(len(s["summary"].splitlines()) <= 13, "简化日志不超长")

print("\n3. 回报只发一次")
r1 = B.take_result(p)
ok(r1 and r1["qq"] == "2082207556" and r1["ok"], "取到待回报结果")
r2 = B.take_result(p)
ok(r2 is None, "同一条不再回报（reported 标记）")

print("\n4. 失败路径")
B.request("111", p)
B.watch(p, runner=lambda: (log_fail, 1))
s = B.read(p)
ok(s["state"] == "fail" and s["ok"] is False, "退出码非 0 记 fail")
ok("sha256 对不上" in s["summary"], "失败原因进了简化日志")
f = B.take_result(p)
ok(f and not f["ok"], "失败也会回报")

print("\n5. 过期请求可被新请求顶替")
s = B.read(p)
s["state"] = "pending"
s["requested_at"] = 0  # 很久以前
B._write(p, s)
ok(B.request("222", p)["ok"], "过期 pending 允许重新发起")

print("\n6. watcher 空转与无文件")
ok(B.watch(p, runner=lambda: ("", 0))["action"] == "ran", "有 pending 才执行")
ok(B.watch(p, runner=lambda: ("", 0))["action"] == "skip", "没有 pending 就跳过")
ok(B.take_result(d / "none.json") is None, "不存在的信箱文件不回报")

print("\n6b. #更新 指令分派（仅私聊、管理号、走回调）")
from bot_admin import Admin
from bot_config import Config
cf = d / "cfg.json"
cf.write_text('{"admins":["2082207556"],"groups":["751244359"]}', encoding="utf-8")
cfg = Config.load(str(cf))
got = []
ad = Admin(cfg, str(cf), on_update=lambda qq: (got.append(qq) or "已记下"))
r = ad.run("2082207556", "#更新", private=True)
ok(r and "已记下" in r and got == ["2082207556"], "私聊 #更新 调用回调并带回执")
got.clear()
r2 = ad.run("2082207556", "#更新", private=False)
ok(r2 and "私聊" in r2 and not got, "群里 #更新 被拒，不触发")
r3 = ad.run("999", "#更新", private=True)
ok(r3 is None and not got, "非管理号静默")

print("\n6c. 更新历史：watch 完成自动记一条，供 #版本 查")
h = d / "update_history.json"
if h.exists():
    h.unlink()
bp2 = d / "bridge2.json"
B.request("2082207556", bp2)                # 先建一条 pending
B.watch(bp2, runner=lambda: (log_ok, 0))    # 再让 watcher 执行
hist = B.read_history(5, h)
ok(len(hist) >= 1, "更新后历史里有记录", str(hist)[:100])
ok(hist[0].get("to") == "1.18.4" and hist[0].get("from") == "1.18.3",
   "历史抠出了 old→new 版本", str(hist[0]))
ok(hist[0].get("ok") is True and hist[0].get("brief"), "历史记了成败和简介")
ok(B.parse_versions(log_ok) == ("1.18.3", "1.18.4"), "版本解析正确")
# 写满 20 条只留最近
for i in range(25):
    B.append_history({"id": str(i), "at": 1000 + i, "ok": True,
                      "summary": "[ok] 更新完成：1.0.0 → 1.0.%d" % i}, h)
ok(len(B.read_history(50, h)) == 20, "历史只留最近 20 条")
ok(B.read_history(3, d / "none2.json") == [], "不存在的历史文件返回空")

print("\n6d. 版本查询回调（on_version）")
got_v = []
ad2 = Admin(cfg, str(cf), on_version=lambda: (got_v.append(1) or "当前版本 9.9.9"))
rv = ad2.run("2082207556", "#版本", private=True)
ok(rv and "9.9.9" in rv and got_v, "私聊 #版本 走回调")
ok(ad2.run("2082207556", "更新记录", private=True) and len(got_v) == 2,
   "别名 #更新记录 也认")

print("\n6e. 版本简介 release_notes.json：#版本 显示新功能简介")
rn = d / "release_notes.json"
rn.write_text('{"versions":['
              '{"v":"1.19.0","date":"12-12","title":"全自动发版","brief":"打包即触发更新"},'
              '{"v":"1.18.4","date":"12-11","title":"私聊更新","brief":"文件信箱+cron"},'
              '{"v":"1.18.3","date":"12-11","title":"固定指令","brief":"自动选最新包"},'
              '{"v":"1.18.2","date":"12-11","title":"校验文件","brief":"sha256上传"},'
              '{"v":"1.18.1","date":"12-11","title":"自动上传","brief":"1Panel传包"},'
              '{"v":"1.18.0","date":"12-11","title":"账单分时段","brief":"峰谷查询"}'
              ']}', encoding="utf-8")
notes = B.read_release_notes(3, rn)
ok(len(notes) == 3 and notes[0]["v"] == "1.19.0", "按新→旧读、限 3 条")
ok(notes[0]["title"] == "全自动发版" and notes[0]["brief"], "标题和简介都读到了")
ok(B.read_release_notes(5, d / "none3.json") == [], "没有简介文件返回空（不拖垮 #版本）")
(rn.parent / "bad_notes.json").write_text("{坏掉的json", encoding="utf-8")
ok(B.read_release_notes(5, rn.parent / "bad_notes.json") == [], "坏文件也返回空")

# 真实 version_summary：把读文件替换成临时数据，验输出里带简介+部署成败
import qq_chat as Q
real_notes, real_hist = B.read_release_notes, B.read_history
B.read_release_notes = lambda limit=5, path=None: notes
B.read_history = lambda limit=20, path=None: [
    {"to": "1.19.0", "ok": True, "at": 1000},
    {"to": "1.18.5", "ok": False, "at": 900},  # 有记录、无简介
]
try:
    fake = type("X", (), {"cfg": cfg})()
    out = Q.Bot.version_summary(fake)
finally:
    B.read_release_notes, B.read_history = real_notes, real_hist
ok("当前版本" in out and "全自动发版" in out and "打包即触发更新" in out,
   "#版本 输出含当前版本+新功能简介", out.splitlines()[:4])
ok("更新成功" in out and "自动选最新包" in out, "版本说明按版本号对上部署成败")
ok("1.18.5" in out and "（无简介）" in out and "更新失败" in out,
   "历史里有、简介里没有的版本照样列，标失败")

print("\n7. 日志裁剪的极端情况")
ok("无日志输出" in B._summary("", True), "空日志有兜底文案")
long = "\n".join("[ok] " + "x" * 200 for _ in range(30))
ok(all(len(x) <= 140 for x in B._summary(long, True).splitlines()), "每行截断到 140")

print()
if fails:
    print(f"{len(fails)} 项失败：{fails}")
    sys.exit(1)
print("全部通过")

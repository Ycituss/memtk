# -*- coding: utf-8 -*-
"""表情包自主动作自测（不进更新包：pack.py 只收根目录的 *.py）

跑法：python tests/test_meme_auto.py

覆盖用户报的三件事：
  1. maybe_meme 成功后 answer 里读未定义的 stem → NameError（1.7.0 起就有）
  2. 冒泡（idle）原来被 meme_gate 排除，现在要能用图
  3. 偷吃（sneak / say_snack）原来被排除，现在要能用图

不连网、不连库、不调模型：把 meme_gate / send_meme / reply 换成假实现，
只看决策和分支对不对。
"""
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QQ_TZ_OFFSET", "8")

import bot_config as B
import qq_chat as Q
import meme_pack as M

GID = "751244359"
ADMIN = "100000001"

fails = []


def ok(cond, name, extra=""):
    if cond:
        print(f"  [ok] {name}")
    else:
        print(f"  [FAIL] {name} {extra}")
        fails.append(name)


d = tempfile.mkdtemp()
cfg = B.Config.load(os.path.join(d, "c.json"))
cfg.put("groups", [GID])
cfg.put("admins", [ADMIN])
# 让概率必中、关掉频控，专门测「允许不允许」，不测随机
cfg.put("meme.enabled", True)
cfg.put("meme.chance", 1.0)
cfg.put("meme.chance_idle", 1.0)
cfg.put("meme.chance_sneak", 1.0)
cfg.put("meme.cooldown_s", 0)
cfg.put("meme.max_per_hour", 0)
cfg.put("meme.max_chars", 100)

a = types.SimpleNamespace(self_id="999999999", napcat_api="http://127.0.0.1:1",
                          scope="test", db=os.path.join(d, "m.db"),
                          token="", dry_run=True)
bot = Q.Bot(a, cfg)
bot.store = None
bot.idx = None
bot.profile = None
bot.custom = None

SENT = []


def fake_send_meme(gid, stem):
    SENT.append({"kind": "meme", "gid": gid, "stem": stem})
    return True


def fake_reply(gid, text, msg_id=None, quote=True):
    SENT.append({"kind": "text", "gid": gid, "text": text})
    return "mid-1"


bot.send_meme = fake_send_meme
bot.reply = fake_reply
def clear_gate():
    """每组用例之间把频控状态清干净，别让上一组影响了这一组。"""
    bot._meme_last.clear()
    bot._meme_hist.clear()
    bot._meme_hist_idle.clear()
    bot._meme_hist_sneak.clear()
    SENT.clear()


clear_gate()
bot.persona = types.SimpleNamespace(
    push_ctx=lambda *a, **k: None,
    save=lambda: None,
    _va=lambda gid: (0.0, 0.0),
    _mood_of=lambda v, r: "happy",
    ctx={},
)

print("1. meme_gate 场合白名单")
for mode in ("reply", "follow", "join", "chatter", "feed", "idle", "sneak"):
    scene = bot.meme_gate(GID, mode, "好", now=time.time() + 9999)
    ok(bool(scene), f"「{mode}」允许用图", scene)

print("\n2. 场景挑选：偷吃固定吃饭图")
ok(bot.pick_meme_scene(GID, "sneak", "我刚吃了几口") == "eat", "偷吃 → eat")
ok(bot.pick_meme_scene(GID, "feed", "谢谢投喂") == "eat", "投喂 → eat（没回归）")
ok(bot.pick_meme_scene(GID, "idle", "好") in M.SCENES, "冒泡 → 合法场景")

print("\n3. maybe_meme 返回编号（stem bug 的根）")
SENT.clear()
stem = bot.maybe_meme(GID, "reply", "好")
ok(bool(stem) and SENT and SENT[0]["stem"] == stem,
   "返回的是发出去的编号，不是 True", f"stem={stem!r} SENT={SENT}")

print("\n4. answer() 里抽中表情包不再崩")
# 直接跑 answer 里那段关键代码，确认 stem 有定义、能拼接 title
SENT.clear()
stem = bot.maybe_meme(GID, "reply", "好")
try:
    title = M.title_of(stem) or M.NOTE_OF.get(stem, "")
    ctx = f"（发了个表情包：{title}）"
    ok(True, f"拼上下文不抛异常", ctx)
except Exception as e:
    ok(False, "拼上下文不抛异常", f"{type(e).__name__}: {e}")

print("\n5. 冒泡（idle）真的会出图")
# answer 的 idle 分支要调模型，这里只验证 maybe_meme 在 idle 下会发图
SENT.clear()
stem = bot.maybe_meme(GID, "idle", "冒泡一句")
ok(bool(stem) and SENT[0]["kind"] == "meme", "idle 抽中后发的是图，不是文字", str(SENT))

print("\n6. 偷吃（say_snack）真的会出图")
SENT.clear()
bot.pick_sneak_line = lambda: "偷偷吃了白饭"
ok(bot.say_snack(GID, 3), "say_snack 成功")
ok(SENT and SENT[0]["kind"] == "meme",
   "say_snack 抽中时发的是图（不是文字台词）", str(SENT))

print("\n7. 三类概率各管各的，互不干扰")
# 平时 = 0（reply 不发），偷吃/冒泡照常 1.0
cfg.put("meme.chance", 0.0)
cfg.put("meme.chance_sneak", 1.0)
cfg.put("meme.chance_idle", 1.0)
clear_gate()
ok(not bot.maybe_meme(GID, "reply", "好"), "平时概率 0 → reply 不发图")
ok(bool(bot.maybe_meme(GID, "sneak", "吃")), "偷吃概率 1 → sneak 照发")
ok(bool(bot.maybe_meme(GID, "idle", "冒泡")), "冒泡概率 1 → idle 照发")

# 反过来：偷吃 = 0，平时/冒泡照常
cfg.put("meme.chance", 1.0)
cfg.put("meme.chance_sneak", 0.0)
cfg.put("meme.chance_idle", 1.0)
clear_gate()
ok(bot.say_snack(GID, 3), "say_snack 仍成功")
ok(SENT and SENT[0]["kind"] == "text", "偷吃概率 0 → 发文字台词（平时概率不影响它）", str(SENT))
ok(bool(bot.maybe_meme(GID, "reply", "好")), "reply 概率 1 → 照发")
ok(bool(bot.maybe_meme(GID, "idle", "冒泡")), "idle 概率 1 → 照发")

# 冒泡 = 0
cfg.put("meme.chance_idle", 0.0)
clear_gate()
ok(not bot.maybe_meme(GID, "idle", "冒泡"), "冒泡概率 0 → 不发图")
cfg.put("meme.chance", 1.0)
cfg.put("meme.chance_sneak", 1.0)
cfg.put("meme.chance_idle", 1.0)

print("\n8. 关掉开关时不发图")
cfg.put("meme.chance", 1.0)
cfg.put("meme.enabled", False)
SENT.clear()
bot.say_snack(GID, 3)
ok(SENT and SENT[0]["kind"] == "text", "meme.enabled=false 时发文字", str(SENT))
cfg.put("meme.enabled", True)

print("\n9. 上限按场合分开，冷却仍共用")
cfg.put("meme.cooldown_s", 999)
cfg.put("meme.max_per_hour", 5)
cfg.put("meme.max_sneak_per_hour", 1)
clear_gate()
first = bot.maybe_meme(GID, "sneak", "吃")
ok(bool(first), "偷吃第一次发出去了")
# 冷却共用：换场合也被挡
second = bot.maybe_meme(GID, "reply", "好")
ok(not second and len(SENT) == 1, "冷却期内换场合也不发（冷却共用）", str(SENT))

# 上限分开：清掉冷却和桶，偷吃用完自己的额度，平时仍能发
cfg.put("meme.cooldown_s", 0)
clear_gate()
ok(bool(bot.maybe_meme(GID, "sneak", "吃")), "偷吃占掉自己桶的 1 张")
ok(not bot.maybe_meme(GID, "sneak", "又吃"), "偷吃桶满了，第二次不发")
ok(bool(bot.maybe_meme(GID, "reply", "好")), "偷吃桶满不影响平时（额度分开）")
cfg.put("meme.cooldown_s", 0)
cfg.put("meme.max_sneak_per_hour", 2)

print("\n10. 老行为没坏：max_chars 超限时不发图")
cfg.put("meme.max_chars", 4)
SENT.clear()
not_allowed = bot.meme_gate(GID, "idle", "这是一句很长很长的话", now=time.time() + 9999)
ok(not not_allowed, "超长文本不换图")
cfg.put("meme.max_chars", 100)

print("\n11. 默认值与配置版本")
ok(B.CONFIG_VERSION == 30, "配置版本升到 30（新增 webhook.base_url）")
ok(B.DEFAULTS["meme"]["chance"] == 0.18, "平时默认 0.18（没动）")
ok(B.DEFAULTS["meme"]["chance_idle"] == 0.5, "冒泡默认 0.5（调高）")
ok(B.DEFAULTS["meme"]["chance_sneak"] == 0.5, "偷吃默认 0.5（调高）")
ok("meme.chance_idle" in B.NUM_RULES, "冒泡概率进了数值校验")
ok("meme.chance_sneak" in B.NUM_RULES, "偷吃概率进了数值校验")
ok(B.DEFAULTS["meme"]["max_per_hour"] == 3, "平时上限 3 张/时")
ok(B.DEFAULTS["meme"]["max_idle_per_hour"] == 2, "冒泡上限 2 张/时")
ok(B.DEFAULTS["meme"]["max_sneak_per_hour"] == 2, "偷吃上限 2 张/时")

print("\n12. 别名不能顶掉旧指令（用户报的 bug）")
# Python dict 后写的同名 key 会覆盖前面的。新增表情包概率时把
# SET_KEYS 里「偷吃概率」的旧含义（嘟囔概率）顶掉了。这组断言同时看：
# ① SET_KEYS 里没有重复键；② 新旧命令各指自己的配置点。
import ast as _ast
_src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "bot_admin.py"), encoding="utf-8").read()
_tree = _ast.parse(_src)
_dups = []
for _node in _ast.walk(_tree):
    if not isinstance(_node, _ast.Assign):
        continue
    for _t in _node.targets:
        if not isinstance(_t, _ast.Name) or _t.id != "SET_KEYS":
            continue
        _seen = set()
        for _k in _node.value.keys:
            if isinstance(_k, _ast.Constant) and isinstance(_k.value, str):
                if _k.value in _seen:
                    _dups.append(_k.value)
                _seen.add(_k.value)
ok(not _dups, "SET_KEYS 没有同名 key（不会静默覆盖）", str(_dups))

import bot_admin as BA
ok(BA.SET_KEYS.get("偷吃概率") == "persona.snack_talk_chance",
   "「偷吃概率」仍是嘟囔概率（旧功能没被顶掉）", BA.SET_KEYS.get("偷吃概率"))
ok(BA.SET_KEYS.get("冒泡") == "chatter.idle_minutes",
   "「冒泡」仍是冒泡分钟（旧功能没被顶掉）", BA.SET_KEYS.get("冒泡"))
ok(BA.SET_KEYS.get("插话") == "chatter.enabled",
   "「插话」仍是接话总开关（1.4.1 起被顶掉的旧功能已恢复）", BA.SET_KEYS.get("插话"))
ok(BA.SET_KEYS.get("偷吃图概率") == "meme.chance_sneak",
   "新的出图概率用带「图」的名字（不撞旧的）")
ok(BA.SET_KEYS.get("冒泡图概率") == "meme.chance_idle", "冒泡出图概率也不撞旧名")

# 两条路径真跑一遍：#设置 改旧的，#表情包 改新的
da = tempfile.mkdtemp()
ca = B.Config.load(os.path.join(da, "c.json"))
ca.put("admins", ["100000001"])
called = []
admin = BA.Admin(ca, ca.path, dry_run=True)
admin._set = lambda args, private=False: (called.append(args) or "OK")
admin._meme = lambda args, qq="": (called.append(("meme",) + tuple(args)) or "OK")
called.clear(); admin.run("100000001", "设置 偷吃概率 0.9", private=True)
ok(called == [["偷吃概率", "0.9"]], "#设置 偷吃概率 走 _set（参数原样传下去）", str(called))
called.clear(); admin.run("100000001", "表情包 偷吃概率 0.9", private=True)
ok(called and called[0][0] == "meme", "#表情包 偷吃概率 走 _meme（两条路互不干扰）", str(called))

print()
if fails:
    print(f"{len(fails)} 项失败：")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("全部通过")

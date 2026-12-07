# -*- coding: utf-8 -*-
"""1.4.0 行为自测（不进更新包：pack.py 只收根目录的 *.py）

跑法：python tests/test_140.py

覆盖：连发合并 / 会话窗口 / 连回上限 / 引用三档 / 精力双轨。

不连网、不连库：把 answer / reply / 模型判断全换成假实现，只看决策对不对。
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
from persona import Persona

GID = "751244359"
SELF = "999999999"
U1 = "111111112"
U2 = "222222223"

d = tempfile.mkdtemp()
cfg = B.Config.load(os.path.join(d, "c.json"))
cfg.put("groups", [GID])
cfg.put("admins", ["100000001"])
cfg.put("record.all", True)
cfg.put("chatter.chance", 1.0)      # 测试里让抽签必中
cfg.put("chatter.judge", False)
cfg.put("follow.judge", True)
cfg.put("merge.quiet_s", 2.0)
cfg.put("merge.max_wait_s", 6.0)

a = types.SimpleNamespace(self_id=SELF, napcat_api="http://127.0.0.1:1",
                          scope="test", db=":memory:", dry_run=True)
bot = Q.Bot(a, cfg)
bot.persona = Persona(os.path.join(d, "persona.json"), cfg)
bot.profile = None
bot.expresson = None
bot.store = None
bot.idx = None
bot.group_name = lambda gid: "测试群"

SENT = []
bot.answer = lambda gid, qq, nick, text, mid="", mode="reply", fed=0.0, wrote_mid=None, ctx_skip=None: (
    SENT.append({"qq": qq, "text": text, "mode": mode, "skip": ctx_skip or set()}) or True)
bot.reply = lambda gid, text, msg_id=None, quote=True: (
    SENT.append({"qq": "", "text": text, "mode": "raw", "quote": quote}) or "mid-1")

_mid_seq = [0]


def _win(members, lead, replied=0):
    """造一个窗口对象，结构跟 _conv_open 建的一致。"""
    now = time.time()
    return {"round": 1, "opened_by": lead, "lead": lead, "members": members,
            "replied": replied, "started": now, "last": now,
            "last_lead": now, "lead_key": None}


def ev(qq, segments, t=None):
    _mid_seq[0] += 1
    return {"post_type": "message", "message_type": "group", "group_id": GID,
            "user_id": qq, "self_id": SELF, "message_id": f"m{_mid_seq[0]}",
            "time": t or time.time(), "sender": {"card": f"人{qq[-2:]}"},
            "message": segments}


def txt(s, at=False):
    segs = []
    if at:
        segs.append({"type": "at", "data": {"qq": SELF}})
    segs.append({"type": "text", "data": {"text": s}})
    return segs


def ok(name, cond, extra=""):
    print(f"{'✅' if cond else '❌'} {name}{('  ' + extra) if extra else ''}")
    return bool(cond)


print("\n══ 1. 连发合并：三条短句只答一次 ══")
SENT.clear()
bot.pending.clear(); bot.conv.clear(); bot.last_reply.clear()
t0 = time.time()
bot.handle(ev(U1, txt("这个料又断丝了", at=True), t0))
bot.handle(ev(U1, txt("含水率是不是又超了"), t0 + 1))
bot.handle(ev(U1, txt("上批也是"), t0 + 2))
print(f"   待发槽 {len(bot.pending)} 条")
ok("三条并成一个槽", len(bot.pending) == 1)
ok("还没发", len(SENT) == 0)
bot._flush_pending(t0 + 4.5)
ok("合并成一次回答", len(SENT) == 1, str(SENT))
ok("三段都带上了", SENT and SENT[0]["text"].count("\n") == 2)
ok("mode 是 reply", SENT and SENT[0]["mode"] == "reply")
ok("被 @ 的那句被排掉（skip 非空）", SENT and len(SENT[0]["skip"]) == 3)
ok("聊起来后开了窗口", GID in bot.conv, str(bot.conv.get(GID)))

print("\n══ 2. 中间不插话：有人连发时另一人不接 ══")
SENT.clear()
bot.pending.clear()
bot.handle(ev(U1, txt("我先把参数发了", at=True), t0 + 10))
ok("U1 正在连发", bot._pending_has(GID))
before = len(SENT)
bot.handle(ev(U2, txt("那我也说一句看看它接不接这个话", ), t0 + 10.5))
ok("U2 这句没被接", len(SENT) == before)
bot.pending.clear()

print("\n══ 3. 会话窗口：不 @ 也接着判断 ══")
Q.M.chat = lambda msgs, args, temperature=0.0, max_tokens=12: "回"
SENT.clear()
bot.conv.clear(); bot.last_reply.clear(); bot.pending.clear()
bot.handle(ev(U1, txt("你在吗", at=True), t0 + 20))
bot._flush_pending(t0 + 23)
ok("第一轮答了", len(SENT) == 1, str(SENT[-1:]))
SENT.clear()
bot.handle(ev(U1, txt("刚才说到哪了"), t0 + 30))
bot._flush_pending(t0 + 33)
ok("不 @ 也接了（follow）", SENT and SENT[0]["mode"] == "follow", str(SENT))
ok("本轮计数 +1", (bot.conv.get(GID) or {}).get("replied") == 1)

print("\n══ 4. 连回上限 10 条：到顶后单独问模型 ══")
bot.conv[GID] = _win({U1: {"last": time.time(), "n": 1, "nick": "人12"}}, lead=U1, replied=10)
calls = []
_real_chat = Q.M.chat
def fake_chat(msgs, args, temperature=0.0, max_tokens=12):
    calls.append(msgs[0]["content"])
    return "继续" if "继续" in msgs[0]["content"] else "回"
Q.M.chat = fake_chat
SENT.clear()
bot.handle(ev(U1, txt("还有一件事"), time.time()))
bot._flush_pending(time.time() + 3)
ok("到了 10 条也调了一次判断", len(calls) == 1)
ok("用的是「还该继续」提示词", calls and "连着回了" in calls[0])
ok("模型说继续就继续回", SENT and SENT[0]["mode"] == "follow", str(SENT))
ok("计数变成 11", (bot.conv.get(GID) or {}).get("replied") == 11)

calls.clear(); SENT.clear()
bot.conv[GID] = _win({U1: {"last": time.time(), "n": 1, "nick": "人12"}}, lead=U1, replied=11)
Q.M.chat = lambda msgs, args, temperature=0.0, max_tokens=12: (calls.append(1), "停")[1]
bot.handle(ev(U1, txt("算了不说了"), time.time()))
bot._flush_pending(time.time() + 3)
ok("模型说停就不回", len(SENT) == 0)
ok("说完停就关窗", GID not in bot.conv)

cfg.put("follow.judge", False)
calls.clear(); SENT.clear()
bot.conv[GID] = _win({U1: {"last": time.time(), "n": 1, "nick": "人12"}}, lead=U1, replied=10)
Q.M.chat = lambda msgs, args, temperature=0.0, max_tokens=12: (calls.append(1), "继续")[1]
bot.handle(ev(U1, txt("再说一句"), time.time()))
bot._flush_pending(time.time() + 3)
ok("judge 关着也照样问（到顶必须问）", len(calls) == 1)
ok("继续就继续回", SENT and SENT[0]["mode"] == "follow")
cfg.put("follow.judge", True)

print("\n══ 5. 绝对上限：到 30 条连问都不问 ══")
calls.clear(); SENT.clear()
bot.conv[GID] = _win({U1: {"last": time.time(), "n": 1, "nick": "人12"}}, lead=U1, replied=30)
bot.handle(ev(U1, txt("那我再说一句"), time.time()))
bot._flush_pending(time.time() + 3)
ok("abs_max 直接收工，不问模型", len(calls) == 0 and len(SENT) == 0)
ok("窗口被清掉", GID not in bot.conv)

print("\n══ 6. 引用三档 ══")
Q.M.chat = _real_chat
cfg.put("reply.quote", "always")
ok("always 短句也引用", bot._quote_on("reply", "嗯", GID) is True)
cfg.put("reply.quote", "never")
ok("never 长句也不引用", bot._quote_on("reply", "x" * 100, GID) is False)
cfg.put("reply.quote", "auto")
ok("auto 短句不引用", bot._quote_on("reply", "嗯对", GID) is False)
ok("auto 长回复引用", bot._quote_on("reply", "x" * 50, GID) is True)
ok("auto 插话不引用", bot._quote_on("chatter", "x" * 50, GID) is False)
ok("auto 跟聊不引用", bot._quote_on("follow", "x" * 50, GID) is False)
bot.persona.note_at(GID); bot.persona.note_at(GID)
ok("auto 两人同时 @ 就引用", bot._quote_on("reply", "x" * 20, GID) is True)

print("\n══ 7. 精力双轨：聊天回血、投喂不改精力 ══")
bot.persona.g(GID)["energy"] = 0.1
bot.persona.g(GID)["energy_at"] = time.time()
e0 = bot.persona.energy(GID)
for i in range(10):
    bot.persona.note_activity(GID)
e1 = bot.persona.energy(GID)
ok("十句消息能把精力拉起来", e1 > e0 + 0.15, f"{e0:.2f}→{e1:.2f}")
bot.persona.g(GID)["energy"] = 0.9
bot.persona.g(GID)["energy_at"] = time.time()
ok("精力高时系数 1.1", bot.persona.energy_factor(GID) > 1.0)
bot.persona.spend_energy(GID)
ok("说一句会扣精力", bot.persona.energy(GID) < 0.9)
bot.persona.g(GID)["energy"] = 0.0
ok("精力 0 时系数 0.45", bot.persona.energy_factor(GID) == 0.45)
ok("精力 0 不拦回复（只影响语气）", bot.persona.verbosity(GID) >= 0.3)

# 白饭见底不再拖垮行为：碗 0、精力满 → 系数仍是 1.1
bot.persona.g(GID)["bowl"] = 0
bot.persona.g(GID)["energy"] = 1.0
ok("白饭 0 + 精力满 → 行为不受影响", bot.persona.energy_factor(GID) == 1.10)

print("\n══ 8. 单条长消息不等待（即时感） ══")
SENT.clear(); bot.pending.clear(); bot.last_reply.clear()
bot.handle(ev(U2, txt("我想问一下上个月那批料的含水率检测报告还在吗谢谢", at=True), time.time()))
ok("长句直接发，不进合并槽", len(bot.pending) == 0 and len(SENT) == 1, str(SENT))

print("\n══ 9. 状态行同时报精力与白饭 ══")
line = bot.persona.status_line(GID)
print("   " + line)
ok("状态行有精力", "精力" in line)
ok("状态行有白饭", "白饭" in line)

print("\n══ 10. 隔太久的不并进同一槽 ══")
SENT.clear(); bot.pending.clear(); bot.conv.clear(); bot.last_reply.clear()
Q.M.chat = lambda msgs, args, temperature=0.0, max_tokens=12: "回"
t9 = time.time()
bot.handle(ev(U2, txt("我这边有个问题", at=True), t9))
bot.handle(ev(U2, txt("十分钟后我再说下半句", at=True), t9 + 30))
ok("第一句先被发掉", len(SENT) == 1, str(SENT))
ok("第二句进了新槽", len(bot.pending) == 1)
bot.pending.clear()

print("\n══ 11. 跳版本升级：13 直接到 15，一次改完并落盘 ══")
# 用户就是跳版本升的（1.5.4 → 1.5.7），所以这里锁死「不靠中间版本过桥」：
# 迁移表是一张平表，老值对得上就改，一次全改完；改完必须写回磁盘，否则每次
# 启动都重跑一遍、用户打开文件看到的还是旧值。
import json


def old_cfg(ver, **over):
    raw = {"version": ver, "_readme": "x", "我的自留地": {"a": 1},
           "reply": {"max_chars": 150, "max_tokens": 800, "temperature": 0.7},
           "persona": {"bowl_max": 20, "snack_below": 10, "snack_cap": 10,
                       "snack_gap_min": 60, "snack_gap_max": 180,
                       "snack_amount_min": 1, "snack_amount_max": 3,
                       "snack_talk_chance": 0.5, "feed_command": 5,
                       "feed_text": 1}}
    for path, val in over.items():
        a, b = path.split(".")
        raw[a][b] = val
    p = os.path.join(tempfile.mkdtemp(), "c.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False)
    return p


p1 = old_cfg(13)
c1 = B.Config.load(p1)
disk = json.load(open(p1, encoding="utf-8"))
ok("内存里升到当前版本", c1.get("version") == B.CONFIG_VERSION, str(c1.get("version")))
ok("磁盘也跟着改了版本号", disk.get("version") == B.CONFIG_VERSION, str(disk.get("version")))
ok("字数上限跟着升", disk["reply"]["max_chars"] == 50, str(disk["reply"]["max_chars"]))
ok("偷吃线跟着升", disk["persona"]["snack_below"] == 28, str(disk["persona"]["snack_below"]))
ok("新加的配置项补进文件", disk.get("follow", {}).get("join_min_reply") == 5,
   str(disk.get("follow", {}).get("join_min_reply")))
ok("不认识的键不被吞掉", disk.get("我的自留地") == {"a": 1}, str(disk.get("我的自留地")))
ok("留了 .bak", os.path.exists(p1 + ".bak"))

p2 = old_cfg(13, **{"persona.bowl_max": 25})
B.Config.load(p2)
d2 = json.load(open(p2, encoding="utf-8"))
ok("手改过的值不动", d2["persona"]["bowl_max"] == 25, str(d2["persona"]["bowl_max"]))
ok("没手改的照升", d2["persona"]["feed_command"] == 10, str(d2["persona"]["feed_command"]))

p3 = old_cfg(B.CONFIG_VERSION)
B.Config.load(p3)
d3 = json.load(open(p3, encoding="utf-8"))
ok("已经是最新版：旧值原样保留", d3["reply"]["max_chars"] == 150
   and d3["persona"]["bowl_max"] == 20, str(d3["persona"]["bowl_max"]))
ok("已经是最新版：不写盘（没留 .bak）", not os.path.exists(p3 + ".bak"))

print("\n══ 12. 精力收支：聊得越热闹越有劲，冷下去才蔫 ══")
# 旧数值是「收一句 +0.02、回一句 -0.08」，一比四。正常群就是「他一句我一句」，
# 每轮净亏 0.06，加上每小时掉 0.15，无论多热闹都只会往下走；掉到 0 就锁死，
# 因为从 0 起要真人连发四条而它一声不吭才回得来 —— 表现就是「一直在聊，
# 精力一直 0%」。这里锁住「能回血」和「冷群会掉」两件事。
from datetime import datetime as _dt
from persona import TZ as _TZ

P = bot.persona
G2 = "751244359"


def _at(y, m, d, h, mi=0):
    return _dt(y, m, d, h, mi, tzinfo=_TZ).timestamp()


def _set(e, ts):
    st = P.g(G2, ts)
    st["energy"] = e
    st["energy_at"] = ts


t = _at(2026, 12, 1, 14)                        # 白天，不受夜间回血影响
_set(0.0, t)
for _ in range(20):                             # 一呼一应 20 轮
    P.note_activity(G2, 1, t)
    P.spend_energy(G2, t)
ok("一比一聊 20 轮，从 0 爬到 0.4 左右", 0.30 < P.energy(G2, t) < 0.50,
   f"{P.energy(G2, t):.2f}")

_set(0.0, t)
for _ in range(10):                             # 真人 3 句、它回 1 句
    for _ in range(3):
        P.note_activity(G2, 1, t)
    P.spend_energy(G2, t)
ok("正常群（3:1）很快回满", P.energy(G2, t) > 0.85, f"{P.energy(G2, t):.2f}")

_set(0.8, t)
ok("冷群白天每小时掉 0.08", abs(P.energy(G2, t + 3600) - 0.72) < 1e-6,
   f"{P.energy(G2, t + 3600):.2f}")

n1 = _at(2026, 12, 2, 1)                        # 夜里 1 点，睡着的时段
_set(0.2, n1)
ok("夜里按小时回血", abs(P.energy(G2, n1 + 4 * 3600) - 0.40) < 1e-6,
   f"{P.energy(G2, n1 + 4 * 3600):.2f}")
_set(0.9, n1)
ok("夜里回血到 1.0 封顶，不越界", P.energy(G2, n1 + 4 * 3600) == 1.0,
   f"{P.energy(G2, n1 + 4 * 3600):.2f}")

n2 = _at(2026, 12, 1, 23)                       # 23 点还是白天，照掉
_set(0.5, n2)
ok("23 点仍按白天算（掉，不回）", P.energy(G2, n2 + 3600) < 0.5,
   f"{P.energy(G2, n2 + 3600):.2f}")

_set(1.0, t)
ok("满格时折减系数最高 1.10", P.energy_factor(G2, t) == 1.10, str(P.energy_factor(G2, t)))
_set(0.0, t)
ok("归零时折减到 0.45（还是能说话，只是短）",
   P.energy_factor(G2, t) == 0.45, str(P.energy_factor(G2, t)))

_set(0.9, t)
st = P.g(G2, t)
st["energy_at"] = 0.0                           # energy_at 是脏数据
v = P.energy(G2, t)
ok("energy_at 是 0 时按「刚初始化」处理，不崩也不卡", 0.0 <= v <= 1.0, str(v))

print("\n══ 13. 心情坐标：静息点、被夸、被欺负、被连喊 ══")
# 存的是 (v 愉悦度, a 唤醒度) 两个连续值，标签由坐标推出来。静息点就是
# (0.00, 0.35)，所以「心情：平常（v=+0.00 a=0.35）」= 此刻没有情绪在生效。
P = bot.persona
_ts = _at(2026, 12, 1, 15)


def _va_reset(v=0.0, a=0.35):
    st = P.g(G2, _ts)
    st["va"] = [v, a]
    st["va_at"] = _ts
    st["mood_reason"] = ""


_va_reset()
v, a = P._va(G2, _ts)
ok("静息点就是 (0.00, 0.35)", v == 0.0 and a == 0.35, f"{v:+.2f}/{a:.2f}")
ok("静息点显示「平常」", P.mood_detail(G2, _ts).startswith("平常"),
   P.mood_detail(G2, _ts))

_va_reset()
bot.detect_mood(G2, "你也太可爱了吧", _ts)
ok("被夸 → 愉悦度上去", P._va(G2, _ts)[0] > 0.2, str(P._va(G2, _ts)))
# 断言标签而不是具体措辞：措辞随性格档变，标签不随——这一组测的是坐标，
# 措辞在 15 组里单独测。
ok("被夸 → 标签是害羞",
   P._mood_of(*P._va(G2, _ts)) == "shy", str(P._mood_of(*P._va(G2, _ts))))

_va_reset()
bot.detect_mood(G2, "你这笨鱼", _ts)
ok("被欺负 → 愉悦度下来", P._va(G2, _ts)[0] < -0.3, str(P._va(G2, _ts)))
# 这条是本次修的：−0.26 差 0.02 到 −0.28 的门槛，单次被说一句会显示「平常」
ok("被欺负 → 标签是委屈（不是平常）",
   P._mood_of(*P._va(G2, _ts)) == "sulky", str(P._mood_of(*P._va(G2, _ts))))

_va_reset()
now_real = time.time()
P.g(G2, now_real)["at_ts"] = []          # 前面的用例已经 @ 过，计数从这重新开始
for _ in range(3):
    bot.handle(ev(U1, txt("在吗", at=True), now_real))
ok("十分钟内被喊 3 次 → 标签是闹脾气",
   P._mood_of(*P._va(G2, now_real)) == "grumpy",
   str(P._mood_of(*P._va(G2, now_real))))
bot.pending.clear()
SENT.clear()

_va_reset()
P.bump(G2, dv=-0.34, da=-0.08, now=_ts, reason="被欺负了")
ok("半小时后自己缓过来", "平常" in P.mood(G2, _ts + 30 * 60)[0],
   P.mood(G2, _ts + 30 * 60)[0])

print("\n══ 14. 引用回复不算「被连喊」，一个窗口只罚一次 ══")
# 现场：群里正常引用着聊，七条下来心情变成 v=-0.99。两个原因叠在一起——
# 引用回复被判成 @（正常对话全算成使唤），而且 n≥3 之后每条都再叠一份
# -0.34，七条就是 -2.38，坐标当场撞底。
now14 = time.time()
bot.my_mids["mid-1"] = now14


def _quote(t):
    return ev(U1, [{"type": "reply", "data": {"id": "mid-1"}},
                   {"type": "text", "data": {"text": "所以呢"}}], t)


def _mood_reset(base):
    P.g(G2, base).update({"va": [0.0, 0.35], "va_at": base,
                          "at_ts": [], "at_fined": False, "mood_reason": ""})
    bot.pending.clear()
    bot.conv.clear()


_mood_reset(now14)
for i in range(7):
    bot.handle(_quote(now14 + i * 20))
ok("引用 7 条不计入连喊", len(P.g(G2, now14 + 200)["at_ts"]) == 0,
   str(len(P.g(G2, now14 + 200)["at_ts"])))
ok("引用 7 条之后还是平常", "平常" in P.mood(G2, now14 + 200)[0],
   P.mood(G2, now14 + 200)[0])

_mood_reset(now14)
for i in range(7):
    bot.handle(ev(U1, txt("在吗", at=True), now14 + i * 20))
v14 = P._va(G2, now14 + 200)[0]
ok("7 条真 @ 只罚一次（不是撞底）", -0.45 < v14 < -0.25, f"v={v14:+.2f}")
ok("罚了就该是闹脾气这个标签",
   P._mood_of(*P._va(G2, now14 + 200)) == "grumpy",
   str(P._mood_of(*P._va(G2, now14 + 200))))

_mood_reset(now14)
for i in range(3):
    bot.handle(ev(U1, txt("在吗", at=True), now14 + 900 + i * 20))
ok("上一轮滑过去之后，再连喊还能再罚一次",
   P._va(G2, now14 + 1000)[0] < -0.25, f"{P._va(G2, now14 + 1000)[0]:+.2f}")
bot.pending.clear()
SENT.clear()

print("\n══ 15. 性格档：乖巧（默认）/ 傲娇 ══")
# 群友反馈「有点傲娇，不喜欢，想要乖一点的」——脾气这几行原本写死在模板里，
# 现在拆成档：换档只换提示词里的脾气和心情说法，外形/记忆/话长规则不动。
sp_cute = Q.system_prompt(50, style="cute")
sp_ts = Q.system_prompt(50, style="tsundere")
ok("默认档的提示词里没有「傲娇」", "傲娇" not in sp_cute)
ok("默认档要求乖乖应下来", "乖乖应下来" in sp_cute)
# 否定句会反向暗示：「不摆烂」写进提示词，模型更容易把「摆烂」演出来
ok("默认档不用否定句写脾气",
   not any(w in sp_cute for w in ("摆烂", "嘴硬", "别扭")), sp_cute[:0])
ok("傲娇档还留着嘴硬", "傲娇嘴硬" in sp_ts)
ok("两档的提示词确实不同", sp_cute != sp_ts)

bot.cfg.put("persona.style", "cute")
st15 = P.g(GID, time.time())
st15["va"] = [-0.5, 0.6]
st15["va_at"] = time.time()
st15["energy"] = 0.8
st15["energy_at"] = time.time()
ok("乖巧档闹情绪也不说「摆烂」", "摆烂" not in P.mood(GID)[0], P.mood(GID)[0])
bot.cfg.put("persona.style", "tsundere")
ok("傲娇档才说摆烂", "摆烂" in P.mood(GID)[0], P.mood(GID)[0])

msg15 = bot.admin._set(["性格", "乖巧"], private=True)
ok("命令能把档切回来", "cute" in msg15, msg15)
msg15b = bot.admin._set(["性格", "温柔"], private=True)
ok("乱填的档位被拒并说明两档", "两档" in msg15b, msg15b)
ok("被拒之后档位没被改坏",
   bot.cfg.get("persona.style") in ("cute", "tsundere"),
   str(bot.cfg.get("persona.style")))
bot.cfg.put("persona.style", "cute")

print("\n══ 16. #性格：看一眼、换一档 ══")
ADM16 = "100000001"
bot.cfg.put("persona.style", "cute")

r16 = bot.admin.run(ADM16, "#性格", private=True)
ok("#性格 说得出当前档", "乖巧" in r16, r16.splitlines()[0])
ok("#性格 顺带说怎么换", "例：#性格" in r16, r16.splitlines()[-1])

r16 = bot.admin.run(ADM16, "#性格 傲娇", private=True)
ok("一条命令就能换档", bot.cfg.get("persona.style") == "tsundere",
   str(bot.cfg.get("persona.style")))
ok("换档有回执", "傲娇" in r16, r16.splitlines()[0])

r16 = bot.admin.run(ADM16, "#性格 乖巧", private=True)
ok("能换回来", bot.cfg.get("persona.style") == "cute",
   str(bot.cfg.get("persona.style")))

r16 = bot.admin.run(ADM16, "#性格 温柔", private=True)
ok("乱填的档位被拒", "两档" in r16, r16)
ok("被拒之后没改坏", bot.cfg.get("persona.style") == "cute",
   str(bot.cfg.get("persona.style")))

r16 = bot.admin.run(ADM16, "#状态", private=True)
ok("#状态 里能看到性格", "性格：" in r16,
   str([x for x in r16.splitlines() if "性格" in x]))
ok("非管理号发 #性格 一律静默",
   bot.admin.run("123456789", "#性格 傲娇", private=True) is None)
ok("「说法」那条命令还在（别把 style 这个动词占了）",
   "#说法" in bot.admin.run(ADM16, "#帮助", private=True))

print("\n══ 17. #曾用名：换过的名字都在 ══")
# 昵称历史在导入库里，每收一条消息记一次：66.9% 的号换过名，最多换过 69 个，
# 「他以前叫什么」是常问的问题，不是边角料。
from qq_import import QQIndex

_idx = QQIndex(os.path.join(tempfile.mkdtemp(), "members.db"))
_t0 = time.time() - 86400 * 60
for _i, _nm in enumerate(["小月", "月月", "月亮鱼"]):
    _idx.uid_for("1592375385", _nm, _t0 + _i * 86400 * 10)
_idx.conn.commit()
bot.idx = _idx

r17 = bot.admin.run(ADM16, "#曾用名 1592375385", private=True)
ok("几个名字都列出来", all(n in r17 for n in ("小月", "月月", "月亮鱼")),
   r17.replace("\n", " | ")[:80])
ok("标出现在叫哪个", "← 现在" in r17)
ok("给出名字总数", "共 3 个名字" in r17, r17.splitlines()[2])

r17b = bot.admin.run(ADM16, "#曾用名 小月", private=True)
ok("用旧名字也能查到本人", "1592375385" in r17b, r17b.splitlines()[0])

r17c = bot.admin.run(ADM16, "#曾用名", private=True)
ok("不带参数给用法", "#曾用名 1592375385" in r17c, r17c.replace("\n", " | ")[:60])

r17d = bot.admin.run(ADM16, "#曾用名 查无此人", private=True)
ok("查不到时说清楚", "没找到" in r17d, r17d.splitlines()[0])

print("\n══ 18. 表情包：偶尔用图代替这句话 ══")
import meme_pack as MP

ok("精选表非空且没有重复编号", len(MP.STEMS) == len(set(MP.STEMS)) and MP.STEMS,
   f"{len(MP.STEMS)} 张")
ok("每个场景都有图", all(MP.BY_SCENE[k] for k in MP.SCENES),
   str({k: len(v) for k, v in MP.BY_SCENE.items()}))
ok("每张都有说明", all(MP.NOTE_OF.get(x) for x in MP.STEMS))

# 用本地假文件代替下载：测试不联网
_fake = os.path.join(tempfile.mkdtemp(), "x.webp")
open(_fake, "wb").write(b"RIFF" + b"0" * 4096)
_orig_fetch = bot.fetch_meme
bot.fetch_meme = lambda stem: _fake
_calls = []
bot.api_call = lambda action, **kw: (_calls.append((action, kw))
                                     or {"data": {"message_id": "m-meme"}})
bot.cfg.put("meme.enabled", True)
bot.cfg.put("meme.cooldown_s", 0)
bot.cfg.put("meme.max_per_hour", 0)
bot._meme_recent.clear()
bot._meme_last.clear()
bot._meme_hist.clear()

bot.cfg.put("meme.chance", 0.0)
ok("概率 0 时绝不用图", not bot.maybe_meme(GID, "reply", "好呀") and not _calls)

bot.cfg.put("meme.chance", 1.0)
ok("概率 100 时会用图", bot.maybe_meme(GID, "reply", "好呀"),
   str([c[0] for c in _calls][:1]))
_seg = _calls[0][1]["message"][0]
ok("发的是图片段（base64 内联）",
   _seg["type"] == "image" and _seg["data"]["file"].startswith("base64://"),
   _seg["type"] + " " + _seg["data"]["file"][:14])

ok("长回复不换成图（信息会丢）",
   not bot.maybe_meme(GID, "reply", "这" * 40))
ok("偷吃嘟囔不换成图（有它自己的调子）",
   not bot.maybe_meme(GID, "sneak", "饭我吃的"))

bot.cfg.put("meme.cooldown_s", 240)
bot._meme_last.clear()
bot.maybe_meme(GID, "reply", "好呀")
ok("冷却期内第二张不发", not bot.maybe_meme(GID, "reply", "好呀"))

bot.cfg.put("meme.cooldown_s", 0)
bot.cfg.put("meme.max_per_hour", 2)
bot._meme_hist.clear()
bot._meme_last.clear()
first = bot.maybe_meme(GID, "reply", "好呀")
second = bot.maybe_meme(GID, "reply", "好呀")
third = bot.maybe_meme(GID, "reply", "好呀")
ok("每小时上限挡得住", first and second and not third, f"{first},{second},{third}")

bot.cfg.put("meme.max_per_hour", 0)
bot._meme_recent.clear()
scenes = {bot.pick_meme_scene(GID, "feed", "谢谢投喂")}
ok("投喂这一轮一定用吃饭图", scenes == {"eat"}, str(scenes))
st18 = bot.persona.g(GID)
st18["va"] = [-0.5, 0.6]
st18["va_at"] = time.time()
ok("在闹情绪时用闹情绪的图",
   bot.pick_meme_scene(GID, "reply", "嗯") == "grumpy",
   bot.pick_meme_scene(GID, "reply", "嗯"))

bot.api_call = lambda action, **kw: {}          # 发失败
_dry = bot.a.dry_run
bot.a.dry_run = False                           # 测试桩默认 dry-run，会短路成败判断
ok("发送失败就回退（调用方接着发文字）",
   not bot.maybe_meme(GID, "reply", "好呀"))
bot.a.dry_run = _dry
bot.api_call = lambda action, **kw: (_calls.append((action, kw))
                                     or {"data": {"message_id": "m-meme"}})

ok("有图可挑且不会连着重复",
   len({bot.pick_meme("eat") for _ in range(3)}) == 3)
bot.fetch_meme = _orig_fetch

r18 = bot.admin.run(ADM16, "#表情包", private=True)
ok("#表情包 说得出开关和概率", "表情包：" in r18 and "% " in r18, r18.splitlines()[0])
r18b = bot.admin.run(ADM16, "#表情包 关", private=True)
ok("#表情包 关 能关掉", bot.cfg.get("meme.enabled") is False, r18b)
r18c = bot.admin.run(ADM16, "#表情包 概率 0.3", private=True)
ok("#表情包 概率 能改", abs(float(bot.cfg.get("meme.chance")) - 0.3) < 1e-9, r18c)
bot.cfg.put("meme.enabled", True)

print("\n══ 19. 文案：发出去的图能被追问「这什么梗」 ══")
ok("精选项绝大多数有文案",
   sum(1 for x in MP.STEMS if (MP.STORY.get(x) or ('', '', ''))[1]) >= 30,
   str([x for x in MP.STEMS if not (MP.STORY.get(x) or ('', '', ''))[1]]))
ok("文案覆盖了绝大部分图", len(MP.STORY) >= 1000, f"{len(MP.STORY)} 条")
ok("精选里绝大多数有完整文案",
   sum(1 for x in MP.STEMS if x in MP.STORY) >= len(MP.STEMS) - 6,
   f"{sum(1 for x in MP.STEMS if x in MP.STORY)}/{len(MP.STEMS)}")

# 发一张，看记不记得是哪张
_fake2 = os.path.join(tempfile.mkdtemp(), "y.webp")
open(_fake2, "wb").write(b"RIFF" + b"0" * 4096)
bot.fetch_meme = lambda stem: _fake2
bot.cfg.put("meme.enabled", True)
bot.cfg.put("meme.chance", 1.0)
bot.cfg.put("meme.cooldown_s", 0)
bot.cfg.put("meme.max_per_hour", 0)
bot._meme_last.clear(); bot._meme_hist.clear(); bot._meme_recent.clear()
bot._meme_last_sent.clear()
ok("发出去之后记得是第几张", bot.maybe_meme(GID, "reply", "好呀")
   and bot._meme_last_sent.get(GID) in MP.STEMS,
   str(bot._meme_last_sent.get(GID)))

ok("发出去的是目录里的一张", bot._meme_last_sent.get(GID) in MP.STEMS,
   str(bot._meme_last_sent.get(GID)))
bot._meme_last_sent[GID] = "1171"          # 固定成一张有文案的，专测注入
_blk = bot.meme_facts(GID, "你刚发的那张图什么梗")
ok("被追问时把文案递进去", MP.STORY["1171"][1][:12] in _blk, _blk[:40])
ok("没追问时一个 token 都不花", bot.meme_facts(GID, "今天天气不错") == "")
bot._meme_last_sent.clear()
ok("没发过图就不注入", bot.meme_facts(GID, "这什么梗") == "")
bot.fetch_meme = _orig_fetch

r19 = bot.admin.run(ADM16, "#梗 1171", private=True)
ok("#梗 按编号查得到", "1171" in r19 and "长卷" in r19, r19.splitlines()[0])
r19b = bot.admin.run(ADM16, "#梗 白饭", private=True)
ok("#梗 按关键词查得到", "找到" in r19b or "白饭" in r19b, r19b.splitlines()[0])
r19c = bot.admin.run(ADM16, "#梗 000000", private=True)
ok("#梗 查不到时说清楚", "没找到" in r19c, r19c.splitlines()[0])
r19d = bot.admin.run(ADM16, "#梗", private=True)
ok("#梗 不带参数给用法", "按编号查" in r19d, r19d.splitlines()[0])

print("\n══ 20. 进程还在、对话停了：能自己看出来、也不会再静默死掉 ══")
# 症状：容器活着、端口 200、群里一个字不回。原因是工作线程死了而没人知道。
# 这里锁三件事：单步异常不带走线程、健康信息能说明白、正常退出不被看门狗复活。

bot.maybe_reload = lambda: None
bot.maybe_consolidate = lambda: None
bot.maybe_snack = lambda: None
_dummy_flush = bot._flush_pending
bot._flush_pending = lambda: (_ for _ in ()).throw(RuntimeError("模拟配置读错"))
_err0 = bot.err_n
_failed = bot.pre_steps()
bot._flush_pending = _dummy_flush
ok("某一步炸了，这一轮只算失败、不抛出去", _failed == 1, str(_failed))
ok("异常计数 +1", bot.err_n == _err0 + 1, str(bot.err_n))

_h = bot.health()
for k in ("worker", "loop", "queue", "idle_evt_s", "idle_reply_s",
          "errors", "revives", "up_s"):
    if k not in _h:
        break
ok("健康信息字段齐全", k in _h if _h else False, str(sorted(_h)))
txt20 = bot.health_text()
ok("第一行仍是容器探活要的那句", txt20.splitlines()[0] == "qq_chat alive",
   txt20.splitlines()[0])
ok("说得出工作线程在不在", ("在跑" in txt20) or ("没起来" in txt20),
   txt20.splitlines()[2])
ok("说得出队列积压和上次发言", "队列积压" in txt20 and "上次发言" in txt20)

bot.boot_ok = False
ok("线程没起来时直接说「对话不会有人处理」",
   "对话不会有人处理" in bot.health_text())
bot.boot_ok = True

ok("默认不在退出状态（看门狗才会守）", bot.stopping is False)
bot.stop()
ok("stop() 之后看门狗不再复活它", bot.stopping is True)
bot.stopping = False

print("\n══ 21. 全量目录：联网优先、本地兜底 ══")
ok("目录收了 1000 张以上", len(MP.ALL_STEMS) >= 1000, f"{len(MP.ALL_STEMS)} 张")
ok("每张都有场景和标题",
   all(MP.CATALOG[x][0] and MP.CATALOG[x][1] for x in MP.ALL_STEMS))
ok("精选那 36 张全在目录里", all(x in MP.CATALOG for x in MP.STEMS))
ok("按场景分好了（吃饭类最多）",
   len(MP.BY_SCENE_ALL.get("eat", [])) > 50,
   str({k: len(v) for k, v in sorted(MP.BY_SCENE_ALL.items(),
                                     key=lambda x: -len(x[1]))[:4]}))

bot.cfg.put("meme.pool", "curated")
bot._meme_recent.clear()
ok("精选池只挑看过的那批", bot.pick_meme("eat") in MP.BY_SCENE["eat"])
bot.cfg.put("meme.pool", "all")
bot._meme_recent.clear()
_s21 = bot.pick_meme("eat")
ok("全量池能挑到精选之外的图", _s21 in MP.BY_SCENE_ALL["eat"], _s21)

bot.fetch_story_online = lambda stem: {}      # 断网
_t21, _say21, _o21 = bot.meme_story("1171")
ok("断网时用本地文案", ("长卷" in _say21) or ("上下文" in _say21), _say21[:30])
_t22 = bot.meme_story("1902")[0]
ok("目录里没文案的图，断网时至少给标题", "31 分" in _t22, _t22[:26])

r21 = bot.admin.run(ADM16, "#梗 1902", private=True)
ok("#梗 查到目录里的编号", "1902" in r21, r21.splitlines()[0])
r21b = bot.admin.run(ADM16, "#表情包 全量", private=True)
ok("#表情包 全量 能切换", bot.cfg.get("meme.pool") == "all", r21b)
r21c = bot.admin.run(ADM16, "#表情包 精选", private=True)
ok("#表情包 精选 能切回去", bot.cfg.get("meme.pool") == "curated", r21c)

print("\n══ 22. 引用回「屏蔽」：管理员专用、不进记忆 ══")
# 用法：管理号引用机器人刚发的那张表情包，回两个字「屏蔽」。
# 关键约束：这条指令绝不能进记忆库/上下文（否则检索里全是「屏蔽」），
# 非管理号发的连日志都只留一行，不回、不记、不计数。
_adm22 = "100000001"
_USER22 = "1592375385"

def _q(mid, txt22):
    return [{"type": "reply", "data": {"id": mid}},
            {"type": "text", "data": {"text": txt22}}]

bot.cfg.put("meme.pool", "curated")
bot.cfg.put("meme.enabled", True)
bot._meme_recent.clear()
_stem22 = bot.pick_meme("eat")
_f22 = os.path.join(tempfile.mkdtemp(), "z.webp")
open(_f22, "wb").write(b"RIFF" + b"0" * 4096)
bot.fetch_meme = lambda stem: _f22
bot.api_call = lambda action, **kw: {"data": {"message_id": "mid-22"}}
_dry22 = bot.a.dry_run
bot.a.dry_run = False          # dry-run 会短路在「记 mid」之前，测试要真走发送分支
bot.send_meme(GID, _stem22)
bot.a.dry_run = _dry22
ok("发出的图记得住是哪张", bot._meme_of_mid.get("mid-22") == _stem22, _stem22)

_sent22 = []
bot.reply = lambda gid, text, mid=None, quote=True: (_sent22.append(text) or "mid-x")
_ctx0 = len(bot.persona.ctx.get(GID, []))
_e0 = bot.persona.energy(GID)
bot.handle(ev(_USER22, _q("mid-22", "屏蔽"), time.time()))
ok("非管理号发「屏蔽」：不拉黑", _stem22 not in bot._blocked, str(bot._blocked))
ok("非管理号发「屏蔽」：不进上下文",
   len(bot.persona.ctx.get(GID, [])) == _ctx0,
   f"{_ctx0} → {len(bot.persona.ctx.get(GID, []))}")
ok("非管理号发「屏蔽」：不回话", not _sent22, str(_sent22))

bot.handle(ev(_adm22, _q("mid-22", "屏蔽"), time.time()))
ok("管理号发「屏蔽」：拉黑成功", _stem22 in bot._blocked, str(bot._blocked))
ok("有回执", bool(_sent22) and "不发了" in _sent22[-1], str(_sent22[-1:]))
ok("管理号这条也不进上下文",
   len(bot.persona.ctx.get(GID, [])) == _ctx0, str(len(bot.persona.ctx.get(GID, []))))

bot._meme_recent.clear()
_picks22 = [bot.pick_meme("eat") for _ in range(120)]
ok("拉黑后不会再挑到它", _stem22 not in _picks22, _stem22)

_bot2 = Q.Bot(bot.a, bot.cfg)
ok("黑名单落盘，重启还在", _stem22 in _bot2._blocked, str(_bot2._blocked))

bot.handle(ev(_adm22, _q("mid-22", "解除屏蔽"), time.time()))
ok("解除屏蔽能撤回", _stem22 not in bot._blocked, str(bot._blocked))

_sent22.clear()
bot.handle(ev(_adm22, _q("mid-x", "屏蔽"), time.time()))
ok("引用的不是图时说明怎么用", "引用" in (_sent22[-1] if _sent22 else ""),
   str(_sent22[-1:]))

print("\n══ 23. 线上更新：把站上新收录的图拉回本地 ══")
# 站点一直在收新图。包里的目录是发版时的快照，更新必须落在 /data（包里那份
# 每次 update.sh 都会被覆盖），启动时再合并回内存。
ok("标题能认出情绪", MP.classify("鲸娘吃撑浮不起来") == "eat")
ok("设定图/图鉴不进池子", MP.classify("鲸娘三岁成长图鉴") == "")
ok("脏话/擦边不进池子", MP.classify("喵你妈滚暴怒") == "")

# 换一个干净的缓存目录：这条用例会写文件，别和别的用例共用
bot.cfg.put("meme.dir", tempfile.mkdtemp())
bot._meme_extra_n = 0
_extra = bot.extra_catalog_path()
os.makedirs(bot.meme_dir(), exist_ok=True)
with open(_extra, "w", encoding="utf-8") as f:
    f.write("99001|happy|新图·笑到打滚\n99002|eat|新图·扒白饭\n"
            "99003|misc|认不出的\n99001|happy|重复的不算\n")
_before = len(MP.ALL_STEMS)
_added = bot.reload_meme_catalog()
ok("补充目录按编号去重后并进来", _added == 3, str(_added))
ok("目录真的变长了", len(MP.ALL_STEMS) == _before + 3,
   f"{_before} → {len(MP.ALL_STEMS)}")
ok("新图能进对应场景", "99001" in MP.BY_SCENE_ALL.get("happy", []))
ok("状态里报得出线上补了几张", bot._meme_extra_n == 3, str(bot._meme_extra_n))

# 更新入口：后台跑，抓完私聊通知。这里把抓取打桩，只验落盘与合并。
bot.fetch_archive_catalog = lambda: {"99004": "鲸娘趴地睡着了zzz",
                                     "99005": "鲸娘端碗干饭",
                                     "99006": "鲸娘三岁成长图鉴"}
_msg = bot.update_meme_catalog(notify_qq="")
ok("更新是后台跑的，立刻返回", "开始" in _msg, _msg)
for _ in range(30):
    if not bot._meme_refreshing:
        break
    time.sleep(0.1)
ok("抓完后台线程收尾", bot._meme_refreshing is False)
ok("新认出的两张进了目录", "99004" in MP.CATALOG and "99005" in MP.CATALOG)
ok("认不出的那张被丢掉", "99006" not in MP.CATALOG)
with open(_extra, encoding="utf-8") as f:
    _lines = [x for x in f.read().splitlines() if x.strip()]
ok("补充表写盘（含上一轮的）", len(_lines) == 5, f"{len(_lines)} 行")

_again = Q.Bot(bot.a, bot.cfg).reload_meme_catalog()
ok("重启后能读回补充表", _again == 0 and bot._meme_extra_n == 5,
   f"新增 {_again}｜文件 {bot._meme_extra_n} 行")

print("\n══ 24. #发言：最近每天说了几句、哪天断了 ══")
# 和 #人物 的分工：#人物 是累计画像（一共多少、作息、口头禅），答「这人是谁」；
# #发言 答「最近还在不在」——换班、潜水、突然活跃，累计数字看不出来。
import json
import sqlite3 as _sq3
from datetime import datetime as _dt24, timedelta as _td24, timezone
from persona import TZ as _TZ24

_uid24 = bot.idx.uid_for("1592375385", "月月", time.time())
bot.idx.conn.commit()
_conn24 = _sq3.connect(":memory:")
_conn24.row_factory = _sq3.Row
_conn24.execute("CREATE TABLE memories(id INTEGER PRIMARY KEY, text TEXT,"
                " scope TEXT, meta TEXT, created_at REAL)")
_orig_store = bot.store
bot.store = types.SimpleNamespace(conn=_conn24, search=lambda *a, **k: [])

_now24 = _dt24.now(_TZ24)


def _add24(days_ago, h, mi, txt24):
    ts = (_now24 - _td24(days=days_ago)).replace(hour=h, minute=mi,
                                                 second=0).timestamp()
    _conn24.execute(
        "INSERT INTO memories(text,scope,meta,created_at) VALUES(?,?,?,?)",
        (f"{_uid24}: {txt24}", bot.a.scope,   # 和 Bot 查询用的 scope 一致
         json.dumps({"uid": _uid24, "src": "human"}), ts))


_add24(0, 14, 30, "在吗")
_add24(0, 14, 31, "今天吃啥")
_add24(1, 20, 0, "我回来了")
for _i in range(4):                     # 三天前连说 4 条
    _add24(3, 12 + _i, 0, "随便说一句")

_st24 = bot.speak_stats(GID, "1592375385", 7)
ok("统计到这几天全部发言", _st24["total"] == 7, str(_st24["total"]))
ok("字数扣掉了 uid 前缀", _st24["chars"] == len("在吗") + len("今天吃啥")
   + len("我回来了") + 4 * len("随便说一句"), str(_st24["chars"]))
ok("按天分桶", {x[0]: x[1] for x in _st24["daily"]}.__len__() == 3,
   str([(x[0], x[1]) for x in _st24["daily"]]))

r24 = bot.admin.run(ADM16, "#发言 1592375385", private=True)
ok("报得出总数与平均", "共 7 条" in r24 and "平均" in r24, r24.splitlines()[1])
ok("今天/昨天有标签", "今天" in r24 and "昨天" in r24, r24)
ok("没说话的日期合并成区间", "没说话：" in r24,
   str([x for x in r24.splitlines() if x.startswith("没说话")]))
ok("跨天区间用 ~ 连接", "~" in r24, str([x for x in r24.splitlines() if "~" in x]))

r24b = bot.admin.run(ADM16, "#发言 1592375385 2", private=True)
ok("天数参数生效", "最近 2 天" in r24b, r24b.splitlines()[0])

r24c = bot.admin.run(ADM16, "#发言 123456789", private=True)
ok("查不到时说清楚", "没有" in r24c or "记录" in r24c, r24c.splitlines()[0])
r24d = bot.admin.run(ADM16, "#发言", private=True)
ok("不带参数给用法", "#发言 张三" in r24d, r24d.splitlines()[0])
ok("非管理号一律静默",
   bot.admin.run("12345678", "#发言 1592375385", private=True) is None)
bot.store = _orig_store

print("\n══ 25. 今日菜价：RSS 汇总 + 自绘卡片 + 星空码 ══")
import rssprice as RP

def _mk_item(crop, price, code, at):
    """造一条 item。pubDate 用 GMT（跟真实 feed 一致），at 是 epoch 秒。"""
    # 仿真实站点：字段尾巴写 GMT，内容是北京时间（实测事故的来源）
    pub = _dt24.fromtimestamp(float(at), _TZ24).strftime(
        "%a, %d %b %Y %H:%M:%S GMT")
    rule = "大于" if price > 20 else "小于"
    return (f"<item><title>{crop}菜价提醒</title>"
            f"<description>你订阅的{crop}菜价{rule}20，当前出现{price}。"
            f"发布者：匿名用户，星空码：{code}</description>"
            f"<pubDate>{pub}</pubDate></item>")


_N25 = time.time()
_T25 = [_N25 - 300, _N25 - 180, _N25 - 120, _N25 - 90]
FIX = ("<rss><channel>"
       + _mk_item("辣椒", 24, "U9QQFVGP", _T25[1])
       + _mk_item("辣椒", 24, "U9QQFVGP", _T25[0])
       + _mk_item("小麦", 31, "GUHKGJBJ", _T25[2])
       + _mk_item("水稻", 12, "ABCD1234", _T25[3])
       + "</channel></rss>")
_crops = RP.parse(FIX)
ok("每种作物只留一条", len(_crops) == 3, str([c["crop"] for c in _crops]))
ok("每种取最高价", {c["crop"]: c["price"] for c in _crops}
   == {"辣椒": 24.0, "小麦": 31.0, "水稻": 12.0},
   str({c["crop"]: c["price"] for c in _crops}))
ok("按价格降序", _crops[0]["crop"] == "小麦", _crops[0]["crop"])
ok("阈值只留在数据里备查（不展示）",
   any(c["rule"] == "大于 20" for c in _crops), str([c["rule"] for c in _crops]))
ok("优先级：最高价那条的阈值",
   [c for c in _crops if c["crop"] == "辣椒"][0]["rule"] == "大于 20")
ok("每条都带星空码",
   all(c.get("code") for c in _crops), str([c.get("code") for c in _crops]))
ok("同一作物多次提醒不重复占行", len({c["crop"] for c in _crops}) == len(_crops))

# 档次：每日 12:00 / 20:00 清零，跨零点仍算 20:00 那一档
_d25 = _dt24(2026, 12, 7, tzinfo=_TZ24)
def _slot(h, mi):
    return RP.slot_start(_d25.replace(hour=h, minute=mi).timestamp())[1]
ok("11:59 属于前一天 20:00 档", _slot(11, 59) == "20:00 后", _slot(11, 59))
ok("12:00 切到 12:00 档", _slot(12, 0) == "12:00 后", _slot(12, 0))
ok("19:59 还在 12:00 档", _slot(19, 59) == "12:00 后", _slot(19, 59))
ok("20:00 切到 20:00 档", _slot(20, 0) == "20:00 后", _slot(20, 0))
ok("00:30 仍算昨晚 20:00 档", _slot(0, 30) == "20:00 后", _slot(0, 30))

# 20:01 时，19:5x 的条目必须被档位筛掉——这正是「还在上个区间」的成因
_psince, _pslot = RP.slot_start(_N25)
# 造一条「上一档」的：比本轮起点还早 10 分钟（用 N25-3600 不行，
# 一小时前可能还在同一档里，那反而证明不了筛选有效）
_stale = "<rss><channel>" + _mk_item("辣椒", 24, "OLDOLDOL", _psince - 600) + "</channel></rss>"
ok("上一档的条目被筛掉", RP.parse(_stale, since=_psince) == [],
   str(RP.parse(_stale, since=_psince)))
_pending_txt = RP.to_text([], slot=_pslot, pending=True)
ok("没有本轮数据时说「更新中」而不是「暂无菜价」",
   "更新中" in _pending_txt, _pending_txt.replace("\n", " | "))
# 站点把北京时间写成 GMT：按本地解析才对，不能整体偏 8 小时
_lt = _dt24(2026, 12, 7, 16, 14, tzinfo=_TZ24)
_gs = _lt.strftime("%a, %d %b %Y %H:%M:%S GMT")
ok("标着 GMT 的北京时间按本地解析",
   abs(RP._pub(_gs, now=_lt.timestamp() + 60) - _lt.timestamp()) < 2,
   f"{RP._pub(_gs, now=_lt.timestamp() + 60) - _lt.timestamp():+.0f}s")
# 真的按 UTC 写的站：解析出来会在未来，自动当成 UTC 重算
_utc_s = (_lt.astimezone(timezone.utc)).strftime("%a, %d %b %Y %H:%M:%S GMT")
ok("真 UTC 的写法也不会出现未来时间",
   RP._pub(_utc_s, now=_lt.timestamp() + 60) <= _lt.timestamp() + 60,
   f"{RP._pub(_utc_s, now=_lt.timestamp() + 60) - _lt.timestamp():+.0f}s")

_png_pending = RP.render([], slot=_pslot, pending=True)
ok("更新中的卡片也是合法 PNG", _png_pending[:8] == b"\x89PNG\r\n\x1a\n")

_txt25 = RP.to_text(_crops)
ok("文字版带星空码（方便复制）", "星空码" in _txt25 and "GUHKGJBJ" in _txt25, _txt25[:40])
ok("文字版不带阈值（用户说那是无效信息）",
   "大于" not in _txt25 and "等于" not in _txt25, _txt25.replace("\n", " | "))
# pubDate 是「提醒生成时刻」，跟菜价刷新点（每日 12:00 / 20:00 清零）对不上，
# 写出来是错的——宁可不写。
ok("不写更新时间", "更新" not in _txt25 and ":" not in _txt25.splitlines()[0],
   _txt25.splitlines()[0])
ok("标题写「星布谷地今日菜价」",
   _txt25.startswith("星布谷地今日菜价"), _txt25.splitlines()[0])
ok("写清查零口径", "清零" in _txt25, _txt25.splitlines()[-1])
_png25 = RP.render(_crops)
ok("画出的是合法 PNG", _png25[:8] == b"\x89PNG\r\n\x1a\n", str(_png25[:8]))
import struct as _st
_w, _h = _st.unpack(">II", _png25[16:24])
ok("画布尺寸合理", _w == 760 and _h > 200, f"{_w}x{_h}")
ok("字模认得出常用字", __import__("imgcard").has_glyphs("今日菜价 小麦 星空码"))

# 触发：群里 @ 才答；私聊只认管理号；这条指令不进记忆
bot.cfg.put("veg.cache_min", 0)
bot.cfg.put("meme.enabled", False)
bot.fetch_veg_raw = lambda force=False: (FIX, "")
_got25 = []
bot.api_call = lambda action, **kw: (_got25.append((action, kw))
                                     or {"data": {"message_id": "m25"}})

_mid25 = [0]


def _ev25(qq, text25, at=False, mtype="group"):
    # message_id 必须每条不同：handle 里有 is_dup(mid)，同 id 会被当成
    # NapCat 重推直接丢掉——第一次踩这个坑就是「@ 了但什么都没发生」。
    _mid25[0] += 1
    segs = ([{"type": "at", "data": {"qq": SELF}}] if at else []) + \
           [{"type": "text", "data": {"text": text25}}]
    return {"post_type": "message", "message_type": mtype, "group_id": GID,
            "user_id": qq, "self_id": SELF, "message_id": f"m25-{_mid25[0]}",
            "time": time.time(), "sender": {"card": "x"}, "message": segs}

_ctx25 = len(bot.persona.ctx.get(GID, []))
_at25 = len(bot.persona.g(GID).get("at_ts") or [])
_conv25 = len(bot.conv)
_lr25 = len(bot.last_reply)

_got25.clear()
_U25 = "1592375385"
bot.handle(_ev25(_U25, "今日菜价", at=False))
ok("群里没 @ 不触发", not _got25, str(_got25))
ok("新的叫法也认（星布谷地今日菜价）",
   bool(bot.VEG_WORD.match("星布谷地今日菜价")), "没认出来")
ok("老的四个字也还认", bool(bot.VEG_WORD.match("今日菜价")), "没认出来")

bot.handle(_ev25(_U25, "今日菜价", at=True))
ok("群里 @ 触发", bool(_got25) and _got25[0][0] == "send_group_msg",
   str([x[0] for x in _got25]))
if _got25:
    _segs = _got25[0][1]["message"]
    ok("图 + 文两段", [x["type"] for x in _segs] == ["image", "text"],
       str([x["type"] for x in _segs]))
    ok("图是 base64 内联", _segs[0]["data"]["file"].startswith("base64://"))
    ok("文字里有星空码", "星空码" in _segs[1]["data"]["text"])

ok("不进上下文", len(bot.persona.ctx.get(GID, [])) == _ctx25,
   str(len(bot.persona.ctx.get(GID, []))))
ok("不算「被喊」", len(bot.persona.g(GID).get("at_ts") or []) == _at25)
ok("不开关窗口", len(bot.conv) == _conv25, f"{_conv25} → {len(bot.conv)}")
ok("不写回「回过他」的冷却", len(bot.last_reply) == _lr25,
   f"{_lr25} → {len(bot.last_reply)}")

_got25.clear()
bot.handle(_ev25(_U25, "今日菜价", mtype="private"))
ok("私聊非管理号静默", not _got25, str(_got25))
bot.handle(_ev25(ADM16, "今日菜价", mtype="private"))
ok("私聊管理号能查", bool(_got25) and _got25[0][0] == "send_private_msg",
   str([x[0] for x in _got25]))
ok("私聊也发图+文",
   [x["type"] for x in _got25[0][1]["message"]] == ["image", "text"])

# 本轮还没出价：把「这一档」推到未来，任何条目都不该算进来
_orig_slot = RP.slot_start
RP.slot_start = lambda now=None: (time.time() + 3600, "20:00 后")
_got25.clear()
bot.handle(_ev25(_U25, "今日菜价", at=True))
RP.slot_start = _orig_slot
ok("本轮没新价时说「更新中」",
   bool(_got25) and "更新中" in _got25[0][1]["message"][-1]["data"]["text"],
   _got25[0][1]["message"][-1]["data"]["text"][:30] if _got25 else "no send")

print("\n完成")

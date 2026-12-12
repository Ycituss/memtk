# -*- coding: utf-8 -*-
"""1.4.1 会话窗口：一轮对话一个窗口 / 插话判关联 / 主人物定生死

跑法：python tests/test_follow.py

跟前一版（按人绑窗口）的区别就三件事：
  · 窗口按「群」开，不再是「群+人」，所以 A 开的窗 B 能进来；
  · 有窗口时别人说话**不做随机接话**，改为判「跟正在聊的是不是一件事」；
  · 窗口不按 10 分钟过期，谁在主聊、他多久没吭声，才是散场的依据。

不连网、不连库：answer / reply / 模型全换假实现，只看决策。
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
U1 = "111111112"          # 开窗那位
U2 = "222222223"          # 插话的
U3 = "333333334"          # 第三个

d = tempfile.mkdtemp()
cfg = B.Config.load(os.path.join(d, "c.json"))
cfg.put("groups", [GID])
cfg.put("admins", ["100000001"])
cfg.put("record.all", True)
cfg.put("chatter.chance", 1.0)      # 抽签必中，用来验证「有窗口时根本不抽」
cfg.put("chatter.judge", False)
cfg.put("follow.judge", True)
cfg.put("merge.quiet_s", 2.0)
cfg.put("merge.max_wait_s", 6.0)

a = types.SimpleNamespace(self_id=SELF, napcat_api="http://127.0.0.1:1",
                          scope="test", db=":memory:", dry_run=True)
bot = Q.Bot(a, cfg)
bot.persona = Persona(os.path.join(d, "persona.json"), cfg)
bot.profile = None
bot.expression = None
bot.store = None
bot.idx = None
bot.group_name = lambda gid: "测试群"

SENT = []
bot.answer = lambda gid, qq, nick, text, mid="", mode="reply", fed=0.0, \
    wrote_mid=None, ctx_skip=None: (
        SENT.append({"qq": qq, "text": text, "mode": mode}) or True)
bot.reply = lambda gid, text, msg_id=None, quote=True: (
    SENT.append({"qq": "", "text": text, "mode": "raw", "quote": quote}) or "mid-1")

# 假模型：按提示词内容分派，答案可改
CALLS = []
REPLIES = {"join": "不接", "lead": "", "cont": "继续", "follow": "回"}


def fake_chat(msgs, args, temperature=0.0, max_tokens=12):
    c = msgs[0]["content"]
    if "插进来说" in c:
        CALLS.append("join")
        return REPLIES["join"]
    if "主要在跟哪一个人说" in c:
        CALLS.append("lead")
        return REPLIES["lead"]
    if "连着回了" in c:
        CALLS.append("cont")
        return REPLIES["cont"]
    CALLS.append("follow")
    return REPLIES["follow"]


Q.M.chat = fake_chat

_mid = [0]


def ev(qq, segments, t=None):
    _mid[0] += 1
    return {"post_type": "message", "message_type": "group", "group_id": GID,
            "user_id": qq, "self_id": SELF, "message_id": f"m{_mid[0]}",
            "time": t or time.time(), "sender": {"card": f"人{qq[-2:]}"},
            "message": segments}


def txt(s, at=False):
    segs = []
    if at:
        segs.append({"type": "at", "data": {"qq": SELF}})
    segs.append({"type": "text", "data": {"text": s}})
    return segs


def win(members, lead, replied=0, started=None, last_lead=None):
    now = time.time()
    return {"round": 1, "opened_by": lead, "lead": lead, "members": members,
            "replied": replied, "started": started or now, "last": now,
            "last_lead": last_lead or now, "lead_key": None}


def mem(qq, last=None, n=1):
    return {"last": last or time.time(), "n": n, "nick": f"人{qq[-2:]}"}


def ok(name, cond, extra=""):
    print(f"{'✅' if cond else '❌'} {name}{('  ' + extra) if extra else ''}")
    return bool(cond)


def reset():
    SENT.clear()
    CALLS.clear()
    bot.pending.clear()
    bot.conv.clear()
    bot._conv_round.clear()
    bot.last_reply.clear()
    bot.persona.g(GID)["follow_count"] = 0
    bot.persona.g(GID)["chatter_count"] = 0
    bot.persona.g(GID)["last_chatter"] = 0


print("\n══ 1. A 开窗后，窗口按群存在（不是按人） ══")
reset()
t0 = time.time()
bot.handle(ev(U1, txt("这个料又断丝了", at=True), t0))
bot._flush_pending(t0 + 3)
ok("窗口键是群号", GID in bot.conv, str(list(bot.conv)))
w = bot.conv.get(GID) or {}
ok("A 在成员里", U1 in (w.get("members") or {}), str(list(w.get("members") or {})))
ok("A 是主人物", w.get("lead") == U1)

print("\n══ 2. 有窗口时别人说话：不做随机接话，走关联判定 ══")
# chatter.chance 设成了 1.0，如果还走随机接话这条必然直接发出去
REPLIES["join"] = "不接"
SENT.clear()          # 场景 1 的那句回复不算进来
t1 = time.time()
bot.handle(ev(U2, txt("我上个月也遇到过这种问题"), t1))
pend = bot.pending.get((GID, U2))
ok("进了合并槽而不是直接发", pend is not None)
ok("mode 是 join（不是 chatter）", pend and pend["mode"] == "join",
   str(pend and pend["mode"]))
bot._flush_pending(t1 + 3)
ok("判「无关」就不发", not SENT, str(SENT))
ok("问了模型一次关联", CALLS.count("join") == 1, str(CALLS))
ok("U2 没被写进成员", U2 not in ((bot.conv.get(GID) or {}).get("members") or {}))

print("\n══ 3. 判「有关联」：并进同一轮，人数变多 ══")
reset()
t2 = time.time()
bot.handle(ev(U1, txt("含水率是不是又超了", at=True), t2))
bot._flush_pending(t2 + 3)
REPLIES["join"] = "接"
REPLIES["lead"] = ""
SENT.clear()
bot.handle(ev(U2, txt("上批也是，烘了四个钟还是不行"), t2 + 10))
bot._flush_pending(t2 + 13)
ok("接了就发", len(SENT) == 1, str(SENT))
ok("这条的 mode 是 join", SENT and SENT[0]["mode"] == "join")
w = bot.conv.get(GID) or {}
ok("U2 进了成员", U2 in (w.get("members") or {}), str(list(w.get("members") or {})))
ok("回合计到 1 条", w.get("replied") == 1, str(w.get("replied")))
ok("还是同一个窗口（轮次没变）", w.get("round") == 1)

print("\n══ 4. 主人物超时：1 分钟没吭声就散场 ══")
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base), U2: mem(U2, base)}, lead=U1,
                    last_lead=base)
ok("59 秒时还在", bot._conv_get(GID, base + 59) is not None)
ok("61 秒时关了", bot._conv_get(GID, base + 61) is None)
ok("窗口真的被删掉了", GID not in bot.conv)

print("\n══ 5. 主人物一直在说：窗口不按表过期 ══")
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, last_lead=base)
alive = True
for k in range(1, 5):                      # 每 40 秒说一句，一共 160 秒
    at = base + k * 40
    w = bot._conv_get(GID, at)
    if w is None:
        alive = False
        break
    bot._conv_join_member(GID, U1, at, "人12")
ok("聊了 160 秒还没散（盯着人不盯表）", alive)
ok("已经是第 160 秒", bot._conv_get(GID, base + 160) is not None)

print("\n══ 6. 主人物沉默、别人接着说：换人，不散场 ══")
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base), U2: mem(U2, base)}, lead=U1,
                    last_lead=base)
bot._conv_join_member(GID, U2, base + 50, "人23")   # 不是主人物，但还在说
ok("50 秒时还在", bot._conv_get(GID, base + 50) is not None)
w = bot._conv_get(GID, base + 61)
ok("61 秒时没散（有人接上话头）", w is not None)
ok("主人物换成 U2", w and w.get("lead") == U2, str(w and w.get("lead")))
ok("计时跟着 U2 的最后发言走",
   w and abs(float(w["last_lead"]) - (base + 50)) < 0.01,
   str(w and w.get("last_lead")))

print("\n══ 6b. U2 连说十句、开窗那位一句不说 ══")
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base), U2: mem(U2, base)}, lead=U1,
                    last_lead=base)
alive = True
for k in range(1, 11):                    # 每 5 秒一句，一直说到第 50 秒
    at = base + k * 5
    if bot._conv_get(GID, at) is None:
        alive = False
        break
    bot._conv_join_member(GID, U2, at, "人23")
w = bot._conv_get(GID, base + 61)
ok("十句说完窗口还活着", alive and w is not None)
ok("U2 被认成主人物", w and w.get("lead") == U2, str(w and w.get("lead")))
ok("U2 的话数记到 11", (w["members"].get(U2) or {}).get("n") == 11,
   str((w["members"].get(U2) or {}).get("n")))
ok("U2 也沉默 61 秒后才散场", bot._conv_get(GID, base + 50 + 61) is None)

print("\n══ 6c. 主人物沉默超时后，谁开口谁接手（就地换，不等下一次） ══")
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base), U2: mem(U2, base)}, lead=U1,
                    last_lead=base)
bot._conv_join_member(GID, U2, base + 65, "人23")
ok("U2 一开口就是主人物", bot.conv[GID].get("lead") == U2,
   str(bot.conv[GID].get("lead")))
ok("计时落到这次发言", abs(float(bot.conv[GID]["last_lead"]) - (base + 65)) < 0.01)

print("\n══ 6d. 同一个人隔一两分钟接着说：还是同一轮，不关窗重开 ══")
# 真实日志挖出来的坑：本人 @ 完一句，过三分钟再 @ 一句，会被判成「主人物
# 沉默 179 秒」把窗口关掉重开——新窗口 replied 清零、成员清空，观感上同一段
# 话被切成第 2 轮第 3 轮。判断窗口死活的依据里，必须先记上他这条消息。
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, last_lead=base)
bot.conv[GID]["marker"] = "keep"
bot._conv_open(GID, U1, now=base + 179, nick="人12")
w = bot.conv.get(GID) or {}
ok("本人隔 179 秒再说话，窗口没被关掉", w.get("marker") == "keep")
ok("主人物还是同一个人", w.get("lead") == U1, str(w.get("lead")))
ok("计时跟着这次发言走", abs(float(w.get("last_lead") or 0) - (base + 179)) < 0.01,
   str(w.get("last_lead")))

# 窗口里的另一个人隔 200 秒接一句：该换人接着聊，同样不该新开一轮
reset()
bot.conv[GID] = win({U1: mem(U1, base), U2: mem(U2, base)}, lead=U1,
                    last_lead=base)
bot.conv[GID]["marker"] = "keep"
bot._conv_open(GID, U2, now=base + 200, nick="人23")
w = bot.conv.get(GID) or {}
ok("成员隔 200 秒接话，窗口还在", w.get("marker") == "keep")
ok("主导权交给说话的人", w.get("lead") == U2, str(w.get("lead")))

print("\n══ 6e. 窗口外的人隔很久 @：那是另一段，照旧开新窗 ══")
reset()
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, last_lead=base)
bot.conv[GID]["marker"] = "keep"
bot._conv_open(GID, U2, now=base + 200, nick="人23")
w = bot.conv.get(GID) or {}
ok("窗口外的人 @ 进来开新一轮", w.get("marker") != "keep")
ok("新窗口的主人物是他", w.get("lead") == U2, str(w.get("lead")))

print("\n══ 7. 兜底：一轮最长活多久 ══")
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, started=base, last_lead=base)
cfg.put("follow.life_max_min", 2)
ok("1 分钟还在", bot._conv_get(GID, base + 60) is not None)
ok("3 分钟关了", bot._conv_get(GID, base + 180) is None)
cfg.put("follow.life_max_min", 60)

print("\n══ 8. 多人时换主人物：模型说谁就谁，计时重置 ══")
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base), U2: mem(U2, base)}, lead=U1,
                    last_lead=base)
REPLIES["lead"] = U2
bot._conv_lead(GID, bot.conv[GID], base + 30, force=True)
w = bot.conv[GID]
ok("主人物换成 U2", w.get("lead") == U2, str(w.get("lead")))
ok("计时重置到当前", w.get("last_lead") == base + 30, str(w.get("last_lead")))
ok("换人后 61 秒才关（不是从旧时间算）",
   bot._conv_get(GID, base + 30 + 61) is None)

print("\n══ 9. 主人物判不出来：保持原样，不瞎换 ══")
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base), U2: mem(U2, base)}, lead=U1,
                    last_lead=base)
REPLIES["lead"] = "不知道"
bot._conv_lead(GID, bot.conv[GID], base + 5, force=True)
ok("还是 U1", bot.conv[GID].get("lead") == U1)
REPLIES["lead"] = "999999999"      # 不在名单里的号码
bot._conv_lead(GID, bot.conv[GID], base + 6, force=True)
ok("名单外的号码不采纳", bot.conv[GID].get("lead") == U1)

print("\n══ 9b. 模型判出已经沉默的人：不采纳 ══")
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base - 100), U2: mem(U2, base, n=3)},
                    lead=U2, last_lead=base)
REPLIES["lead"] = U1           # 模型点了那个沉默 100 秒的（历史里他话最多）
bot._conv_lead(GID, bot.conv[GID], base + 1, force=True)
ok("还停在 U2（沉默的人当不了主人物）",
   bot.conv[GID].get("lead") == U2, str(bot.conv[GID].get("lead")))

print("\n══ 10. 插话关掉：别人一律让路（也不抽签） ══")
reset()
cfg.put("follow.join", False)
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, last_lead=base)
bot.handle(ev(U2, txt("我也来说一句这个料的事"), base + 1))
ok("没进合并槽", not bot.pending, str(bot.pending))
ok("没发", not SENT, str(SENT))
ok("没问模型", not CALLS, str(CALLS))
cfg.put("follow.join", True)

print("\n══ 11. 窗口内成员说话：走 follow，不重新判关联 ══")
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, last_lead=base)
REPLIES["follow"] = "回"
bot.handle(ev(U1, txt("那批料的报告我找一下"), base + 5))
pend = bot.pending.get((GID, U1))
ok("mode 是 follow", pend and pend["mode"] == "follow", str(pend and pend["mode"]))
bot._flush_pending(base + 8)
ok("发了", len(SENT) == 1, str(SENT))
ok("没走关联判定", CALLS.count("join") == 0, str(CALLS))

print("\n══ 12. 没窗口时才走随机接话 ══")
reset()
base = time.time()
bot.handle(ev(U3, txt("今天天气还不错啊各位"), base))
ok("没窗口 → 进了合并槽", (GID, U3) in bot.pending)
ok("mode 是 chatter", bot.pending[(GID, U3)]["mode"] == "chatter")

print("\n══ 13. 窗口成员不被插话者的静默等待挡住 ══")
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, last_lead=base)
# B 的插话还在待判，A（主人物）接着说
bot.pending[(GID, U2)] = {"gid": GID, "qq": U2, "nick": "人23", "texts": ["插一句"],
                          "tss": [base], "first_ts": base, "last_ts": base,
                          "mode": "join", "reply_id": "", "wrote_mid": None,
                          "deadline": base + 2}
bot.handle(ev(U1, txt("我这边先看下报告"), base + 1))
ok("A 没被 hold 掉，进了自己的槽", (GID, U1) in bot.pending, str(bot.pending))
ok("A 这条是 follow", bot.pending[(GID, U1)]["mode"] == "follow")
# 反过来：不是窗口成员的人在 B 待判时说话，仍然要让路
bot.handle(ev(U3, txt("我也凑一句这个料的事"), base + 1.2))
ok("局外人 C 还是要等", (GID, U3) not in bot.pending, str(bot.pending))

print("\n══ 14. 早就散了的窗口，新 @ 不会续用它 ══")
# 窗口没人说话时不会主动清理，可以在 dict 里躺一整晚。新 @ 如果直接读
# self.conv 就当成交接上了，带着上一轮的 replied / started / 老成员继续跑，
# 下一条消息就撞 life_max_min —— 现场是「@ 完刚聊一句就散场」。
reset()
old = time.time() - 90 * 60
bot.conv[GID] = win({U1: mem(U1, old + 120)}, lead=U1, replied=9,
                    started=old, last_lead=old + 120)
bot._conv_open(GID, U2, time.time(), nick="人23")
w = bot.conv.get(GID) or {}
ok("换成了新一轮", w.get("round") == 1 and w.get("opened_by") == U2, str(w.get("round")))
ok("计数从 0 开始（不背上一轮的账）", w.get("replied") == 0, str(w.get("replied")))
ok("老成员没跟过来", list(w.get("members") or {}) == [U2], str(list(w.get("members") or {})))
ok("started 是现在", abs(float(w.get("started") or 0) - time.time()) < 5)
ok("紧接着能接着聊（不会被兜底时长当场关掉）", bot._conv_get(GID) is not None)

print("\n══ 15. 被 @ 时先判关联：接得上就并进这一轮 ══")
# 原来 @ 一律并入或一律另开：一律并会让 A 的话头被 B 一句无关的 @ 顶掉，
# 一律另开则是同一件事两个人轮流 @，一晚上开出七八段。
reset()
base = time.time()
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, last_lead=base, replied=5)
bot.conv[GID]["marker"] = "keep"
REPLIES["join"] = "接"
bot._conv_open(GID, U2, now=base + 5, nick="人23",
               text="那这个料是不是也断丝", at_me=True)
w = bot.conv.get(GID) or {}
ok("窗口还是原来那个", w.get("marker") == "keep")
ok("U2 成了这一轮的人", U2 in (w.get("members") or {}),
   str(list(w.get("members") or {})))
ok("确实问了模型", "join" in CALLS, str(CALLS))

print("\n══ 15b. 接不上：关掉这段，另开一段 ══")
reset()
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, last_lead=base, replied=6)
bot.conv[GID]["marker"] = "keep"
REPLIES["join"] = "不接"
bot._conv_open(GID, U2, now=base + 5, nick="人23",
               text="今晚吃什么", at_me=True)
w = bot.conv.get(GID) or {}
ok("换成了新窗口", w.get("marker") != "keep")
ok("新一段的主人物是 @ 的人", w.get("lead") == U2, str(w.get("lead")))
ok("老成员没跟过来", list(w.get("members") or {}) == [U2],
   str(list(w.get("members") or {})))

print("\n══ 15c. 模型判不出来：话已经回了，保守并进去 ══")
reset()
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, last_lead=base, replied=7)
bot.conv[GID]["marker"] = "keep"
Q.M.chat = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("超时"))
bot._conv_open(GID, U2, now=base + 5, nick="人23", text="嗯", at_me=True)
w = bot.conv.get(GID) or {}
ok("窗口保住了（不因为一次超时把对话切断）", w.get("marker") == "keep")
Q.M.chat = fake_chat

print("\n══ 15d. 窗口里已有的成员再 @：不问关联，直接续 ══")
reset()
bot.conv[GID] = win({U1: mem(U1, base), U2: mem(U2, base)}, lead=U1,
                    last_lead=base, replied=8)
bot.conv[GID]["marker"] = "keep"
bot._conv_open(GID, U2, now=base + 5, nick="人23", text="接着刚才那事", at_me=True)
w = bot.conv.get(GID) or {}
ok("没多问一次模型", "join" not in CALLS, str(CALLS))
ok("窗口还是原来那个", w.get("marker") == "keep")

print("\n══ 15e. 只聊了两三句的短对话：不判关联，直接并进去 ══")
# 门槛默认 5：短对话没什么好维护的，为「不被打断」花一次调用不划算。
reset()
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, last_lead=base, replied=2)
bot.conv[GID]["marker"] = "keep"
REPLIES["join"] = "不接"          # 就算模型会说「不接」，这一步都不该问
bot._conv_open(GID, U2, now=base + 5, nick="人23", text="今晚吃什么", at_me=True)
w = bot.conv.get(GID) or {}
ok("没问模型", "join" not in CALLS, str(CALLS))
ok("直接并进来了", w.get("marker") == "keep" and U2 in (w.get("members") or {}),
   str(list(w.get("members") or {})))

print("\n══ 15f. 门槛可调：#设置 判关联 0 = 每次 @ 都判 ══")
reset()
cfg.put("follow.join_min_reply", 0)
bot.conv[GID] = win({U1: mem(U1, base)}, lead=U1, last_lead=base, replied=0)
bot.conv[GID]["marker"] = "keep"
REPLIES["join"] = "接"
bot._conv_open(GID, U2, now=base + 5, nick="人23", text="插一句", at_me=True)
ok("门槛 0 时短对话也判", "join" in CALLS, str(CALLS))
cfg.put("follow.join_min_reply", 5)

print("\n══ 16. 冒泡开窗：第一条接话的人当主人物 ══")
# 冒泡是主动开口，原来不建窗口，别人接话只能走 8% 抽签——说了句自言自语。
# 现在冒泡成功后开一个「等人来」的窗：lead 空、members 空，
# 用 follow.idle_window_s 单独计时；第一条真人接话时把他扶正，
# 之后完全走普通窗口规则。
cfg.put("follow.idle_window_s", 1800)

reset()
bot._conv_open(GID, SELF, now=base, from_idle=True)
w = bot._conv_get(GID, base) or {}
ok("冒泡开了窗", bool(w))
ok("成员为空（机器人不算成员）", not (w.get("members") or {}), str(list(w.get("members") or {})))
ok("主人物留空等第一条", w.get("lead") == "", repr(w.get("lead")))
ok("等待态标记在", bool(w.get("await_first")))
ok("开窗那句不计 replied", int(w.get("replied") or 0) == 0)

# 等待态下，普通 lead_idle_s 不该把窗口判死（lead 空、last_lead=0）
cfg.put("follow.lead_idle_s", 10)
w = bot._conv_get(GID, base + 600)
ok("等 10 分钟窗口还在（不走 lead_idle）", bool(w))
cfg.put("follow.lead_idle_s", 60)

# 第一条接话的人：不带 @ 也得进窗口
w = bot._conv_get(GID, base + 601, speaker=U1)
ok("接话时窗口没被判死", bool(w))
bot._conv_join_member(GID, U1, base + 601, nick="人12")
w = bot.conv[GID]
ok("第一条接话的人成为主人物", w.get("lead") == U1, repr(w.get("lead")))
ok("等待态清掉了", not w.get("await_first"))
ok("只有他是成员", list(w.get("members") or {}) == [U1], str(list(w.get("members") or {})))
ok("replied 仍是 0（冒泡不算回应）", int(w.get("replied") or 0) == 0)

# 后续接话规则不变：第二人进来不抢主人物，replied 照常加
bot._conv_open(GID, U2, now=base + 610, counted=True, nick="人23")
w = bot.conv[GID]
ok("第二人没抢主人物", w.get("lead") == U1, repr(w.get("lead")))
ok("第二人进了成员表", U2 in (w.get("members") or {}))
ok("replied 正常计 1", int(w.get("replied") or 0) == 1, str(w.get("replied")))

print("\n══ 17. 冒泡窗口超时 ══")
reset()
cfg.put("follow.idle_window_s", 120)
bot._conv_open(GID, SELF, now=base, from_idle=True)
ok("刚开时在", bool(bot._conv_get(GID, base + 60)))
w = bot._conv_get(GID, base + 121)
ok("超过专属时长就关", w is None)
cfg.put("follow.idle_window_s", 0)

print("\n══ 18. idle_window_s = 0 时冒泡不开窗（退回旧行为）══")
reset()
cfg.put("follow.idle_window_s", 0)
bot.persona.push_ctx(GID, "人12", "有人说过话", base - 20 * 60, "human")
bot._last_idle_check = 0
bot.persona.in_quiet_hours = lambda t: False
bot.persona.chatter_allowed = lambda g, t: (True, "")
bot.answer = lambda *a, **k: True
cfg.put("chatter.idle_minutes", 15)
cfg.put("chatter.enabled", True)
bot.maybe_idle()
ok("0 时冒泡后没有窗口", bot.conv.get(GID) is None)
cfg.put("follow.idle_window_s", 1800)
cfg.put("chatter.idle_minutes", 0)

print("\n══ 19. 插话也开窗，且失效参数走 chatwin 组（1.19.2）══")
reset()
cfg.put("chatter.judge", False)
t0 = time.time()
# 直接派发一个 chatter 意图：answer 已被 mock 成必成功
bot._dispatch({"gid": GID, "qq": U3, "nick": "人03",
               "texts": ["这句话挺有意思"], "tss": [t0],
               "mode": "chatter", "reply_id": ""})
w = bot.conv.get(GID)
ok("插话发成功后开了窗", w is not None)
ok("窗口带 chatter 标记", w and w.get("kind") == "chatter", str(w and w.get("kind")))
ok("插话者成了主人物", w and w.get("lead") == U3, str(w and w.get("lead")))
ok("机器人自己接的不算连回", w and int(w.get("replied") or 0) == 0)

# 短失效：chatwin.lead_idle_s 默认 30（follow 60 的一半）
ok("29 秒时插话窗还在", bot._conv_get(GID, t0 + 29) is not None)
w31 = bot._conv_get(GID, t0 + 31)
ok("31 秒时插话窗关了（30s 生效）", w31 is None)

# 被 @ 开的窗仍是 follow 组 60s，不受影响
reset()
bot._conv_open(GID, U1, now=t0, nick="人12", at_me=True)
ok("被 @ 窗在 31 秒还在（未被缩短）", bot._conv_get(GID, t0 + 31) is not None)
ok("被 @ 窗在 59 秒还在", bot._conv_get(GID, t0 + 59) is not None)
ok("被 @ 窗 61 秒才关", bot._conv_get(GID, t0 + 61) is None)

# 连回上限：插话窗 5 条，被 @ 窗 10 条
reset()
bot._conv_open(GID, U3, now=t0, nick="人03", from_chatter=True)
ok("插话窗 max_reply 读到 5", int(bot._win_cfg(bot.conv[GID], "max_reply", 10)) == 5)
reset()
bot._conv_open(GID, U1, now=t0, nick="人12", at_me=True)
ok("被 @ 窗 max_reply 读到 10", int(bot._win_cfg(bot.conv[GID], "max_reply", 10)) == 10)

# 自定义 chatwin 值能覆盖
reset()
cfg.put("chatwin.lead_idle_s", 12)
bot._conv_open(GID, U3, now=t0, nick="人03", from_chatter=True)
ok("12 秒时还在（自定义值）", bot._conv_get(GID, t0 + 11) is not None)
ok("13 秒时关了（自定义值）", bot._conv_get(GID, t0 + 13) is None)
cfg.put("chatwin.lead_idle_s", 30)

# 真人接话后：插话窗摘标记，切回正常 follow 规则
reset()
bot._conv_open(GID, U3, now=t0, nick="人03", from_chatter=True)
ok("刚开是插话窗", bot.conv[GID].get("kind") == "chatter")
bot._conv_open(GID, U1, now=t0, counted=True, nick="人12")
ok("有人接话后标记摘掉", "kind" not in bot.conv[GID], str(bot.conv[GID].get("kind")))
ok("接话后按 60s 算（不是 30s）", bot._conv_get(GID, t0 + 40) is not None)
ok("接话后 61s 才关", bot._conv_get(GID, t0 + 61) is None)

print("\n完成")

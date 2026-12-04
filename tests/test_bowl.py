# -*- coding: utf-8 -*-
"""1.5.1 白饭数值与偷吃台词

跑法：python tests/test_bowl.py

五件事：
  · 白饭上限 40；低于 28 碗、没人投喂时，隔 40 分钟~2 小时自己加 3~8 碗，
    最多补到 28 碗（剩下 12 碗只能靠人喂）；
  · 分量带偏置：碗越少越容易偷到多的；夜里（默认 0-10 点）不偷吃，
    自然消耗也从 3 小时一碗改成 5 小时一碗；
  · 投喂：#投喂 10 碗，聊天里顺口提到 3 碗；喂完把「下一顿」往后推；
  · 偷吃之后按 0.3 概率嘟囔一句，台词从 25 条池子里随机抽（避开最近用过的）；
  · 只听群 / 免打扰 / 正在聊 / 有人在连发这四种情况一律不出声。
"""
import os
import sys
import tempfile
import time
import types
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QQ_TZ_OFFSET", "8")

import bot_config as B
import qq_chat as Q
from persona import Persona, TZ

GID = "751244359"
SELF = "999999999"

d = tempfile.mkdtemp()
cfg = B.Config.load(os.path.join(d, "c.json"))
cfg.put("groups", [GID])
cfg.put("record.all", False)
# 免打扰关掉，不然测试跑在凌晨时会莫名其妙不出声
cfg.put("chatter.idle_quiet_from", 0)
cfg.put("chatter.idle_quiet_to", 0)

a = types.SimpleNamespace(self_id=SELF, napcat_api="http://127.0.0.1:1",
                          scope="test", db=":memory:", dry_run=True)
bot = Q.Bot(a, cfg)
bot.persona = Persona(os.path.join(d, "persona.json"), cfg)
bot.profile = None
bot.expression = None
bot.store = None
bot.idx = None


def ok(name, cond, extra=""):
    print(f"{'✅' if cond else '❌'} {name}{('  ' + extra) if extra else ''}")
    return bool(cond)


def at(hour, minute=0, day=0):
    """今天（或 +day 天）的某个钟点，本地时区。"""
    n = datetime.now(TZ)
    return datetime(n.year, n.month, n.day, hour, minute,
                    tzinfo=TZ).timestamp() + day * 86400


def st(bowl, settled=None, snack_at=None):
    """造一份状态，顺手清掉待播报队列。"""
    g = bot.persona.g(GID)
    g["bowl"] = float(bowl)
    g["settled_at"] = settled if settled is not None else time.time()
    g["snack_at"] = 0.0 if snack_at is None else snack_at
    g["last_feed_at"] = 0.0
    bot.persona.pending_snacks.clear()
    return g


print("\n══ 1. 饿着又没人喂：到点自己加 3~8 碗 ══")
now = at(14)
g = st(5, settled=now, snack_at=now - 1)
bot.persona.settle(GID, now)
ok("加了饭", g["bowl"] > 5, f'{g["bowl"]:g} 碗')
ok("加的量在 3~8 碗之间", 8 <= g["bowl"] <= 13, f'{g["bowl"]:g} 碗')
ok("记进待播报队列", len(bot.persona.pending_snacks) == 1,
   str(bot.persona.pending_snacks))
nxt = g["snack_at"] - now
ok("下一顿排在 40 分钟~2 小时后", 2400 <= nxt <= 7200, f"{nxt / 60:.0f} 分钟")

print("\n══ 2. 刚掉到阈值以下：先排表，不立刻吃 ══")
now = at(14)
g = st(27, settled=now, snack_at=0)
bot.persona.settle(GID, now)
ok("没立刻加饭", g["bowl"] == 27, f'{g["bowl"]:g} 碗')
nxt = g["snack_at"] - now
ok("排了 40 分钟~2 小时后的第一顿", 2400 <= nxt <= 7200, f"{nxt / 60:.0f} 分钟")

print("\n══ 3. 饭够吃就不惦记（计时清零） ══")
now = at(14)
g = st(35, settled=now, snack_at=now - 1)
bot.persona.settle(GID, now)
ok("没加饭", g["bowl"] == 35, f'{g["bowl"]:g} 碗')
ok("计时清零，等真掉下来再重新算", g["snack_at"] == 0.0, str(g["snack_at"]))

print("\n══ 4. 偷吃最多补到 28 碗，不会吃满 ══")
for i in range(5):                       # 随机成分，多跑几次确认上限
    now = at(14)
    g = st(27, settled=now, snack_at=now - 1)
    bot.persona.settle(GID, now)
    if g["bowl"] != 28:
        break
ok("27 碗偷吃后停在 28 碗", g["bowl"] == 28, f'{g["bowl"]:g} 碗')

print("\n══ 5. 分量偏置：碗越少越容易偷到多的 ══")
lo_avg = sum(bot.persona._snack_amount(1, 28, 3, 8) for _ in range(400)) / 400
hi_avg = sum(bot.persona._snack_amount(26, 28, 3, 8) for _ in range(400)) / 400
ok("空碗时平均吃得多", lo_avg > hi_avg + 1.0, f"{lo_avg:.2f} vs {hi_avg:.2f}")
ok("空碗时平均 ≥ 6 碗", lo_avg >= 6.0, f"{lo_avg:.2f}")
ok("快饱时平均 < 5 碗", hi_avg < 5.0, f"{hi_avg:.2f}")
# 每个碗数只抽一次会漏掉尾巴：快饱时众数贴着 3，抽到 8 的概率本来就极低，
# 断言写成「所有碗数各抽一次都得覆盖 3~8」会随机闪红。改成空碗附近多抽几次。
vals = set()
for i in range(6):
    for _ in range(200):
        vals.add(bot.persona._snack_amount(i, 28, 3, 8))
ok("空碗附近整个区间都能抽到", vals == set(range(3, 9)), str(sorted(vals)))

print("\n══ 6. 夜里不偷吃；到点的那顿重排到 10 点之后 ══")
for hour in (1, 5, 9):
    now = at(hour)
    g = st(5, settled=now, snack_at=now - 1)
    bot.persona.settle(GID, now)
    ok(f"{hour} 点不加饭", g["bowl"] == 5, f'{g["bowl"]:g} 碗')
    # 昨天排的那顿到点了也不许冻着等闸门——否则 10 点一开就当场扑上来
    gap = (g["snack_at"] - at(10)) / 60
    ok(f"{hour} 点到点后重排到 10 点之后", g["snack_at"] > at(10), str(g["snack_at"]))
    ok(f"{hour} 点排的是 10 点 + 随机 40~120 分钟",
       40 <= gap <= 120, f"{gap:.0f} 分钟")
now = at(10)
g = st(5, settled=now, snack_at=now - 1)
bot.persona.settle(GID, now)
ok("10 点整不再当场吃", g["bowl"] == 5, f'{g["bowl"]:g} 碗')
ok("10 点整重新排表", 40 <= (g["snack_at"] - now) / 60 <= 120,
   f'{(g["snack_at"] - now) / 60:.0f} 分钟后')
g = st(5, settled=now, snack_at=now + 600)
bot.persona.settle(GID, now + 601)
ok("排到 10 点后的那一刻，照常吃", g["bowl"] > 5, f'{g["bowl"]:g} 碗')
ok("吃完再排下一顿", g["snack_at"] > now + 601, str(g["snack_at"]))
# 停机跨夜：下午才开机，发现计时早过了，也不能一睁眼就吃
g = st(5, settled=at(10), snack_at=at(1))
bot.persona.settle(GID, at(11))
ok("停机跨夜不在 11 点当场吃", g["bowl"] == 5, f'{g["bowl"]:g} 碗')
ok("停机跨夜也重新排表", 40 <= (g["snack_at"] - at(11)) / 60 <= 120,
   f'{(g["snack_at"] - at(11)) / 60:.0f} 分钟后')

print("\n══ 7. 白天 3 小时掉一碗，夜里 5 小时掉一碗 ══")
g = st(16, settled=at(12), snack_at=0)
bot.persona.settle(GID, at(21))
ok("12 点到 21 点掉 3 碗", g["bowl"] == 13, f'{g["bowl"]:g} 碗')
g = st(16, settled=at(22), snack_at=0)
bot.persona.settle(GID, at(8, day=1))
ok("22 点到次日 8 点只掉 2 碗（5 小时一碗）", g["bowl"] == 14, f'{g["bowl"]:g} 碗')

print("\n══ 8. 投喂：#投喂 10 碗，随口提到 3 碗 ══")
now = at(14)
g = st(5, settled=now, snack_at=now - 1)
bot.detect_feed(GID, "100000001", "老张", "#投喂", now)
ok("#投喂 加 10 碗", g["bowl"] == 15, f'{g["bowl"]:g} 碗')
now2 = now + 120
g["settled_at"] = now2
bot.detect_feed(GID, "100000001", "老张", "给你投喂了", now2)
ok("随口提到加 3 碗", g["bowl"] == 18, f'{g["bowl"]:g} 碗')
g["bowl"] = 38.0
bot.detect_feed(GID, "100000002", "老李", "#投喂", now2 + 120)
ok("封顶 40 碗", g["bowl"] == 40, f'{g["bowl"]:g} 碗')

print("\n══ 9. 有人投喂：下一顿往后推 ══")
now = at(14)
g = st(5, settled=now, snack_at=now - 1)
bot.persona.feed(GID, 3, qq="100000003", now=now)
ok("投喂加上去了", g["bowl"] >= 8, f'{g["bowl"]:g} 碗')
ok("记下最近投喂时刻", g["last_feed_at"] == now, str(g["last_feed_at"]))
nxt = g["snack_at"] - now
ok("下一顿重新排到 40 分钟~2 小时后", 2400 <= nxt <= 7200, f"{nxt / 60:.0f} 分钟")
ok("投喂那一刻没顺手偷吃", not bot.persona.pending_snacks,
   str(bot.persona.pending_snacks))

print("\n══ 10. 偷吃之后：按概率在群里嘟囔一句 ══")
SENT = []
REAL_SAY = bot.say_snack          # 第 12 组要换回来，验真实发信路径
bot.say_snack = lambda gid, amount: (SENT.append({"gid": gid, "fed": amount,
                                                  "mode": "sneak"}) or True)
bot.answer = lambda gid, qq, nick, text, mid="", mode="reply", fed=0.0, \
    wrote_mid=None, ctx_skip=None: (SENT.append({"gid": gid, "mode": mode,
                                                 "fed": fed}) or True)
cfg.put("persona.snack_enabled", False)     # 关掉自动加饭，只看播报这一层
bot.conv.clear()
bot.pending.clear()
now = time.time()
bot.persona.g(GID)["snack_talk_at"] = 0.0
cfg.put("persona.snack_talk_chance", 1.0)
bot.persona.pending_snacks.append((GID, 5.0, now))
bot.maybe_snack()
ok("概率 100% 时说话了", len(SENT) == 1, str(SENT))
ok("走的是偷吃这条路", SENT and SENT[0]["mode"] == "sneak", str(SENT))
ok("带着这次吃掉的碗数（那一轮不扣饭）", SENT and SENT[0]["fed"] == 5.0, str(SENT))

SENT.clear()
bot.persona.pending_snacks.append((GID, 5.0, now))
bot.maybe_snack()
ok("20 分钟内不重复嘟囔", not SENT, str(SENT))

print("\n══ 11. 台词池：两套按性格档走、抽哪条都不重样、句句像人说的 ══")
# 台词分成两套：乖巧档（默认）和傲娇档。抽哪套看 persona.style，
# 用错套是最刺眼的地方——群里要乖乖的，唯独自言自语还是嘴硬腔。
ok("两套池子都有十几条",
   all(len(pool) >= 15 for pool in Q.SNACK_POOLS.values()),
   str({k: len(v) for k, v in Q.SNACK_POOLS.items()}))
ok("默认档抽的是乖巧那套", bot.snack_pool() is Q.CUTE_SNACK_LINES,
   bot.cfg.get("persona.style"))
bot.cfg.put("persona.style", "tsundere")
ok("切到傲娇档就抽嘴硬那套", bot.snack_pool() is Q.SNEAK_LINES)
bot.cfg.put("persona.style", "cute")
for _name, _pool in Q.SNACK_POOLS.items():
    ok(f"{_name} 池子里没有重复句", len(set(_pool)) == len(_pool))
    ok(f"{_name} 池子每句都看得出在吃东西",
       not [x for x in _pool if not any(a in x for a in Q.SNEAK_ANCHORS)],
       str([x for x in _pool if not any(a in x for a in Q.SNEAK_ANCHORS)]))
    ok(f"{_name} 池子没有小作文", not [x for x in _pool if len(x) > 20],
       str([x for x in _pool if len(x) > 20]))
bot._sneak_recent.clear()
picked = [bot.pick_sneak_line() for _ in range(12)]
ok("前 6 次互不相同", len(set(picked[:6])) == 6, str(len(set(picked[:6]))))
ok("任何一句和之后 6 句都不撞",
   all(picked[i] not in picked[i + 1:i + 7] for i in range(len(picked))))
ok("抽出来的都在当前那套池子里", all(x in bot.snack_pool() for x in picked))
ok("没有一句报碗数", all(not any(c.isdigit() for c in x) for x in picked))
# 每句都得自带饭/碗/锅/嘴这类看得见的东西，不然不知道白饭玩法的人只看到
# 群里突然冒一句没头没脑的心虚话，看不出他在偷嘴。
dry = [x for x in Q.SNEAK_LINES if not any(a in x for a in Q.SNEAK_ANCHORS)]
ok("傲娇池每句都能让陌生人看出在吃东西", not dry, str(dry))
long = [x for x in Q.SNEAK_LINES if len(x) > 20]
ok("傲娇池没有一句长得像小作文", not long, str(long))
harsh = ("咋了", "别翻了", "认", "还吃", "算偷")
ok("乖巧池不出现傲娇腔的硬话",
   not [x for x in Q.CUTE_SNACK_LINES if any(h in x for h in harsh)],
   str([x for x in Q.CUTE_SNACK_LINES if any(h in x for h in harsh)]))
# 每条都写成「我偷吃了白饭」的完整声明就是 AI 味：句式齐、都在交代。真人
# 被抓现行更多是半句、硬撑、边吃边说，所以要求有一定比例的括号动作句。
acts = [x for x in Q.SNEAK_LINES if x.startswith("（")]
ok("有一部分是边吃边说的括号动作", len(acts) >= 5, f"{len(acts)} 条")
starts = [x for x in Q.SNEAK_LINES if x.startswith("我")]
ok("不是每条都用「我」开头", len(starts) <= len(Q.SNEAK_LINES) // 3,
   f"{len(starts)}/{len(Q.SNEAK_LINES)} 条")

print("\n══ 12. 默认直发池子里的话，不走模型 ══")
calls = []
Q.M.chat = lambda *args, **kw: (calls.append(1), "模型编的")[1]
cfg.put("persona.snack_talk_llm", False)
sent_lines = []
bot.say_snack = REAL_SAY          # 恢复真实实现：走 pick_sneak_line + reply
bot.reply = lambda gid, text, msg_id=None, quote=True: (
    sent_lines.append(text) or "mid-1")
bot.safe_record = lambda *a, **k: True
bot.persona.g(GID)["snack_talk_at"] = 0.0
cfg.put("persona.snack_talk_chance", 1.0)
bot.persona.pending_snacks.append((GID, 4.0, now))
bot.maybe_snack()
ok("发出去了", len(sent_lines) == 1, str(sent_lines))
ok("发的是当前那套池子里的原话", sent_lines and sent_lines[0] in bot.snack_pool(),
   str(sent_lines))
ok("没调模型", not calls, str(len(calls)))

sent_lines.clear()
calls.clear()
cfg.put("persona.snack_talk_llm", True)
bot.persona.g(GID)["snack_talk_at"] = 0.0
bot.persona.pending_snacks.append((GID, 4.0, now))
bot.maybe_snack()
ok("开了「偷吃台词」走的是生成路径", SENT and SENT[-1]["mode"] == "sneak"
   and SENT[-1]["fed"] == 4.0, str(SENT[-1] if SENT else None))
cfg.put("persona.snack_talk_llm", False)

print("\n══ 13. 四种情况一律不出声 ══")
SENT.clear()
bot.persona.g(GID)["snack_talk_at"] = 0.0
bot.persona.pending_snacks.append((GID, 5.0, now))
bot.conv[GID] = {"round": 1, "opened_by": "111111112", "lead": "111111112",
                 "members": {"111111112": {"last": now, "n": 1, "nick": "人12"}},
                 "replied": 0, "started": now, "last": now,
                 "last_lead": now, "lead_key": None}
bot.maybe_snack()
ok("正在跟人聊：不出声", not SENT)
bot.conv.clear()

bot.persona.g(GID)["snack_talk_at"] = 0.0
bot.persona.pending_snacks.append((GID, 5.0, now))
bot.pending[(GID, "111111112")] = {"gid": GID, "qq": "111111112", "nick": "人12",
                                   "texts": ["说一句"], "tss": [now],
                                   "first_ts": now, "last_ts": now,
                                   "mode": "reply", "reply_id": "",
                                   "wrote_mid": None, "deadline": now + 2}
bot.maybe_snack()
ok("有人在连发：不出声", not SENT)
bot.pending.clear()

cfg.put("persona.snack_talk_chance", 0.0)
bot.persona.g(GID)["snack_talk_at"] = 0.0
bot.persona.pending_snacks.append((GID, 5.0, now))
bot.maybe_snack()
ok("概率 0：不出声", not SENT)
cfg.put("persona.snack_talk_chance", 1.0)

cfg.put("groups", [])
cfg.put("listen_only", [GID])
bot.persona.g(GID)["snack_talk_at"] = 0.0
bot.persona.pending_snacks.append((GID, 5.0, now))
bot.maybe_snack()
ok("只听群：一个字都不说", not SENT)
cfg.put("groups", [GID])
cfg.put("listen_only", [])

print("\n══ 14. 群里半天没人说话也能自愈（不靠消息触发） ══")
cfg.put("persona.snack_enabled", True)
g = st(4, settled=time.time() - 300, snack_at=time.time() - 1)
snack_at_before = g["snack_at"]
bot._last_snack_check = 0.0
bot.maybe_snack()
ok("巡检把沉默的群也推了一遍", g["bowl"] > 4, f'{g["bowl"]:g} 碗')
ok("时间确实往前走了", g["snack_at"] > snack_at_before)

print("\n完成")

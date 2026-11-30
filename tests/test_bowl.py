# -*- coding: utf-8 -*-
"""1.5.0 白饭自愈与昼夜节奏

跑法：python tests/test_bowl.py

四件事：
  · 少于 10 碗、没人投喂时，隔 1~3 小时自己加 1~3 碗，最多补到 10 碗；
  · 夜里（默认 0-10 点）不偷吃，自然消耗也从 3 小时一碗改成 5 小时一碗；
  · 有人投喂就把「下一顿」往后推，不会刚喂完还去偷吃；
  · 偷吃之后按概率在群里嘟囔一句，但只听群 / 免打扰 / 正在聊 / 有人在连发
    这四种情况一律不出声。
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


print("\n══ 1. 饿着又没人喂：到点自己加 1~3 碗 ══")
now = at(14)
g = st(5, settled=now, snack_at=now - 1)
bot.persona.settle(GID, now)
ok("加了饭", g["bowl"] > 5, f'{g["bowl"]:g} 碗')
ok("加的量在 1~3 碗之间", 6 <= g["bowl"] <= 8, f'{g["bowl"]:g} 碗')
ok("记进待播报队列", len(bot.persona.pending_snacks) == 1,
   str(bot.persona.pending_snacks))
nxt = g["snack_at"] - now
ok("下一顿排在 1~3 小时后", 3600 <= nxt <= 10800, f"{nxt / 60:.0f} 分钟")

print("\n══ 2. 刚掉到阈值以下：先排表，不立刻吃 ══")
now = at(14)
g = st(9, settled=now, snack_at=0)
bot.persona.settle(GID, now)
ok("没立刻加饭", g["bowl"] == 9, f'{g["bowl"]:g} 碗')
nxt = g["snack_at"] - now
ok("排了 1~3 小时后的第一顿", 3600 <= nxt <= 10800, f"{nxt / 60:.0f} 分钟")

print("\n══ 3. 饭够吃就不惦记（计时清零） ══")
now = at(14)
g = st(12, settled=now, snack_at=now - 1)
bot.persona.settle(GID, now)
ok("没加饭", g["bowl"] == 12, f'{g["bowl"]:g} 碗')
ok("计时清零，等真掉下来再重新算", g["snack_at"] == 0.0, str(g["snack_at"]))

print("\n══ 4. 偷吃最多补到 10 碗，不会吃满 ══")
for i in range(5):                       # 随机成分，多跑几次确认上限
    now = at(14)
    g = st(9, settled=now, snack_at=now - 1)
    bot.persona.settle(GID, now)
    if g["bowl"] != 10:
        break
ok("9 碗偷吃后停在 10 碗", g["bowl"] == 10, f'{g["bowl"]:g} 碗')

print("\n══ 5. 夜里不偷吃（0-10 点） ══")
for hour in (1, 5, 9):
    now = at(hour)
    g = st(5, settled=now, snack_at=now - 1)
    bot.persona.settle(GID, now)
    ok(f"{hour} 点不加饭", g["bowl"] == 5, f'{g["bowl"]:g} 碗')
    ok(f"{hour} 点也不推进计时", g["snack_at"] == now - 1, str(g["snack_at"]))
now = at(10)
g = st(5, settled=now, snack_at=now - 1)
bot.persona.settle(GID, now)
ok("10 点一到就吃了", g["bowl"] > 5, f'{g["bowl"]:g} 碗')

print("\n══ 6. 白天 3 小时掉一碗，夜里 5 小时掉一碗 ══")
g = st(16, settled=at(12), snack_at=0)
bot.persona.settle(GID, at(21))
ok("12 点到 21 点掉 3 碗", g["bowl"] == 13, f'{g["bowl"]:g} 碗')
g = st(16, settled=at(22), snack_at=0)
bot.persona.settle(GID, at(8, day=1))
ok("22 点到次日 8 点只掉 2 碗（5 小时一碗）", g["bowl"] == 14, f'{g["bowl"]:g} 碗')

print("\n══ 7. 有人投喂：下一顿往后推 ══")
now = at(14)
g = st(5, settled=now, snack_at=now - 1)
bot.persona.feed(GID, 5, qq="100000001", now=now)
ok("投喂加上去了", g["bowl"] >= 10, f'{g["bowl"]:g} 碗')
ok("记下最近投喂时刻", g["last_feed_at"] == now, str(g["last_feed_at"]))
nxt = g["snack_at"] - now
ok("下一顿重新排到 1~3 小时后", 3600 <= nxt <= 10800, f"{nxt / 60:.0f} 分钟")
ok("投喂那一刻没顺手偷吃", not bot.persona.pending_snacks,
   str(bot.persona.pending_snacks))

print("\n══ 8. 偷吃之后：按概率在群里嘟囔一句 ══")
SENT = []
bot.answer = lambda gid, qq, nick, text, mid="", mode="reply", fed=0.0, \
    wrote_mid=None, ctx_skip=None: (SENT.append({"gid": gid, "mode": mode,
                                                 "fed": fed}) or True)
cfg.put("persona.snack_enabled", False)     # 关掉自动加饭，只看播报这一层
bot.conv.clear()
bot.pending.clear()
now = time.time()
bot.persona.g(GID)["snack_talk_at"] = 0.0
cfg.put("persona.snack_talk_chance", 1.0)
bot.persona.pending_snacks.append((GID, 2.0, now))
bot.maybe_snack()
ok("概率 100% 时说话了", len(SENT) == 1, str(SENT))
ok("走的是偷吃这条路", SENT and SENT[0]["mode"] == "sneak", str(SENT))
ok("带着这次吃掉的碗数（那一轮不扣饭）", SENT and SENT[0]["fed"] == 2.0, str(SENT))

SENT.clear()
bot.persona.pending_snacks.append((GID, 2.0, now))
bot.maybe_snack()
ok("20 分钟内不重复嘟囔", not SENT, str(SENT))

print("\n══ 9. 四种情况一律不出声 ══")
SENT.clear()
bot.persona.g(GID)["snack_talk_at"] = 0.0
bot.persona.pending_snacks.append((GID, 2.0, now))
bot.conv[GID] = {"round": 1, "opened_by": "111111112", "lead": "111111112",
                 "members": {"111111112": {"last": now, "n": 1, "nick": "人12"}},
                 "replied": 0, "started": now, "last": now,
                 "last_lead": now, "lead_key": None}
bot.maybe_snack()
ok("正在跟人聊：不出声", not SENT)
bot.conv.clear()

bot.persona.g(GID)["snack_talk_at"] = 0.0
bot.persona.pending_snacks.append((GID, 2.0, now))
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
bot.persona.pending_snacks.append((GID, 2.0, now))
bot.maybe_snack()
ok("概率 0：不出声", not SENT)
cfg.put("persona.snack_talk_chance", 1.0)

cfg.put("groups", [])
cfg.put("listen_only", [GID])
bot.persona.g(GID)["snack_talk_at"] = 0.0
bot.persona.pending_snacks.append((GID, 2.0, now))
bot.maybe_snack()
ok("只听群：一个字都不说", not SENT)
cfg.put("groups", [GID])
cfg.put("listen_only", [])

print("\n══ 10. 群里半天没人说话也能自愈（不靠消息触发） ══")
cfg.put("persona.snack_enabled", True)
g = st(4, settled=time.time() - 300, snack_at=time.time() - 1)
snack_at_before = g["snack_at"]
bot._last_snack_check = 0.0
bot.maybe_snack()
ok("巡检把沉默的群也推了一遍", g["bowl"] > 4, f'{g["bowl"]:g} 碗')
ok("时间确实往前走了", g["snack_at"] > snack_at_before)

print("\n完成")

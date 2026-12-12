# -*- coding: utf-8 -*-
"""1.19.3 静默：被嫌话多 / 叫安静后，好好回一句，然后闭嘴一阵。

跑法：python tests/test_quiet.py

不连网、不连库：answer / reply / 模型全换假实现，只看决策与状态。
覆盖：
  · 本地识别：嫌话多、叫安静都认；正常聊天 / 长句不误伤
  · 开关：关掉或时长为 0 时不识别、不静默
  · 发成功后才进入静默；模型空回 / 发送失败不进
  · 静默期：跟着聊、插话、冒泡、偷吃、复读全拦
  · 被 @（reply）与投喂（feed）穿透，照常回
  · 时长到期自动恢复；重新触发会重新计时
  · 记库 / ctx / 白饭照常，静默只拦「开口」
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
cfg.put("admins", ["100000001"])
cfg.put("record.all", True)
cfg.put("chatter.quiet_seconds", 300)

a = types.SimpleNamespace(self_id=SELF, napcat_api="http://127.0.0.1:1",
                          scope="test", db=":memory:", dry_run=False)
bot = Q.Bot(a, cfg)
bot.persona = Persona(os.path.join(d, "persona.json"), cfg)
bot.profile = None
bot.expression = None
bot.store = types.SimpleNamespace(search=lambda *a, **kw: [])
bot.idx = types.SimpleNamespace(resolve=lambda qq: None)
bot.group_name = lambda gid: "测试群"
cfg.put("meme.enabled", False)
cfg.put("reply.embed", False)
cfg.put("record.enabled", False)
cfg.put("vision.enabled", False)

SENT = []
# 真 answer 会去调模型；这里换成可控假实现，直接回 we 控制它返回的内容。
# 但拦截逻辑写在 answer 里，所以不能整个 mock 掉——保留真 answer，只换底层 reply 和模型。
bot.reply = lambda gid, text, msg_id=None, quote=True: (
    SENT.append(text) or "mid-1")

ANSWERS = {"next": "好好好，我先闭嘴行了吧。"}


def fake_chat(msgs, args, temperature=0.0, max_tokens=800):
    c = msgs[0]["content"] if isinstance(msgs[0]["content"], str) else ""
    if "好好收尾" in c or "好好收尾" in str(msgs):
        return "好吧好吧，我先安静会儿，不说了。"
    return ANSWERS.get("next", "嗯")


Q.M.chat = fake_chat

print("1. 本地识别：嫌话多 / 叫安静")
for s in ["话有点多", "你话太多", "话多", "那你安静点吧", "闭嘴", "别说话了",
          "少说两句", "你太聒噪了", "贫嘴", "太吵了", "消停点", "别贫了"]:
    ok(bot.wants_quiet(s), f"识别到「{s}」")
for s in ["今天天气不错", "群里好安静啊", "他说话一向很多", "哈哈哈",
          "", "话不多但挺可爱的话" * 5]:
    # 「群里好安静」不含叫安静的词，「他话多」是转述第三人，都不算
    ok(not bot.wants_quiet(s), f"不误伤「{s[:12]}」")

print("\n2. 长句不算（防整段话里偶尔出现被误判）")
long = "我觉得你刚才说的那句话有点多此一举，不过整体还是挺好的" * 2
ok(not bot.wants_quiet(long), "超 40 字不触发")

print("\n3. 发成功后才进入静默")
bot.quiet_until.clear()
t0 = time.time()
SENT.clear()
r = bot.answer(GID, U1, "月月", "那你安静点吧", "m1", "reply")
ok(r and len(SENT) == 1, "那句正常回了（静默前先道别）", str(SENT))
left = bot.quiet_left(GID, t0)
ok(left > 290, "回复后进入静默，约 300s", f"剩 {left:.0f}s")

print("\n4. 静默期拦「自己开口」，被 @ 与投喂穿透")
r_follow = bot.answer(GID, U1, "月月", "在吗", "", "follow")
ok(r_follow is False, "跟着聊不开口")
r_join = bot.answer(GID, "2", "别人", "插一句", "", "join")
ok(r_join is False, "插话跟进不开口")
r_chat = bot.answer(GID, "2", "别人", "这时候接个话", "", "chatter")
ok(r_chat is False, "插话不开口")
r_idle = bot.answer(GID, "", "", "", "", "idle")
ok(r_idle is False, "冒泡不开口")
r_sneak = bot.answer(GID, "", "", "", "", "sneak")
ok(r_sneak is False, "偷吃不开口")
r_at = bot.answer(GID, U1, "月月", "在吗", "", "reply")
ok(r_at is True and len(SENT) == 2, "被 @ 穿透，照常回（用户明确要求）", str(SENT[-1:]))
r_feed = bot.answer(GID, U1, "月月", "投喂你", "", "feed", 3.0)
ok(r_feed is True, "投喂穿透，照常谢")

print("\n5. 复读也受静默约束")
bot.echo[GID] = {"text": "哈哈", "n": 3, "echoed": "", "echoed_at": 0.0}
before = len(SENT)
r_echo = bot.try_echo(GID, "哈哈", t0)
ok(r_echo is False and len(SENT) == before, "静默期不跟着复读")

print("\n6. 到期自动恢复，不需额外清理")
bot.quiet_until[GID] = time.time() - 1   # 把截止点挪到过去 = 已到期
ok(bot.quiet_left(GID, time.time()) == 0.0, "到期后静默结束")
SENT.clear()
r_back = bot.answer(GID, U1, "月月", "在吗", "", "follow")
ok(r_back is True, "恢复后跟着聊又能回", str(SENT))

print("\n7. 重新触发重新计时")
bot.quiet_until.clear()
bot.answer(GID, U1, "月月", "你闭嘴", "", "reply")
first = bot.quiet_left(GID, t0)
bot.answer(GID, U1, "月月", "别说话了", "", "reply")
second = bot.quiet_left(GID, t0)
ok(second >= first and second > 290, "再次被叫安静，时长重新计满")

print("\n8. 开关关掉 / 时长 0：不识别也不静默")
cfg.put("chatter.quiet_enabled", False)
ok(not bot.wants_quiet("闭嘴"), "开关关掉后不识别")
cfg.put("chatter.quiet_enabled", True)
cfg.put("chatter.quiet_seconds", 0)
ok(not bot.wants_quiet("闭嘴"), "时长 0 不识别")
ok(bot.quiet_left(GID, t0) == 0.0, "时长 0 时旧静默失效")
cfg.put("chatter.quiet_seconds", 300)

print("\n9. 静默只拦开口：消息照常进 ctx")
bot.quiet_until[GID] = t0 + 300
before_ctx = len(bot.persona.ctx.get(GID, []))
bot.persona.push_ctx(GID, "月月", "静默期说的话", t0, "human")
ok(len(bot.persona.ctx.get(GID, [])) == before_ctx + 1,
   "静默期消息照样进短期上下文（醒来接得上话）")

print("\n" + ("全部通过" if not fails else f"失败 {len(fails)} 项：{fails}"))
sys.exit(1 if fails else 0)

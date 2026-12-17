# -*- coding: utf-8 -*-
"""1.27 连续投喂应对：喂太急/碗快满/连喂多次分档直发 + 单次投喂去重。

跑法：python tests/test_feed_reply.py

不连网、不连库：persona / reply / 模型全换假实现，只看决策与状态。
覆盖：
  · 三档判定：hurry（gap 内被挡）/ full（碗到阈值）/ again（同人连喂够次）
  · 普通单次投喂不命中分档，仍走模型；prompt 带随机参考 + 输出去重
  · 直发短话：随机不连着重复、不引用、不进 ctx、不扣饭、不触发被复读识别
  · 太急那条不被合并槽吞、不倒扣碗（日志真实踩过）
  · 日志文案读真实 feed_gap_s，不再写死 60
  · 开关关闭 / 别名一一映射
"""
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QQ_TZ_OFFSET", "8")

import bot_config as B
import bot_admin as A
import qq_chat as Q

GID = "751244359"
U1 = "1592375385"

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
cfg.put("persona.feed_scene_enabled", True)
cfg.put("persona.feed_full_ratio", 0.9)
cfg.put("persona.feed_again_n", 3)
cfg.put("persona.feed_again_window_s", 600)
cfg.put("persona.feed_dedup", True)
cfg.put("persona.feed_gap_s", 10)   # 用户服务器设的就是 10s
cfg.put("persona.bowl_max", 40)

a = types.SimpleNamespace(self_id="999999999", napcat_api="http://127.0.0.1:1",
                          scope="test", db=":memory:", dry_run=False)
bot = Q.Bot(a, cfg)
CTX = []


def fake_push(gid, who, text, ts, src="human"):
    CTX.append((who, text, src))


bot.persona = types.SimpleNamespace(
    ctx={}, push_ctx=fake_push, save=lambda: None,
    note_activity=lambda *x, **k: None,
    bowl_state=lambda gid, now=None: (BOWL[0], "白饭够吃"),
    feed=lambda gid, amount, qq="", now=None: (BOWL[0], True),
)
BOWL = [10.0]

SENT = []


def fake_reply(gid, text, msg_id=None, quote=True, record_line=True):
    SENT.append(("text", text, quote, record_line))
    return "mid-1"


bot.reply = fake_reply
bot.send_meme = lambda gid, stem: True
bot.pick_meme = lambda scene: "1560"
bot.maybe_meme = lambda *a, **k: ""

T0 = time.time()


def reset():
    SENT.clear()
    CTX.clear()
    bot._feed_hurry = False
    bot._feed_by.clear()
    bot._feed_pool_recent.clear()
    bot._feed_thanks_recent.clear()
    bot.mimic_last.clear()
    bot.my_lines.clear()


print("1. 三档判定")
reset()
bot._feed_hurry = True
ok(bot.feed_scene(GID, U1, T0) == "hurry", "喂太急 → hurry")

reset()
BOWL[0] = 37.0        # 40 的 90% = 36，已过阈值
ok(bot.feed_scene(GID, U1, T0) == "full", "碗快满 → full")

reset()
from collections import deque
BOWL[0] = 15.0        # 不满
bot._feed_by[GID] = {U1: deque([T0 - 10, T0 - 6, T0 - 2])}  # 同人连喂 3 次
ok(bot.feed_scene(GID, U1, T0) == "again", "同人连喂够次 → again")

reset()
BOWL[0] = 10.0
ok(bot.feed_scene(GID, U1, T0) == "", "普通单次 → 不分档")

print("\n2. 分档直发：短话 + 不引用 + 不进 ctx + 不进原话缓存")
for scene in ("hurry", "full", "again"):
    reset()
    r = bot.feed_scene_reply(GID, scene, T0)
    ok(r and len(SENT) == 1, f"{scene} 发出一句话")
    ok(SENT[0][1] in Q.FEED_SCENE_POOLS[scene], f"{scene} 用的是本档话术池")
    ok(SENT[0][2] is False, f"{scene} 不引用")
    ok(SENT[0][3] is False, f"{scene} 不进被复读原话缓存")
    ok(not CTX and not bot.my_lines.get(GID), f"{scene} 不污染上下文")

print("\n3. 同档连抽两句不重复")
reset()
bot._feed_pool_recent[GID + ":full"] = __import__("collections").deque(maxlen=4)
first = bot.pick_feed_line(GID, "full")
bot._feed_pool_recent[GID + ":full"].append(first)
second = bot.pick_feed_line(GID, "full")
ok(first != second, "连续两次抽到不同句", f"{first} / {second}")

print("\n4. 单次投喂去重型：相似判定与去重记录")
reset()
bot.feed_reply_note(GID, "谢谢投喂！三碗白饭，我全吃光啦，肚子圆滚滚的，嘿嘿。")
ok(bot.feed_reply_too_similar(GID, "谢谢投喂！三碗白饭，我全吃光啦，肚子圆滚滚的，嘿嘿"),
   "几乎一样的判重复")
ok(not bot.feed_reply_too_similar(GID, "今天天气真不错，适合出门走走"),
   "不相关的不判重复")

print("\n5. prompt 带随机参考句")
reset()
refs = bot.feed_thanks_refs(GID)
ok("「" in refs and "」" in refs and len(refs) > 10, "参考句带书名号", refs)
ok(bot.feed_thanks_refs(GID) != "" , "参考句非空")

print("\n6. 日志文案读真实 feed_gap_s（不再写死 60）")
reset()
import io
import contextlib
cap = io.StringIO()
bot.persona.feed = lambda gid, amount, qq="", now=None: (BOWL[0], False)
with contextlib.redirect_stdout(cap):
    got = bot.detect_feed(GID, U1, "月月", "#投喂", T0)
log = cap.getvalue()
ok(got == 0.0 and bot._feed_hurry, "feed_gap 挡下 → 太急标记置位")
ok("10 秒" in log and "60 秒" not in log, "日志显示配置的 10s", repr(log))
bot.persona.feed = lambda gid, amount, qq="", now=None: (BOWL[0], True)

print("\n6b. handle 集成：连点 #投喂（太急）不倒扣碗、不当普通聊天回")
# 用真 detect_feed + 假 persona.feed（第二次 gap 内返回 False），
# 让 handle 走完整条判断链：at_me? → fed? → _feed_hurry? → ...
_mid = [0]


def make_ev(qq, s, t=None):
    _mid[0] += 1
    return {"post_type": "message", "message_type": "group", "group_id": GID,
            "user_id": qq, "self_id": "999999999", "message_id": f"m{_mid[0]}",
            "time": t or time.time(), "sender": {"card": "月月"},
            "message": [{"type": "text", "data": {"text": s}}]}


reset()
FEEDS = []


def feed_gate(gid, amount, qq="", now=None):
    # 10s gap：10 秒内第二次喂返回 False
    FEEDS.append(now)
    if len(FEEDS) > 1 and now - FEEDS[-2] < 10:
        return (BOWL[0], False)
    return (BOWL[0], True)


bot.persona.feed = feed_gate
bot.persona.settle = lambda gid, ts: None
bot.persona.energy = lambda gid, now=None: 1.0
bot.persona.energy_factor = lambda gid, now=None: 1.0
bot.persona.note_at = lambda *a, **k: 0
bot.persona.at_fine_due = lambda *a, **k: False
bot.persona.bump = lambda *a, **k: None
bot.persona.context_text = lambda gid, **k: ""
bot.persona.context_images = lambda gid, **k: []
bot.persona.save = lambda: None
bot.detect_mood = lambda *a, **k: None
bot.profile = None
bot.expression = None
bot.vision = types.SimpleNamespace(data_url=lambda k: "")
bot.idx = types.SimpleNamespace(resolve=lambda qq: None)
bot.group_name = lambda gid: "测试群"
bot.safe_record = lambda *a, **k: "m"
# answer 若被调用就记账，确保没走模型
ANSWER_CALLS = []
bot.answer = lambda *a, **k: ANSWER_CALLS.append(a) or True
bot.pending.clear()
bot.conv = {}
bot._conv_member = lambda *a, **k: False
bot._conv_get = lambda *a, **k: None
bot._pending_has = lambda *a, **k: False
bot.try_echo = lambda *a, **k: False
bot.try_mimic = lambda *a, **k: False
bot.cfg.put("record.all", False)

bot.handle(make_ev(U1, "#投喂", T0))          # 第一次：真加碗，但 bowl=10 不满、次数=1 → 普通
ok(len(ANSWER_CALLS) == 1, "第一次投喂走模型道谢")
SENT.clear()
bot.handle(make_ev(U1, "#投喂", T0 + 2))      # 第二次：10s 内 → 太急
ok(len(ANSWER_CALLS) == 1, "太急那次没再走模型（不倒扣碗）")
ok(len(SENT) == 1 and SENT[0][1] in Q.FEED_HURRY_LINES,
   "太急那次直发一句 hurry", str(SENT))
ok(SENT[0][3] is False, "直发不进原话缓存")

print("\n7. 开关与别名")
reset()
cfg.put("persona.feed_scene_enabled", False)
bot._feed_hurry = True
ok(bot.feed_scene(GID, U1, T0) == "", "关掉分档后不判档")
cfg.put("persona.feed_scene_enabled", True)
ok(A.SET_KEYS.get("投喂间隔") == "persona.feed_gap_s"
   and A.SET_KEYS.get("投喂应对") == "persona.feed_scene_enabled"
   and A.SET_KEYS.get("投喂去重") == "persona.feed_dedup",
   "别名各指各的，投喂间隔仍是 gap")

print()
if fails:
    print(f"失败 {len(fails)} 项：{fails}")
    sys.exit(1)
print("全部通过")

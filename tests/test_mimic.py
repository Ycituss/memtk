# -*- coding: utf-8 -*-
"""1.26 被复读：有人照抄机器人自己刚发的原话时，调侃一句 + 一张表情包。

跑法：python tests/test_mimic.py

不连网、不连库：reply / send_meme / quiet_left 全换假实现，只看决策与状态。
覆盖：
  · 认「我刚说过的原话」：文字完全一致才触发，发两条（短句+表情包）
  · 不认：别人说的话、改一个字、引文/命令/CQ/纯图占位符、过短、超时
  · 不打乱节奏：不@不引用、不进 ctx、不入库、不扣饭、不动 follow/pending/echo
  · 自激防护：调侃句/表情包不进原话缓存（record_line=False）
  · 冷却 + 静默期 + 开关关闭；表情包失败时文字照发
  · 别名一一映射（被复读 ≠ echo 复读）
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

GID = "966348161"
SELF = "999999999"
U1 = "111111112"
ORIG = "诶诶，怎么真的哭了呀……主线虐是虐，但是哭出来就不好啦，摸摸头。"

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
cfg.put("chatter.mimic_enabled", True)
cfg.put("chatter.mimic_cooldown_s", 60)
cfg.put("chatter.mimic_window_s", 1200)
cfg.put("chatter.mimic_min_len", 4)
cfg.put("quiet_seconds", 0)
cfg.put("chatter.quiet_seconds", 0)

a = types.SimpleNamespace(self_id=SELF, napcat_api="http://127.0.0.1:1",
                          scope="test", db=":memory:", dry_run=False)
bot = Q.Bot(a, cfg)
REAL_REPLY = Q.Bot.reply   # 保存真实现，第 7 项要验它记原话
bot.persona = types.SimpleNamespace(
    ctx={}, push_ctx=lambda *x, **k: None, save=lambda: None,
    note_activity=lambda *x, **k: None)

# 假发送：reply 记 (text, quote, record_line)，send_meme 记编号
SENT = []


def fake_reply(gid, text, msg_id=None, quote=True, record_line=True):
    SENT.append(("text", text, quote, record_line))
    return "mid-1"


def fake_meme(gid, stem):
    SENT.append(("meme", stem))
    return True


bot.reply = fake_reply
bot.send_meme = fake_meme
bot.pick_meme = lambda scene: "1560"
bot.quiet_left = lambda gid, now: 0.0

T0 = time.time()


def reset(orig=None):
    SENT.clear()
    bot.my_lines.clear()
    bot.mimic_last.clear()
    bot._mimic_recent.clear()
    if orig is not None:
        bot.note_my_line(GID, orig, T0)


print("1. 认我刚说的原话 → 短句 + 表情包两条")
reset(ORIG)
r = bot.try_mimic(GID, ORIG, T0 + 3)
ok(r is True, "完全一致判定为被复读")
ok(len(SENT) == 2 and [x[0] for x in SENT] == ["text", "meme"],
   "发两条：调侃句 + 表情包", str(SENT))
ok(SENT[0][2] is False, "不引用（quote=False）")
ok(SENT[0][3] is False, "调侃句不进原话缓存（防自激）")

print("\n2. 不认：别人说的话 / 改字 / 各种噪音")
for label, txt in [
    ("别人说的话", "诶诶，怎么真的哭了呀"),
    ("改了一个字", ORIG.replace("摸摸头", "摸摸脚")),
    ("纯图占位符", Q.IMG_PLACEHOLDER),
    ("带 CQ 码", "[CQ:at,qq=123] " + ORIG),
    ("命令前缀", "#" + ORIG),
    ("过短", "好的"),
]:
    reset(ORIG)
    ok(not bot.try_mimic(GID, txt, T0 + 3), f"不认：{label}")

print("\n3. 时间窗口 / 冷却")
reset(ORIG)
ok(not bot.try_mimic(GID, ORIG, T0 + 1300), "超过 20 分钟的老话不算")
reset(ORIG)
bot.try_mimic(GID, ORIG, T0 + 3)
SENT.clear()
ok(not bot.try_mimic(GID, ORIG, T0 + 20), "冷却期内再次复读不重复回")
ok(not SENT, "冷却期没发任何消息")

print("\n4. 开关 / 静默期")
reset(ORIG)
cfg.put("chatter.mimic_enabled", False)
ok(not bot.try_mimic(GID, ORIG, T0 + 3), "开关关闭不回应")
cfg.put("chatter.mimic_enabled", True)
bot.quiet_left = lambda gid, now: 120.0
reset(ORIG)
ok(not bot.try_mimic(GID, ORIG, T0 + 3), "静默期不回应")
bot.quiet_left = lambda gid, now: 0.0

print("\n5. 表情包失败时文字照发")
reset(ORIG)
bot.send_meme = lambda gid, stem: False
ok(bot.try_mimic(GID, ORIG, T0 + 3) is True, "表情包失败也算回应成功")
ok(len(SENT) == 1 and SENT[0][0] == "text", "文字照发，不拖垮")
bot.send_meme = fake_meme

print("\n6. 旁白性质：不动 follow / pending / echo / 白饭 / ctx")
reset(ORIG)
bot.echo[GID] = {"text": "哈哈", "n": 3, "echoed": "", "echoed_at": 0.0}
bot.pending[(GID, U1)] = {"mode": "follow"}
ctx_before = dict(bot.persona.ctx)
echo_before = dict(bot.echo[GID])
bot.try_mimic(GID, ORIG, T0 + 3)
ok(bot.echo[GID] == echo_before, "echo 计数不变")
ok((GID, U1) in bot.pending, "pending 不动")
ok(not bot.persona.ctx, "不进短期窗口（不污染模型上下文）")
ok(bot.my_mids.get("mid-1") is None, "调侃句不记进我的 message_id")

print("\n7. 被复读的原话来自 reply 真路径（record_line 默认开）")
reset()
# 用假 api_call 走真 reply，验证发出去的文字会进原话缓存
bot.api_call = lambda *a, **k: {"data": {"message_id": "m-real"}}
mid = REAL_REPLY(bot, GID, ORIG)
ok(bool(mid) and any(t == ORIG for _, t in bot.my_lines[GID]),
   "reply 发出的原话进缓存")
ok(bot.try_mimic(GID, ORIG, T0 + 3), "随后被照抄即触发")
ok(not any(t == SENT[0][1] for _, t in bot.my_lines[GID]),
   "调侃句没混进原话缓存")

print("\n7b. 队形复读不进原话缓存（否则刷队形会被误判成复读我）")
reset()
bot.api_call = lambda *a, **k: {"data": {"message_id": "m-echo"}}
bot.echo.clear()
cfg.put("chatter.echo_repeat", 2)
SENT.clear()
bot.try_echo(GID, "哈哈哈哈", T0)          # 第 1 次：计数
bot.try_echo(GID, "哈哈哈哈", T0 + 1)      # 第 2 次：满 need 复读
ok(len(SENT) == 1 and SENT[0][0] == "text", "队形复读发出去了", str(SENT))
ok(not bot.my_lines.get(GID), "但没进原话缓存")
ok(not bot.try_mimic(GID, "哈哈哈哈", T0 + 5), "别人继续刷这句不误判成复读我")

print("\n8. 别名：被复读 ≠ 复读（一个词一个配置点）")
ok(A.SET_KEYS.get("被复读") == "chatter.mimic_enabled"
   and A.SET_KEYS.get("复读") == "chatter.echo_repeat",
   "被复读 → mimic，复读 → echo，各指各的")

print()
if fails:
    print(f"失败 {len(fails)} 项：{fails}")
    sys.exit(1)
print("全部通过")

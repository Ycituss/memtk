# -*- coding: utf-8 -*-
"""自定义图自测（不进更新包：pack.py 只收根目录的 *.py）

跑法：python tests/test_custom.py

覆盖三块：
  · 存储层：格式识别、撞内置指令、覆盖、删词不删图、索引写盘；
  · 触发：群里必须 @、私聊只认管理号、长词优先、冷却；
  · 管理命令：#图 加/删/看、兼容 SUB 子命令的几种写法。

不连网、不连库：get_msg 和发消息都换成假实现，只看决策对不对。
"""
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QQ_TZ_OFFSET", "8")

import bot_config as B
import customcmd as C
import qq_chat as Q
from bot_admin import Admin, VERBS

GID = "751244359"
SELF = "999999999"
ADMIN = "100000001"
OTHER = "111111112"

# 一张最小但合法的 PNG（1x1 透明）。真实解码不需要，只要魔法字节对得上。
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
       b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00"
       b"\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82")
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 40

fails = []


def ok(cond, name, extra=""):
    if cond:
        print(f"  [ok] {name}")
    else:
        print(f"  [FAIL] {name} {extra}")
        fails.append(name)


# ── 1. 存储层 ────────────────────────────────────────────
print("存储层")
d = tempfile.mkdtemp()
sd = os.path.join(d, "custom")
st = C.Store(sd)

ok(C.sniff_ext(PNG) == ".png", "认 PNG")
ok(C.sniff_ext(JPG) == ".jpg", "认 JPG")
ok(C.sniff_ext(b"GIF89a" + b"\x00" * 20) == ".gif", "认 GIF")
ok(C.sniff_ext(b"RIFF\x00\x00\x00\x00WEBP") == ".webp", "认 WebP")
ok(C.sniff_ext(b"hello world") == "", "不认随便一段字节")

ok(C.check_key("") != "", "空词被拒")
ok(C.check_key("这个关键词实在是太长了超过十二个字") != "", "超 12 字被拒")
ok(C.check_key("有 空格") != "", "带空格被拒")
ok(C.check_key("#前缀") != "", "带 # 被拒")
ok(C.check_key("@某人") != "", "带 @ 被拒")
ok(C.check_key("今日菜价") != "", "撞内置指令被拒")
ok(C.check_key("状态", reserved=set(VERBS)) != "", "撞管理动词被拒（词叫「状态」永远触发不了）")
ok(C.check_key("狗图") == "", "正常词通过")

good, msg = st.add("狗图", PNG, by=ADMIN)
ok(good, "加一个词", msg)
ok(st.has("狗图"), "词进了表")
ok(os.path.exists(st.file_of("狗图")), "图落盘了")
ok(st.file_of("狗图").endswith(".png"), "扩展名按字节定，不按原文件名")

bad, msg = st.add("狗图", b"not an image", by=ADMIN)
ok(not bad, "存不是图的东西被拒", msg)

# 同一个词再给一张 → 覆盖，不新增词
good2, msg2 = st.add("狗图", JPG, by=ADMIN)
ok(good2 and "换" in msg2, "重复加是覆盖（换图），不是报错", msg2)
ok(st.get("狗图")["file"].endswith(".jpg"), "文件指向新图")

# 同图不同词：图只存一份
good3, _ = st.add("小狗", JPG, by=ADMIN)
ok(good3, "同图可以挂第二个词")
ok(st.get("小狗")["file"] == st.get("狗图")["file"], "同字节只存一份（内容哈希命名）")

ok(len(st.keys()) == 2, "词表两条")

# 删词：索引没了、文件留着
okdel, _ = st.delete("小狗")
ok(okdel and not st.has("小狗"), "删词成功")
ok(os.path.exists(os.path.join(sd, st.get("狗图")["file"])), "删词不删图（同图可能还有别的词指着）")
nod, _ = st.delete("不存在")
ok(not nod, "删不存在的词给提示不崩")

# 索引落盘 → 新对象能读回来
st.save()
st2 = C.Store(sd)
ok(st2.has("狗图"), "重启后索引还在")
ok(st2.file_of("狗图") == st.file_of("狗图"), "重启后图路径一致")

# 孤儿图：没有词指着的那张
orph = st2.orphan_files()
ok(len(orph) == 1, "孤儿图能被数出来（删词留下的那张）", str(orph))

# hurt 数只在内存里涨，攒够才落盘
st2.bump("狗图")
ok(st2.get("狗图")["hits"] == 1, "bump 加了命中计数")
ok(st2.get("狗图")["hits"] < 20, "还没到落盘门槛（避免每发一张写一次盘）")

# ── 2. 触发 ───────────────────────────────────────────────
print("触发")
cfg = B.Config.load(os.path.join(d, "c.json"))
cfg.put("groups", [GID])
cfg.put("admins", [ADMIN])
cfg.put("custom.enabled", True)
cfg.put("custom.cooldown_s", 0)      # 默认不拦；冷却那组用例自己打开

a = types.SimpleNamespace(self_id=SELF, napcat_api="http://127.0.0.1:1",
                          scope="test", db=os.path.join(d, "m.db"),
                          token="", dry_run=True)
bot = Q.Bot(a, cfg)
bot.persona = None
bot.profile = None
bot.expression = None
bot.store = None
bot.idx = None

SENT = []
bot.send_custom = lambda where, key, private=False, msg_id=None: (
    SENT.append({"where": where, "key": key, "private": private}) or True)

# 用测试自己的库：Bot 初始化时按 a.db 建了 /data/custom，换成临时目录那份
bot.custom = C.Store(sd)
bot.custom.add("狗图", PNG, by=ADMIN)
bot.custom.add("狗", PNG, by=ADMIN)
bot.custom.add("测试", PNG, by=ADMIN)

ok(bot.match_custom("测试") == "测试", "整句相等才命中")
ok(bot.match_custom("狗图") == "狗图", "另一个词也认")

# 严格边界：前后加任何字都不触发。这是用户明确要的口径。
# 注意首尾空白不算「加字」——@ 之后常带一个空格，那是客户端的排版不是内容。
print("严格边界")
for bad in ("测试1", "1测试", "我的测试", "测试一下", "一下测试",
            "测试测试", "测试。", "测试！", "测试、", "测试2", "A测试", "测试a",
            "测试 1", "来张测试"):
    ok(bot.match_custom(bad) == "", f"「{bad}」不触发（不是整句相等）")
ok(bot.match_custom("测试") == "测试", "「测试」本身还是触发")
ok(bot.match_custom(" 测试 ") == "测试", "首尾空白不算「加字」（@ 之后常带空格）")
ok(bot.match_custom("\u3000测试\u3000") == "测试", "全角空格同样 strip 掉")
ok(bot.match_custom("测\u200b试") == "测试", "零宽字符不算「加字」（肉眼看不见）")

# 「测试」和「测试1」是两个独立的词，不再互相吃掉
bot.custom.add("测试1", PNG, by=ADMIN)
ok(bot.match_custom("测试") == "测试", "有「测试1」之后，「测试」仍认得")
ok(bot.match_custom("测试1") == "测试1", "「测试1」认得自己")
ok(bot.match_custom("测试2") == "", "「测试2」两个都不触发")

# 撞词检查用的是归一化后的词
ok(bot.custom.has(" 测试 "), "has() 也走归一化（首尾空白不影响）")
ok(bot.custom.has("测\u200b试"), "has() 对零宽字符同样归一")

# 没词就空（放最后，前面加了不少词）
ok(bot.match_custom("今天没图") == "", "没词就空")

# 群里不 @ → 不发
SENT.clear()
handled = bot.try_custom(GID, "狗图", private=False, at_me=False)
ok(not handled and not SENT, "群里不 @ 不发（否则短词每屏都命中）")

# 群里不 @ 且是句子 → 更不发
SENT.clear()
handled = bot.try_custom(GID, "来张狗图", private=False, at_me=True)
ok(not handled and not SENT, "群里 @ 了但说的是句子，不触发（严格边界）")

# 群里 @ → 发
SENT.clear()
handled = bot.try_custom(GID, "狗图", private=False, at_me=True)
ok(handled and SENT and SENT[0]["key"] == "狗图", "群里 @ 才发")

# 默认不冷却：同一句再点一次照样给（他想再看一张）
SENT.clear()
handled = bot.try_custom(GID, "狗图", private=False, at_me=True)
ok(handled and SENT, "默认不拦重复触发（连点两次都给）")

# 打开冷却（#设置 图冷却 30）之后才拦
cfg.put("custom.cooldown_s", 30)
SENT.clear()
handled = bot.try_custom(GID + "7", "狗图", private=False, at_me=True)
ok(handled and SENT, "开冷却后第一次照发")
SENT.clear()
handled = bot.try_custom(GID + "7", "狗图", private=False, at_me=True)
ok(not handled and not SENT, "冷却期内第二次不发")

# 换个词不受前一个词的冷却影响
SENT.clear()
handled = bot.try_custom(GID + "7", "狗", private=False, at_me=True)
ok(handled and SENT and SENT[0]["key"] == "狗", "冷却按「群+词」分开算")
cfg.put("custom.cooldown_s", 0)

# 私聊：非管理号静默
SENT.clear()
handled = bot.try_custom(OTHER, "狗图", private=True)
ok(not handled and not SENT, "私聊非管理号静默")

# 私聊：管理号能拿到
SENT.clear()
handled = bot.try_custom(ADMIN, "狗图", private=True)
ok(handled and SENT and SENT[0]["private"], "私聊管理号能触发")
ok(SENT[0]["where"] == ADMIN, "私聊发到管理号")

# 关掉开关：一律不发
cfg.put("custom.enabled", False)
SENT.clear()
ok(not bot.try_custom(GID, "狗图", private=False, at_me=True), "关掉后不发")
cfg.put("custom.enabled", True)

# 冷却表不会无限涨
bot._custom_at = {f"{i}#k": time.time() - 7200 for i in range(3000)}
bot.try_custom(GID + "9", "狗图", private=False, at_me=True)
ok(len(bot._custom_at) < 3000, "冷却表超过 2000 条会顺手清掉过期项",
   str(len(bot._custom_at)))

# ── 3. 管理命令 ──────────────────────────────────────────
print("管理命令")
CALLS = []


def fake_msg_image(mid):
    CALLS.append(mid)
    return PNG


adm = Admin(cfg, cfg.path, dry_run=True,
            custom_info=bot.custom_stats,
            custom_add=bot.custom_add,
            custom_del=bot.custom_del,
            custom_keys=bot.custom_keys,
            msg_image=fake_msg_image)

# #图 看现状
out = adm.run(ADMIN, "图")
n_keys = len(bot.custom.keys())
ok(out and f"{n_keys} 个词" in out, "#图 里能看见词数", out or "")
ok("狗图" in out, "#图 列出词表")
ok("加/换" in out, "#图 里有加词指引")

# 空词表时的提示要能照着做
empty = C.Store(os.path.join(d, "empty"))
cfg2 = B.Config.load(os.path.join(d, "c2.json"))
cfg2.put("admins", [ADMIN])      # 不设管理号，命令一律静默（这是设计），要断言内容就得设上
adm2 = Admin(cfg2, cfg2.path, dry_run=True,
             custom_info=lambda: {"enabled": True, "count": 0, "keys": [],
                                  "dir": empty.root, "cooldown_s": 30},
             custom_add=lambda k, b, by="": empty.add(k, b, by),
             custom_del=empty.delete, custom_keys=empty.keys,
             msg_image=lambda mid: PNG)
out0 = adm2.run(ADMIN, "图")
ok(out0 and "引用一张图" in out0, "空词表给出的是「引用一张图再加」", out0 or "")

# #图 加 没引用
CALLS.clear()
out = adm.run(ADMIN, "图 加 新词")
ok(out and "引用" in out, "#图 加 没引用时提示引用（不猜消息里是哪张）", out or "")
ok(not CALLS, "没引用就不去 get_msg（省一次调用）")

# #图 加 有引用
CALLS.clear()
out = adm.run(ADMIN, "图 加 新词", mid="m-good")
ok("新词" in out and "就出这张" in out, "#图 加 成功", out or "")
ok("多一个字都不认" in out, "#图 加 的回复里就说清了边界（省得以后再问）", out or "")
ok(bot.custom.has("新词"), "词真的进了表")
ok(CALLS == ["m-good"], "取的是那条消息的图")

# 撞内置指令
out = adm.run(ADMIN, "图 加 今日菜价", mid="m2")
ok("内置指令" in out or "换一个" in out, "撞内置指令被拦", out or "")
ok(not bot.custom.has("今日菜价"), "撞车的词没进表")

# #图 删
out = adm.run(ADMIN, "图 删 新词")
ok("删" in out and not bot.custom.has("新词"), "#图 删 生效", out or "")
out = adm.run(ADMIN, "图 删 新词")
ok("没有" in out, "删不存在的词给提示", out or "")

# 别名
for cmd in ("图 列表", "图库", "自定义图", "custom"):
    ok(adm.run(ADMIN, cmd) is not None, f"「{cmd}」当列表命令用")

# 非管理号静默
out = adm.run(OTHER, "图 加 偷偷加")
ok(out is None, "非管理号发命令完全静默")
ok(not bot.custom.has("偷偷加"), "非管理号改不了词表")

# ── 4. handle() 端到端：短路点对不对 ────────────────────
# 前面测的是三段各自对不对，这一段测「进门之后到底走没走到它们」：
# 自定义图是指令，必须在记库、进上下文、动精力之前就 return。
print("handle 端到端")
seen = []
bot.safe_record = lambda qq, nick, text, ts, mid="", src="human": (
    seen.append("record") or "mid")
bot.answer = lambda *a, **kw: (seen.append("answer") or True)
bot.reply = lambda *a, **kw: (seen.append("reply") or "mid")
# 不 @ 时会走正常聊天流程，沿途会用到 persona / 画像这些真组件。
# 用最小假实现顶住，只为验证「不该触发时不触发」——不是测它们本身。
class _FakePersona:
    enabled = True

    def settle(self, gid, ts):
        pass

    def detect_feed(self, *a, **kw):
        return 0

    def eat(self, *a, **kw):
        pass

    def speak_weight(self, *a, **kw):
        return 1.0

    def push_ctx(self, *a, **kw):
        pass

    def save(self):
        pass

    def __getattr__(self, name):
        # 正常聊天这条链路还会摸到不少 persona 的方法，这里一律给空实现：
        # 本测试只关心「有没有被自定义图拦住」，别让无关接口把流程挡断。
        return lambda *a, **kw: None


bot.persona = _FakePersona()
bot.bowl = lambda *a, **kw: seen.append("bowl")
bot.observe_profile = lambda *a, **kw: seen.append("profile")
SHOT = []
bot.send_custom = lambda where, key, private=False, msg_id=None: (
    SHOT.append(key) or True)


def _ev(qq, segs, t=None, mtype="group", gid=GID):
    _seq[0] += 1
    return {"post_type": "message", "message_type": mtype,
            "group_id": gid, "user_id": qq, "self_id": SELF,
            "message_id": f"h{_seq[0]}", "time": t or time.time(),
            "sender": {"card": "人"}, "message": segs}


_seq = [0]
_at = {"type": "at", "data": {"qq": SELF}}


def _t(s):
    return {"type": "text", "data": {"text": s}}


# 群里 @ 我 + 整句就是词 → 发图，且不记库、不答题
seen.clear(); SHOT.clear()
bot._custom_at.clear()
bot.handle(_ev(OTHER, [_at, _t("狗图")]))
ok(SHOT == ["狗图"], "handle：群里 @ 命中词就发图", str(SHOT))
ok("record" not in seen and "answer" not in seen,
   "handle：发完就 return（不记库、不答题）", str(seen))

# @ 了但说的是句子 → 不触发，照常聊天（严格边界）
seen.clear(); SHOT.clear()
bot._custom_at.clear()
bot.handle(_ev(OTHER, [_at, _t("来张狗图")]))
ok(not SHOT, "handle：@ 了但说的是句子，不触发", str(SHOT))
ok("record" in seen or "answer" in seen, "handle：不触发时照常走聊天流程", str(seen))

# 群里不 @ + 命中词 → 什么都不做（照常聊）
seen.clear(); SHOT.clear()
bot._custom_at.clear()
bot.handle(_ev(OTHER, [_t("狗图")]))
ok(not SHOT, "handle：不 @ 不触发", str(SHOT))

# 私聊管理号 → 发图；非管理号 → 静默
seen.clear(); SHOT.clear()
bot._custom_at.clear()
bot.handle(_ev(ADMIN, [_t("狗图")], mtype="private"))
ok(SHOT == ["狗图"], "handle：私聊管理号触发", str(SHOT))
seen.clear(); SHOT.clear()
bot._custom_at.clear()
bot.handle(_ev(OTHER, [_t("狗图")], mtype="private"))
ok(not SHOT, "handle：私聊非管理号静默", str(SHOT))

# 不在应答群 → 连词都不看
seen.clear(); SHOT.clear()
bot._custom_at.clear()
bot.handle(_ev(OTHER, [_at, _t("狗图")], gid="888888888"))
ok(not SHOT, "handle：不在看的群不触发", str(SHOT))

# 管理命令不被自定义词抢走：词叫「狗图」，命令走命令分支
seen.clear(); SHOT.clear()
bot._custom_at.clear()
bot.handle(_ev(ADMIN, [_t("#图")]))
ok(not SHOT, "handle：#图 走命令分支，没被当自定义词", str(SHOT))

# ── 5. 配置 ─────────────────────────────────────────────
print("配置")
ok(B.CONFIG_VERSION == 20, "配置版本升到 20（新增 custom 段）")
# 默认值直接查 DEFAULTS，别查 cfg：前面几组用例改过同一项，查 cfg 是查不出默认的
ok(B.DEFAULTS["custom"]["enabled"] is True, "自定义图默认开")
ok(B.DEFAULTS["custom"]["cooldown_s"] == 0, "默认不冷却（严格边界下他自己点的就是这个词）")
ok("custom.cooldown_s" in B.NUM_RULES, "冷却进了数值校验（写错值启动就报）")
ok(B.DEFAULTS["custom"]["dir"] == "", "目录默认留空 = 跟数据卷走")
ok(B.DEFAULTS["custom"]["cooldown_s"] <= 3600, "冷却上限在校验范围里")

print()
if fails:
    print(f"{len(fails)} 项失败：")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("全部通过")

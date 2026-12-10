# -*- coding: utf-8 -*-
"""自定义图自测（不进更新包：pack.py 只收根目录的 *.py）

跑法：python tests/test_custom.py

覆盖五块：
  · 存储层：格式识别、撞内置指令、多图追加、内容哈希去重、删词不删图、索引写盘；
  · 多图与随机：随机覆盖、不连发同一张、单张不卡住、丢文件跳过、张数上限、
    老格式（单 file 字段）迁移、撤回；
  · 触发：整句相等（严格边界）、群里必须 @、私聊只认管理号、冷却；
  · 管理命令：#图 加/撤/删/看、别名、非管理号静默；
  · handle() 端到端：#图 不被当自定义词抢走。

不连网、不连库：get_msg 和发消息都换成假实现，只看决策对不对。
"""
import json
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

# ── 一个词挂多张：再加一张是追加，不是覆盖 ──
print("多图与随机")
ok(st.count_of("狗图") == 1, "一开始只有一张")
good2, msg2 = st.add("狗图", JPG, by=ADMIN)
ok(good2 and "2 张" in msg2, "同一个词再加一张 = 追加（不是覆盖）", msg2)
ok(st.count_of("狗图") == 2, "两张都在")
ok("随机" in msg2, "回复里说清「每次随机出一张」", msg2)

# 同一张字节重复加：不重复入池（否则那张权重翻倍，看着像「老出这张」）
before = list(st.files_of("狗图"))
dup, dupmsg = st.add("狗图", JPG, by=ADMIN)
same = st.files_of("狗图") == before
ok(same, "同一张不重复加（避免随机池里多一份重复权重）", dupmsg)
ok("已经在" in dupmsg or "就是这张" in dupmsg, "重复加给的是解释，不是报错", dupmsg)

# 第三张、第四张
for k, blob in ((3, b"GIF89a" + b"\x01" * 30), (4, b"RIFF\x10\x00\x00\x00WEBP" + b"\x02" * 20)):
    st.add("狗图", blob, by=ADMIN)
ok(st.count_of("狗图") == 4, "攒到四张", str(st.count_of("狗图")))

# 随机：多种子下都只会返回这四张里的某一个，且路径真实存在
shots = set()
for _ in range(60):
    p = st.pick("狗图")
    ok_exists = os.path.exists(p)
    shots.add(os.path.basename(p))
    if not ok_exists:
        fails.append("pick 返回了不存在的路径")
ok(len(shots) >= 3, "60 次抽样覆盖到至少 3 张（确实是随机）", str(sorted(shots)))
ok(all(os.path.exists(os.path.join(sd, n)) for n in shots), "抽到的都是真实存在的文件")

# 不连发同一张：连续抽，后一次不会跟前一次一样（两张以上时）
prev = ""
no_repeat = True
for _ in range(40):
    p = os.path.basename(st.pick("狗图"))
    if p == prev:
        no_repeat = False
    prev = p
ok(no_repeat, "连续抽不会跟上一次重复（否则像坏了）")

# 只有一张时不报错，也不会死循环
st_one = C.Store(os.path.join(d, "one"))
st_one.add("单张", PNG, by=ADMIN)
for _ in range(5):
    p = st_one.pick("单张")
    ok_bool = bool(p) and os.path.exists(p)
ok_bool = all(bool(st_one.pick("单张")) for _ in range(3))
ok(ok_bool, "只有一个词一张图时也照常出（不因「不许重复」卡住）")

# 文件丢了要跳过，不能选一张读不出来的
st_lost = C.Store(os.path.join(d, "lost"))
st_lost.add("丢图", PNG, by=ADMIN)
st_lost.add("丢图", JPG, by=ADMIN)
gone = st_lost.files_of("丢图")[0]
os.remove(os.path.join(st_lost.root, gone))
for _ in range(10):
    p = st_lost.pick("丢图")
ok(p and os.path.basename(p) != gone, "文件不见的那张会被跳过（选到读不出的最差）", p or "空")

# 上限：超过 FILES_MAX 张要拒
st_cap = C.Store(os.path.join(d, "cap"))
st_cap.add("满词", PNG, by=ADMIN)
item = st_cap.get("满词")
item["files"] = [f"fake{i}.png" for i in range(C.FILES_MAX)]
st_cap.save()
capped, capmsg = st_cap.add("满词", JPG, by=ADMIN)
ok(not capped and str(C.FILES_MAX) in capmsg, f"超过 {C.FILES_MAX} 张会被拒", capmsg)

# 撤回最后一张
print("撤回")
st_u = C.Store(os.path.join(d, "undo"))
for blob in (PNG, JPG, b"GIF89a" + b"\x03" * 20):
    st_u.add("撤词", blob, by=ADMIN)
ok(st_u.count_of("撤词") == 3, "撤之前三张")
last3 = st_u.files_of("撤词")[-1]
oku, umsg = st_u.undo("撤词")
ok(oku and st_u.count_of("撤词") == 2, "撤回一张后剩两张", umsg)
ok(last3 not in st_u.files_of("撤词"), "撤掉的是最后加的那张")
ok("2" in umsg, "撤回的回复说了还剩几张", umsg)
st_u.undo("撤词"); st_u.undo("撤词")
ok(not st_u.has("撤词"), "最后一张也撤掉时，词一并消失")
oku2, umsg2 = st_u.undo("撤词")
ok(not oku2, "撤不存在的词给提示不崩", umsg2)

# 同图不同词：图只存一份
good3, _ = st.add("小狗", JPG, by=ADMIN)
ok(good3, "同图可以挂第二个词")
ok(st.get("小狗")["files"][0] == st.get("狗图")["files"][1],
   "同字节只存一份（内容哈希命名）")

ok(len(st.keys()) == 2, "词表两条")

# 删词：索引没了、文件留着
okdel, _ = st.delete("小狗")
ok(okdel and not st.has("小狗"), "删词成功")
ok(os.path.exists(os.path.join(sd, st.get("狗图")["files"][0])),
   "删词不删图（同图可能还有别的词指着）")
nod, _ = st.delete("不存在")
ok(not nod, "删不存在的词给提示不崩")

# 索引落盘 → 新对象能读回来，四张都在
st.save()
st2 = C.Store(sd)
ok(st2.has("狗图"), "重启后索引还在")
ok(st2.count_of("狗图") == 4, "重启后四张都在", str(st2.count_of("狗图")))
ok(st2.files_of("狗图") == st.files_of("狗图"), "重启后图列表一致")

# 老格式（1.9.0/1.9.1 的单个 file 字段）必须能读进来，不能升级就丢词
old_dir = os.path.join(d, "old")
os.makedirs(old_dir)
open(os.path.join(old_dir, "abc123.png"), "wb").write(PNG)
json.dump({"旧词": {"file": "abc123.png", "by": "1", "at": 1, "hits": 3}},
          open(os.path.join(old_dir, "index.json"), "w", encoding="utf-8"))
st_old = C.Store(old_dir)
ok(st_old.has("旧词"), "老格式（单 file 字段）能读进来（升级不丢已有词）")
ok(st_old.count_of("旧词") == 1, "老格式读成一张")
ok(st_old.get("旧词")["hits"] == 3, "老的命中计数也留着")
ok("file" not in st_old.get("旧词"), "读进来后老字段被规范掉")
# 老词上继续追加
st_old.add("旧词", JPG, by=ADMIN)
ok(st_old.count_of("旧词") == 2, "老词也能继续追加")
st_old.save()
ok(C.Store(old_dir).count_of("旧词") == 2, "存回去也是新格式、两张")

# 手改 JSON 把 files 写成字符串也要认
weird = os.path.join(d, "weird")
os.makedirs(weird)
open(os.path.join(weird, "w1.png"), "wb").write(PNG)
json.dump({"怪词": {"files": "w1.png"}},
          open(os.path.join(weird, "index.json"), "w", encoding="utf-8"))
ok(C.Store(weird).count_of("怪词") == 1, "files 写成字符串也认（防手改 JSON）")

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
ok("加：#图 加" in out or "加/换" in out, "#图 里有加词指引")
ok("撤" in out, "#图 里有撤回指引（加错了只修这一步）")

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
ok("新词" in out and ("随机出一张" in out or "记下了" in out), "#图 加 成功", out or "")
ok("多一个字都不认" in out, "#图 加 的回复里就说清了边界（省得以后再问）", out or "")
ok("1 张" in out and "再发一张" in out,
   "第一张的回复不安利「随机」（否则以为已有多张）", out or "")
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

# 一个词挂多张：连 @ 几次，出的图不是同一张
print("多图在真实链路上")
bot.custom.add("多图词", PNG, by=ADMIN)
for blob in (JPG, b"GIF89a" + b"\x05" * 20, b"RIFF\x10\x00\x00\x00WEBP" + b"\x06" * 20):
    bot.custom.add("多图词", blob, by=ADMIN)
ok(bot.custom.count_of("多图词") == 4, "「多图词」攒到四张")

# send_custom 走真 pick（不 mock），只把 api_call 换成假的
REAL_SENT = []


def _fake_api(action, **kw):
    REAL_SENT.append((action, len(str(kw.get("message", "")))))
    return {"data": {"message_id": "x1"}}


bot.api_call = _fake_api
# 前面的用例把 send_custom 换成了 mock，这里要还原成真实现才能测随机
bot.send_custom = types.MethodType(Q.Bot.send_custom, bot)
# dry_run 会让 api_call 在调用之前就短路，测到发消息这一步得关掉
bot.a.dry_run = False

seen.clear(); SHOT.clear()
for _ in range(8):
    bot.handle(_ev(OTHER, [_at, _t("多图词")]))
ok(not SHOT, "真链路下没走 mock 的 send_custom", str(SHOT))
ok(len(REAL_SENT) >= 6, "连 @ 了 8 次，至少发出 6 张", str(len(REAL_SENT)))
ok(all(a == "send_group_msg" for a, _ in REAL_SENT), "发的是群消息")
ok(not seen, "多图触发同样不记库不开窗", str(seen))

# ── 5. 配置 ─────────────────────────────────────────────
print("配置")
ok(B.CONFIG_VERSION == 22, "配置版本升到 22（新增 follow.idle_window_s）")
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

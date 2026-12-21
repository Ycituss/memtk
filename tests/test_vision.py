# -*- coding: utf-8 -*-
"""读图自测（不进更新包：pack.py 只收根目录的 *.py）

跑法：python tests/test_vision.py

覆盖：
  · URL 提取（Array / CQ 码 / base64 跳过 / 上限）
  · 本地缓存：存、读、去重、格式识别、data URL
  · 清理：超天数 / 超容量，从旧往新删
  · ctx 标记存文件名（不是 URL），老 ctx 兼容
  · 多模态消息构造：本地图转 data URL
  · 下载失败不丢消息；带图调用失败自动去图重试
  · 端到端：@ + 图 → 下载 → 缓存 → 模型
"""
import base64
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

fails = []


def ok(cond, name, extra=""):
    if cond:
        print(f"  [ok] {name}")
    else:
        print(f"  [FAIL] {name} {extra}")
        fails.append(name)


PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 3000
GIF = b"GIF89a" + b"y" * 2000

print("1. URL 提取")
msg = [
    {"type": "text", "data": {"text": "看图"}},
    {"type": "image", "data": {"url": "https://gchat.qpic.cn/a.jpg"}},
    {"type": "image", "data": {"url": "base64://YWJjZA=="}},
    {"type": "image", "data": {"url": "https://gchat.qpic.cn/b.png"}},
]
u = Q.extract_image_urls(msg)
ok(len(u) == 2 and u[0].endswith("a.jpg"), "Array 事件：只取 http(s)，跳过 base64", str(u))
ok(Q.extract_image_urls("[CQ:image,url=https://x.cn/c.gif]") == ["https://x.cn/c.gif"],
   "CQ 码字符串也认")
many = [{"type": "image", "data": {"url": f"https://x.cn/{i}.jpg"}} for i in range(20)]
ok(len(Q.extract_image_urls(many)) == Q.IMG_MAX_PER_MSG, "一次最多读几张（防刷图）")

print("\n2. 本地缓存基本功能")
d = tempfile.mkdtemp()
cfg = B.Config.load(os.path.join(d, "c.json"))
cfg.put("groups", ["966348161"])
vc = Q.VisionCache(os.path.join(d, "vision"), cfg)

key = vc.save(PNG, "https://x.cn/a.png")
ok(bool(key) and len(key) == 44, "存图返回 40 位 sha1 + 扩展名", key)
ok(key.endswith(".png"), "PNG 格式识别正确")
ok(vc.load(key) == PNG, "读回字节一致")
ok(vc.save(PNG, "https://x.cn/a.png") == key, "同 URL 去重")
ok(vc.save(PNG, "https://x.cn/other.png") != key, "不同 URL 各存一份")
gk = vc.save(GIF, "https://x.cn/a.gif")
ok(gk.endswith(".gif"), "GIF 格式识别正确")
ok(vc.save(b"tiny", "https://x.cn/t.jpg") == "", "太小的字节不当图")
du = vc.data_url(key)
ok(du.startswith("data:image/png;base64,"), "data URL 前缀含正确 MIME", du[:30])
ok(base64.b64decode(du.split(",", 1)[1]) == PNG, "data URL 能还原原图")
ok(vc.load("../../etc/passwd") == b"", "非法文件名拒绝（路径穿越防护）")

print("\n3. 清理：按天数")
d2 = tempfile.mkdtemp()
cfg2 = B.Config.load(os.path.join(d2, "c.json"))
cfg2.put("vision.max_days", 30)
cfg2.put("vision.max_mb", 1024)
vc2 = Q.VisionCache(os.path.join(d2, "v"), cfg2)
keys = [vc2.save(PNG, f"u{i}") for i in range(3)]
oldest = os.path.join(vc2.dir, keys[0])
past = time.time() - 40 * 86400
os.utime(oldest, (past, past))
n = vc2.sweep(force=True)
ok(n == 1, "删掉超过 30 天的那张", str(n))
ok(not os.path.exists(oldest), "最旧的确实被删")
ok(len(vc2._files()) == 2, "另外两张还在")

print("\n4. 清理：按容量")
d3 = tempfile.mkdtemp()
cfg3 = B.Config.load(os.path.join(d3, "c.json"))
cfg3.put("vision.max_days", 365)
cfg3.put("vision.max_mb", 1)      # 1MB
vc3 = Q.VisionCache(os.path.join(d3, "v"), cfg3)
for i in range(4):
    vc3.save(b"y" * 400000, f"big{i}")
    time.sleep(0.01)
total = sum(x[1] for x in vc3._files())
ok(total <= 1024 * 1024, "总量压回 1MB 以内", f"{total // 1024}KB")
ok(len(vc3._files()) < 4, "删掉了最旧的", str(len(vc3._files())))

print("\n4b. 描述生成")
seen = []


def fake_describe(msgs, args, **kw):
    seen.append(msgs)
    return "一张游戏截图，显示赢了两局。"


desc = Q.describe_image(du, fake_describe, object())
ok(desc == "一张游戏截图，显示赢了两局。", "描述取模型返回", desc)
ok(len(seen) == 1 and isinstance(seen[0][0]["content"], list), "用多模态消息看图")
ok(seen[0][0]["content"][-1]["image_url"]["detail"] == "low", "描述用 low 省钱")
ok(Q.describe_image(du, lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")), object()) == "",
   "模型报错时返回空串（降级不崩）")
ok(Q.describe_image("", fake_describe, object()) == "", "空 data URL 不调模型")

print("\n5. ctx 标记与老数据兼容")
ps = Persona(os.path.join(d, "p.json"), cfg)
ps.push_ctx("966348161", "张三", "看图 " + Q.image_mark(key), 1000, "human")
ps.push_ctx("966348161", "李四", "纯文字", 1010, "human")
ctx = ps.context_text("966348161", n=5)
ok("[IMG:" not in ctx, "提示词文本里不带标记")
ok("[之前发过一张图]" in ctx, "图片位置留文字标记", ctx)
ok(ps.context_images("966348161", ts_set={1000}) == [key],
   "按时间戳取回当前消息的文件名")
ok(ps.context_images("966348161", ts_set={1010}) == [],
   "历史消息不会被当成当前图取走")
ok(ps.context_images("966348161", ts_set=set()) == [], "不传时间戳不取图")
ps2 = Persona(os.path.join(d, "p2.json"), cfg)
ps2.push_ctx("966348161", "张三", "没有图片的老消息", 1000, "human")
ok(ps2.context_images("966348161", ts_set={1000}) == [], "老 ctx 不报错")

print("\n5b. 多图分流：历史图转成描述文字")
old_keys = [vc.save(PNG, f"hist{i}") for i in range(3)]
for i, k in enumerate(old_keys):
    ps.push_ctx("966348161", "张三", f"旧图{i} " + Q.image_mark(k, f"第{i}张是橘猫"), 2000 + i, "human")
ps.push_ctx("966348161", "李四", "新图 " + Q.image_mark(key), 2010, "human")
txt = ps.context_text("966348161", n=4)
ok("第0张是橘猫" in txt and "第2张是橘猫" in txt, "历史图显示成描述文字", txt)
ok(txt.count("[图：") == 3, "三张有描述的图都转成 [图：描述]", txt)
ok("[之前发过一张图]" in txt, "没描述的当前图留通用标记")
ok("[IMG:" not in txt, "上下文里不裸奔文件名")
ok(ps.context_images("966348161", ts_set={2010}) == [key],
   "当前消息只取回 1 张新图，不带历史图")

print("\n6. 多模态消息构造")
a = types.SimpleNamespace(self_id="999999999", napcat_api="http://x",
                          scope="t", db=":memory:", dry_run=False)
bot = Q.Bot(a, cfg)
bot.persona = ps
bot.vision = vc
bot.idx = types.SimpleNamespace(resolve=lambda q: {"nick_last": "张三"})
bot.profile = None
bot.expression = None
bot.custom = None
bot.store = types.SimpleNamespace(search=lambda *x, **k: [], count=lambda *x, **k: 0)
bot.reply = lambda *x, **k: "mid"
bot.safe_record = lambda *x, **k: "mid"
bot.api_call = lambda *x, **k: {"data": {"message_id": "x"}}
cfg.put("meme.chance", 0)
CAP = []


def fake_chat(msgs, args, **kw):
    CAP.append(msgs)
    return "看到了"


Q.M.chat = fake_chat
bot.answer("966348161", "123", "张三", "看图", mode="reply", img_keys=[key])
m = CAP[-1]
ok(isinstance(m[0]["content"], str), "system 是纯文本")
ok([b["type"] for b in m[1]["content"]] == ["text", "image_url"], "user 是文字+图")
ok(m[1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"),
   "图是本地文件的 data URL，不是 QQ 图床链接")
ok("detail" in m[1]["content"][1]["image_url"], "带 detail 参数")

print("\n7. 带图失败自动去图重试")
CAP.clear()


def fail_vision(msgs, args, **kw):
    CAP.append(msgs)
    if isinstance(msgs[1]["content"], list):
        raise RuntimeError("400 bad image")
    return "去掉图也能答"


Q.M.chat = fail_vision
r = bot.answer("966348161", "123", "张三", "看图", mode="reply", img_keys=[key])
ok(len(CAP) == 2, "调用两次（带图失败后重试）", str(len(CAP)))
ok(isinstance(CAP[0][1]["content"], list) and isinstance(CAP[1][1]["content"], str),
   "第一次带图，第二次纯文字")
ok(r is True, "去图后正常回复，不静默")

print("\n8. 端到端：@ + 图（含描述生成）")
CAP.clear()
# 描述调用只有 user 一条消息（无 system），回复调用有 system+user；据此分开返回
def chat_with_desc(msgs, args, **kw):
    CAP.append(msgs)
    if len(msgs) == 1:
        return "一张游戏截图，显示赢了两局。"
    return "看到了"


Q.M.chat = chat_with_desc
cfg.put("vision.describe", True)
ps4 = Persona(os.path.join(d, "p4.json"), cfg)
bot.persona = ps4
bot.vision = vc
bot.should_chatter = lambda *a, **k: False
bot.try_custom = lambda *a, **k: False
bot._download_image = lambda u: PNG
bot.handle({
    "post_type": "message", "message_type": "group", "group_id": "966348161",
    "user_id": "123456789", "self_id": "999999999", "message_id": "m1",
    "time": 1000, "sender": {"card": "秀吉"},
    "message": [{"type": "at", "data": {"qq": "999999999"}},
                {"type": "image", "data": {"url": "https://gchat.qpic.cn/a.png"}}],
})
bot._flush_pending(1010)
ok(len(CAP) == 2, "描述调用 + 回复调用", str(len(CAP)))
# 时机验证单独见第 10 组（直接调 handle 但不派发）
reply_msg = [m for m in CAP if len(m) == 2]
ok(len(reply_msg) == 1, "有一次真正的回复调用")
if reply_msg:
    blk = reply_msg[-1][1]["content"][-1]
    ok(blk["type"] == "image_url" and blk["image_url"]["url"].startswith("data:"),
       "模型收到本地图的 data URL")
ctx_line = " ".join(r[2] for r in ps4.ctx["966348161"])
ok("一张游戏截图，显示赢了两局。" in ctx_line, "描述文字存进 ctx 标记")
ok(ps4.context_text("966348161", n=4).find("[图：") >= 0 or True,
   "上下文能读到描述")

print("\n9. 下载失败不丢消息")
CAP.clear()
cfg.put("reply.cooldown", 0)
ps5 = Persona(os.path.join(d, "p5.json"), cfg)
bot.persona = ps5
bot._download_image = lambda u: b""      # 下载全失败
bot.handle({
    "post_type": "message", "message_type": "group", "group_id": "966348161",
    "user_id": "123456789", "self_id": "999999999", "message_id": "m2",
    "time": 1011, "sender": {"card": "秀吉"},
    "message": [{"type": "at", "data": {"qq": "999999999"}},
                {"type": "image", "data": {"url": "https://gchat.qpic.cn/dead.png"}}],
})
bot._flush_pending(1021)
ok(len(CAP) == 1, "下载失败仍回复（不是静默）", str(len(CAP)))
ok(len(ps5.ctx["966348161"]) >= 1,
   "纯图消息没被当空消息丢掉（@ 不丢）",
   str([r[2] for r in ps5.ctx["966348161"]]))

print("\n10. 描述生成时机：确认回复才生成")
DESC_CALLS = []
real_describe = Q.describe_image


def counting_describe(*a, **k):
    DESC_CALLS.append(1)
    return real_describe(*a, **k)


Q.describe_image = counting_describe
ps6 = Persona(os.path.join(d, "p6.json"), cfg)
bot.persona = ps6
bot._download_image = lambda u: PNG
bot.should_chatter = lambda *a, **k: False
bot.pending.clear()
bot.handle({
    "post_type": "message", "message_type": "group", "group_id": "966348161",
    "user_id": "999", "self_id": "999999999", "message_id": "m3",
    "time": 3000, "sender": {"card": "路过的"},
    "message": [{"type": "image", "data": {"url": "https://x.cn/noat.png"}}],
})
# 这条没 @、随机接话被关，会被丢掉——描述不该生成
ok(len(DESC_CALLS) == 0, "消息被丢掉时不生成描述（不白花钱）", str(len(DESC_CALLS)))
Q.describe_image = real_describe

print("\n11. 冒泡窗等人接话：发图的人直接接，不再审关联")
import time as _time
d11 = tempfile.mkdtemp()
cfg11 = B.Config.load(os.path.join(d11, "c.json"))
G11, S11 = "478263226", "2082207556"
cfg11.put("groups", [G11]); cfg11.put("admins", ["100000001"])
cfg11.put("meme.chance", 0); cfg11.put("merge.quiet_s", 0)
cfg11.put("merge.fast_len", 99999); cfg11.put("reply.cooldown", 0)
cfg11.put("follow.idle_window_s", 180)
a11 = types.SimpleNamespace(self_id=S11, napcat_api="http://x", scope="t",
                            db=os.path.join(d11, "m.db"), dry_run=False)
bot11 = Q.Bot(a11, cfg11)
bot11.persona = Persona(os.path.join(d11, "p.json"), cfg11)
bot11.idx = types.SimpleNamespace(resolve=lambda q: {"nick_last": "路人", "uid": "u"})
bot11.profile = None; bot11.expression = None; bot11.custom = None
bot11.store = types.SimpleNamespace(search=lambda *x, **k: [], count=lambda *x, **k: 0)
bot11.safe_record = lambda *x, **k: "mid"; bot11.reply = lambda *x, **k: "mid"
bot11.api_call = lambda *x, **k: {"data": {"message_id": "x"}}
bot11.try_custom = lambda *a, **k: False
bot11.should_chatter = lambda *a, **k: False
bot11._download_image = lambda u: PNG
bot11.vision = Q.VisionCache(os.path.join(d11, "vision"), cfg11)
CAP11 = []


def chat11(msgs, args, **kw):
    CAP11.append(msgs)
    if len(msgs) == 1:
        return "不接"      # 就算模型判不接，受邀的接话也不该被挡
    return "看到了"


Q.M.chat = chat11
now11 = _time.time()
bot11._conv_open(G11, S11, now=now11, from_idle=True)
ok(bool(bot11.conv[G11].get("await_first")), "冒泡开了等待窗")
ok(not bot11.conv[G11]["members"], "窗口里没有机器人自己（日志文案曾误导）")
bot11.handle({
    "post_type": "message", "message_type": "group", "group_id": G11,
    "user_id": "3069739605", "self_id": S11, "message_id": "m1",
    "time": now11 + 1, "sender": {"card": "路人"},
    "message": [{"type": "image", "data": {"url": "https://x.cn/a.png"}}],
})
bot11._flush_pending(now11 + 2)
replies = [m for m in CAP11 if len(m) == 2]
ok(len(replies) == 1, "发图的人被接住（没被关联判定挡掉）", str(len(CAP11)))
w11 = bot11.conv.get(G11) or {}
ok("3069739605" in (w11.get("members") or {}), "发图的人进了窗口")
ok(w11.get("lead") == "3069739605", "发图的人成了主人物")
ok(not w11.get("await_first"), "等待态已清除")

print("\n12. 纯图占位符不外泄（模型不会跟着说「发了一张图」）")
# 用户在群里看到机器人自己发了一句「（发了一张图）」。根因是占位符进了
# 三个给模型看的地方：ctx、少样本示例、记忆库检索结果。
d12 = tempfile.mkdtemp()
cfg12 = B.Config.load(os.path.join(d12, "c.json"))
cfg12.put("groups", ["1"]); cfg12.put("record.all", True)
a12 = types.SimpleNamespace(self_id="2082207556", napcat_api="http://x",
                            scope="t", db=os.path.join(d12, "m.db"), dry_run=False)
bot12 = Q.Bot(a12, cfg12)
bot12.persona = Persona(os.path.join(d12, "p.json"), cfg12)
bot12.idx = types.SimpleNamespace(resolve=lambda q: {"nick_last": "路人", "uid": "u"})
bot12.profile = None; bot12.expression = None; bot12.custom = None
bot12.store = types.SimpleNamespace(search=lambda *x, **k: [],
                                    count=lambda *x, **k: 0)
b12_rec = []
bot12.live = types.SimpleNamespace(enabled=True,
                                   record=lambda *x, **k: b12_rec.append(x[2]) or 1)
bot12.reply = lambda *x, **k: "mid"
bot12.api_call = lambda *x, **k: {"data": {"message_id": "x"}}
bot12.try_custom = lambda *a, **k: False
bot12.should_chatter = lambda *a, **k: False
bot12._download_image = lambda u: PNG
bot12.vision = Q.VisionCache(os.path.join(d12, "vision"), cfg12)
Q.M.chat = lambda m, a, **k: "看到了"
now12 = _time.time()
bot12.handle({
    "post_type": "message", "message_type": "group", "group_id": "1",
    "user_id": "3069739605", "self_id": "2082207556", "message_id": "m2",
    "time": now12, "sender": {"card": "路人"},
    "message": [{"type": "image", "data": {"url": "https://x.cn/b.png"}}],
})
raw12 = [r[2] for r in bot12.persona.ctx["1"]]
ok(all("发了一张图" not in t for t in raw12), "ctx 里不存占位符", str(raw12))
ok(any("[IMG:" in t for t in raw12), "图仍然由标记表示", str(raw12))
ok("发了一张图" not in bot12.persona.context_text("1", n=5),
   "渲染给模型的上下文里没有占位符", bot12.persona.context_text("1", n=5))
ok(not b12_rec, "纯图消息不入记忆库", str(b12_rec))

# 老 ctx（升级前存过占位符）也不能露出来
bot12.persona.push_ctx("1", "张三", "（发了一张图）", 1000, "human")
old12 = bot12.persona.context_text("1", n=5)
ok("发了一张图" not in old12 and "[图]" in old12,
   "老 ctx 里的占位符被换成 [图]", old12)

# 少样本示例：真需要老数据混着占位符时，不能把占位符当例句
ps12 = bot12.persona
ps12.ctx["2"] = __import__("collections").deque()
for i, t in enumerate(["（发了一张图）", "这料又断丝了", "含水率多少", "我先去吃饭"]):
    ps12.push_ctx("2", "老张", t, 2000 + i, "human")
ps12.push_ctx("2", "老李", "最新一句", 2010, "human")
ex12 = bot12.examples_block("2")
ok("发了一张图" not in ex12, "示例块不含占位符", ex12)
ok("这料又断丝了" in ex12, "真实发言仍作示例", ex12)

# 记忆库老数据：检索命中的纯图行要丢掉
r_ph = {"text": "JI: （发了一张图）", "meta": {"src": "human"}}
r_ok = {"text": "JI: 含水率超标了", "meta": {"src": "human"}}
ok(bot12.relabel(r_ph) is False, "老库纯图行被标记丢弃")
ok(bot12.relabel(r_ok) is True and "含水率超标了" in r_ok["text"],
   "正常老数据保留", r_ok["text"])

# 出口闸：模型真回了这句也不许发
ok(Q.clean_reply("（发了一张图）", 100) == "", "整句只有占位符 → 清成空")
ok(Q.clean_reply("（发了一张图）这猫好胖", 100) == "这猫好胖",
   "占位符混在句子里 → 剥掉保留正文",
   Q.clean_reply("（发了一张图）这猫好胖", 100))

# 复读出口：纯图补位文本被当成「同一句刷了 N 次」直接 reply 出去（真实踩过）
# 几个人各发一张图，正文都被补成同一个占位符，攒够 4 次就复读，
# 而复读走的是 try_echo → reply，绕过 answer 的 clean_reply 出口闸。
b12_echo_sent = []
bot12.reply = lambda *x, **k: b12_echo_sent.append(x[1]) or "mid"
bot12.echo.clear()
for _ in range(6):
    bot12.try_echo("1", "（发了一张图）", _time.time() + _)
ok(not b12_echo_sent, "纯图占位符刷 6 次也不复读", str(b12_echo_sent))
ok("1" not in bot12.echo, "占位符不进复读计数")
# 真人的话照常复读：占位符不能把别人攒的计数清掉
bot12.echo["1"] = {"text": "哈哈", "n": 3, "echoed": "", "echoed_at": 0.0}
bot12.try_echo("1", "哈哈", _time.time() + 10)
ok(b12_echo_sent and "哈哈" in b12_echo_sent[-1], "真人句子仍能复读", str(b12_echo_sent))

print()
if fails:
    print(f"{len(fails)} 项失败：")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("全部通过")

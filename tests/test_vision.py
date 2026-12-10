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
cfg.put("groups", ["751244359"])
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

print("\n5. ctx 标记与老数据兼容")
ps = Persona(os.path.join(d, "p.json"), cfg)
ps.push_ctx("751244359", "张三", "看图 " + Q.image_mark(key), 1000, "human")
ps.push_ctx("751244359", "李四", "纯文字", 1010, "human")
ctx = ps.context_text("751244359", n=5)
ok("[IMG:" not in ctx, "提示词文本里不带标记")
ok("[之前发过一张图]" in ctx, "图片位置留文字标记", ctx)
ok(ps.context_images("751244359", ts_set={1000}) == [key],
   "按时间戳取回当前消息的文件名")
ok(ps.context_images("751244359", ts_set={1010}) == [],
   "历史消息不会被当成当前图取走")
ok(ps.context_images("751244359", ts_set=set()) == [], "不传时间戳不取图")
ps2 = Persona(os.path.join(d, "p2.json"), cfg)
ps2.push_ctx("751244359", "张三", "没有图片的老消息", 1000, "human")
ok(ps2.context_images("751244359", ts_set={1000}) == [], "老 ctx 不报错")

print("\n5b. 多图分流：历史图只留文字标记")
old_keys = [vc.save(PNG, f"hist{i}") for i in range(3)]
for i, k in enumerate(old_keys):
    ps.push_ctx("751244359", "张三", f"旧图{i} " + Q.image_mark(k), 2000 + i, "human")
ps.push_ctx("751244359", "李四", "新图 " + Q.image_mark(key), 2010, "human")
txt = ps.context_text("751244359", n=4)
ok(txt.count("[之前发过一张图]") == 4, "四条消息里的图都转成文字标记", txt)
ok("[IMG:" not in txt, "上下文里不裸奔文件名")
ok(ps.context_images("751244359", ts_set={2010}) == [key],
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
bot.answer("751244359", "123", "张三", "看图", mode="reply", img_keys=[key])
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
r = bot.answer("751244359", "123", "张三", "看图", mode="reply", img_keys=[key])
ok(len(CAP) == 2, "调用两次（带图失败后重试）", str(len(CAP)))
ok(isinstance(CAP[0][1]["content"], list) and isinstance(CAP[1][1]["content"], str),
   "第一次带图，第二次纯文字")
ok(r is True, "去图后正常回复，不静默")

print("\n8. 端到端：@ + 图")
CAP.clear()
Q.M.chat = fake_chat
ps4 = Persona(os.path.join(d, "p4.json"), cfg)
bot.persona = ps4
bot.vision = vc
bot.should_chatter = lambda *a, **k: False
bot.try_custom = lambda *a, **k: False
bot._download_image = lambda u: PNG
bot.handle({
    "post_type": "message", "message_type": "group", "group_id": "751244359",
    "user_id": "123456789", "self_id": "999999999", "message_id": "m1",
    "time": 1000, "sender": {"card": "秀吉"},
    "message": [{"type": "at", "data": {"qq": "999999999"}},
                {"type": "image", "data": {"url": "https://gchat.qpic.cn/a.png"}}],
})
bot._flush_pending(1010)
ok(len(CAP) == 1, "@ + 图正常走模型", str(len(CAP)))
if CAP:
    blk = CAP[-1][1]["content"][-1]
    ok(blk["type"] == "image_url" and blk["image_url"]["url"].startswith("data:"),
       "模型收到本地图的 data URL")
ok("[IMG:" in ps4.ctx["751244359"][-2][2], "ctx 存文件名标记")

print("\n9. 下载失败不丢消息")
CAP.clear()
cfg.put("reply.cooldown", 0)
ps5 = Persona(os.path.join(d, "p5.json"), cfg)
bot.persona = ps5
bot._download_image = lambda u: b""      # 下载全失败
bot.handle({
    "post_type": "message", "message_type": "group", "group_id": "751244359",
    "user_id": "123456789", "self_id": "999999999", "message_id": "m2",
    "time": 1011, "sender": {"card": "秀吉"},
    "message": [{"type": "at", "data": {"qq": "999999999"}},
                {"type": "image", "data": {"url": "https://gchat.qpic.cn/dead.png"}}],
})
bot._flush_pending(1021)
ok(len(CAP) == 1, "下载失败仍回复（不是静默）", str(len(CAP)))
ok(any("（发了一张图）" in r[2] for r in ps5.ctx["751244359"]),
   "纯图占位保证 @ 不丢")

print()
if fails:
    print(f"{len(fails)} 项失败：")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("全部通过")

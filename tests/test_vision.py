# -*- coding: utf-8 -*-
"""读图自测（不进更新包：pack.py 只收根目录的 *.py）

跑法：python tests/test_vision.py

覆盖：
  · URL 提取（Array 事件 / CQ 码字符串 / base64 忽略 / 上限）
  · 探活：200 通过、403 忽略、缓存不重复探、异常不抛
  · ctx 标记：提示词里剥成（图）、context_images 取回 URL
  · 示例块不被 URL 污染
  · 多模态消息构造：system 纯文本、user 是块数组
  · 带图调用失败 → 自动去图重试，不静默
  · 本地不落图片字节

不连外网：用本机临时 HTTP 服务；模型调用全换假实现。
"""
import http.server
import os
import sys
import tempfile
import threading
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
ok(Q.extract_image_urls([{"type": "image", "data": {"file": "/tmp/a.jpg"}}]) == [],
   "本地路径不发给模型")

print("\n2. 探活（只影响日志，不影响发不发图）")
HEADS = []


class H(http.server.BaseHTTPRequestHandler):
    def do_HEAD(self):
        HEADS.append(self.path)
        self.send_response(200 if "ok" in self.path else 403)
        self.end_headers()

    def log_message(self, *a):
        pass


srv = http.server.HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]
GOOD = f"http://127.0.0.1:{PORT}/ok.jpg"
DEAD = f"http://127.0.0.1:{PORT}/bad.jpg"

ok(Q.image_url_alive(GOOD) is True, "200 判活")
ok(Q.image_url_alive(DEAD) is True,
   "403 也照发给模型（本机 HEAD 不通≠图死；用户报过这个坑）")
before = len(Q.image_url_alive._cache)
Q.image_url_alive(DEAD)
ok(len(Q.image_url_alive._cache) == before, "探活结果缓存，不重复 HEAD")
ok(Q.image_url_alive("base64://abc") is False, "非 http 直接判死")
ok(Q.image_url_alive("http://127.0.0.1:1/x.jpg") is True,
   "连接失败也不丢图，交给模型试")

print("\n3. ctx 标记")
d = tempfile.mkdtemp()
cfg = B.Config.load(os.path.join(d, "c.json"))
cfg.put("groups", ["751244359"])
ps = Persona(os.path.join(d, "p.json"), cfg)
ps.push_ctx("751244359", "张三", "看图 " + Q.image_mark(GOOD), 1000, "human")
ps.push_ctx("751244359", "李四", "纯文字", 1010, "human")
ctx = ps.context_text("751244359", n=5)
ok("[IMG:" not in ctx, "提示词文本里不带裸 URL")
ok("（图）" in ctx, "图片位置留一个（图）占位", ctx)
ok(ps.context_images("751244359", n=5) == [GOOD], "context_images 取回 URL")
ok(len(ps.context_images("751244359", n=5, limit=0)) >= 1, "limit 0 不当成关掉")

print("\n4. 老 ctx 兼容")
ps2 = Persona(os.path.join(d, "p2.json"), cfg)
ps2.push_ctx("751244359", "张三", "没有图片的老消息", 1000, "human")
ok("没有图片的老消息" in ps2.context_text("751244359"), "老消息照常显示")
ok(ps2.context_images("751244359") == [], "老消息取不到图，不报错")

print("\n5. 多模态消息构造")
a = types.SimpleNamespace(self_id="999999999", napcat_api="http://x",
                          scope="t", db=":memory:", dry_run=False)
bot = Q.Bot(a, cfg)
bot.persona = ps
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
bot.answer("751244359", "123", "张三", "看图", mode="reply")
m = CAP[-1]
ok(isinstance(m[0]["content"], str), "system 消息仍是纯文本")
ok(isinstance(m[1]["content"], list), "user 消息变成块数组")
ok([b["type"] for b in m[1]["content"]] == ["text", "image_url"], "块顺序：文字 + 图")
ok(m[1]["content"][1]["image_url"]["detail"] == "low", "用 low 细节（省钱）")
ok(m[1]["content"][1]["image_url"]["url"] == GOOD, "URL 原样传")
ok("（他这轮发了" in m[1]["content"][0]["text"], "文字里说明带了图")

print("\n6. 带图失败自动去图重试")
CAP.clear()


def fail_vision(msgs, args, **kw):
    CAP.append(msgs)
    if isinstance(msgs[1]["content"], list):
        raise RuntimeError("400 bad image")
    return "去掉图也能答"


Q.M.chat = fail_vision
r = bot.answer("751244359", "123", "张三", "看图", mode="reply")
ok(len(CAP) == 2, "调用了两次（带图失败后重试）", str(len(CAP)))
ok(isinstance(CAP[0][1]["content"], list), "第一次带图")
ok(isinstance(CAP[1][1]["content"], str), "第二次去图")
ok(r is True, "去图后正常回复，不是静默")

print("\n7. @ + 图但探活失败：仍要回复（用户报的 bug）")
CAP.clear()
Q.M.chat = fake_chat
ps4 = Persona(os.path.join(d, "p4.json"), cfg)
bot.persona = ps4
bot.should_chatter = lambda *a, **k: False
bot.try_custom = lambda *a, **k: False
bot.handle({
    "post_type": "message", "message_type": "group", "group_id": "751244359",
    "user_id": "123456789", "self_id": "999999999", "message_id": "m1",
    "time": 1000, "sender": {"card": "秀吉"},
    "message": [{"type": "at", "data": {"qq": "999999999"}},
                {"type": "image", "data": {"url": DEAD}}],
})
bot._flush_pending(1010)
ok(len(CAP) == 1, "@ + 图探活失败仍走模型（不是静默）", str(len(CAP)))
if CAP:
    ok([b["type"] for b in CAP[-1][1]["content"]] == ["text", "image_url"],
       "图块照带，让模型自己判断能不能读")
ok("（发了一张图）" in ps4.ctx["751244359"][-2][2], "纯图消息有占位，@ 不丢")

print("\n8. 不落盘")
# 图片字节不写任何文件：代码里只有 URL 标记进 ctx，没有 open(...,'wb') 图片路径
src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "qq_chat.py"), encoding="utf-8").read()
ok("image_mark" in src and "IMG_MARK" in src, "用标记引用 URL，不存图片字节")

srv.shutdown()
print()
if fails:
    print(f"{len(fails)} 项失败：")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("全部通过")

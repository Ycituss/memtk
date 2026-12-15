# -*- coding: utf-8 -*-
"""1.21.0 webhook：外部 POST 往指定群发文字/图片，每群一个 token。

跑法：python tests/test_webhook.py

不连网、不连 NapCat：Config 用临时文件，Bot 的底层发送全换假实现，
Handler 用假对象直接调 _webhook（不真起 HTTP 服务）。覆盖：
  · 配置：tokens 校验（非法群号/空 token 剔除）、token 反查群号、base_url 校验
  · 命令：私聊生成/列表脱敏/删除/开关、群里不许生成、完整 URL、地址设置
  · 端点：token 鉴权、JSON 解析、文字/图片参数校验、入队
  · 投递：文字、图片 URL/base64/data URL、下载失败跳过、开关关闭丢弃
"""
import base64
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QQ_TZ_OFFSET", "8")

import bot_admin as A
import bot_config as B
import qq_chat as Q

GID = "751244359"
SELF = "999999999"
ADMIN = "100000001"
TOKEN = "testtoken123"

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
cfg.put("admins", [ADMIN])
cfg.put("record.enabled", False)
cfg.put("meme.enabled", False)
cfg.put("webhook.enabled", True)
cfg.put("webhook.tokens", {GID: TOKEN})

print("\n1. 配置：token 反查与校验")
ok(cfg.webhook_gid(TOKEN) == GID, "token → 群号")
ok(cfg.webhook_gid("不存在") == "", "无效 token → 空")
c2 = B.Config.load(os.path.join(tempfile.mkdtemp(), "c.json"))
c2.put("webhook.tokens", {"bad": "x", GID: "", "12345678": "ok"})
try:
    c2.validate()
    clean = c2.get("webhook.tokens")
    ok(clean == {"12345678": "ok"}, "非法群号/空 token 被剔除", str(clean))
except B.ConfigError as e:
    ok(set(c2.get("webhook.tokens")) == {"12345678"}, "非法项剔除并报错", str(e))

print("\n1b. 配置：base_url 校验")
c3 = B.Config.load(os.path.join(tempfile.mkdtemp(), "c.json"))
c3.put("webhook.base_url", "https://hook.example.com/")
c3.validate()
ok(c3.get("webhook.base_url") == "https://hook.example.com", "base_url 去尾斜杠",
   str(c3.get("webhook.base_url")))
c4 = B.Config.load(os.path.join(tempfile.mkdtemp(), "c.json"))
c4.put("webhook.base_url", "hook.example.com")
try:
    c4.validate()
except B.ConfigError:
    pass
ok(not c4.get("webhook.base_url"), "非法 base_url 被清空", str(c4.get("webhook.base_url")))

print("\n2. 管理命令")
ad = A.Admin(cfg, os.path.join(d, "c.json"))
r = ad.run(ADMIN, "#webhook 列表", private=True)
ok("751244359" in r and TOKEN not in r, "列表有群号、不泄明文 token", r)
r = ad.run(ADMIN, "#webhook 生成 751244359", private=False, gid=GID)
ok("只接受私聊" in r, "群里生成被拒", r)
# 未设 base_url：生成只给相对路径
cfg.put("webhook.base_url", "")
r = ad.run(ADMIN, "#webhook 生成 751244359", private=True)
ok(f"URL：/webhook/" in r, "未设地址时给相对路径", r)
new_tok = ""
for line in r.splitlines():
    if "token：" in line:
        new_tok = line.split("token：", 1)[1].strip()
ok(len(new_tok) > 10 and new_tok != TOKEN, "私聊生成新 token", r)
ok(cfg.webhook_gid(new_tok) == GID, "新 token 生效，旧的已换")
# 设了 base_url：生成给完整 URL
r = ad.run(ADMIN, "#设置 webhook地址 https://hook.example.com", private=True)
ok("→ https://hook.example.com" in r, "设置公网地址命令可用", r)
r = ad.run(ADMIN, "#webhook 生成 751244359", private=True)
ok(f"URL：https://hook.example.com/webhook/" in r, "生成给完整 URL", r)
full_tok = ""
for line in r.splitlines():
    if line.startswith("URL："):
        full_tok = line.split("/webhook/", 1)[1].strip()
ok(full_tok == cfg.webhook_tokens()[GID], "完整 URL 里的 token 与配置一致", r)
r = ad.run(ADMIN, "#设置 webhook地址 hook.example.com", private=True)
ok("要以 http" in r and cfg.get("webhook.base_url") == "https://hook.example.com",
   "非法地址设置被拒、原值保留", r + " | " + str(cfg.get("webhook.base_url")))
cfg.put("webhook.base_url", "https://hook.example.com")
ok(ad.run(ADMIN, "#webhook 删除 751244359", private=True) and
   not cfg.webhook_tokens(), "删除 token")
cfg.put("webhook.tokens", {GID: TOKEN})
ok("已开启" in ad.run(ADMIN, "#webhook 开", private=True), "开")
ok("已关闭" in ad.run(ADMIN, "#webhook 关", private=True), "关")
cfg.put("webhook.enabled", True)

print("\n3. Bot 与假发送")
a = types.SimpleNamespace(self_id=SELF, napcat_api="http://x", scope="test",
                          db=":memory:", dry_run=False)
bot = Q.Bot(a, cfg)
SENT: list = []
bot.submit = lambda ev: SENT.append(ev)
bot.send_segments = lambda gid_, segs: (SENT.append((gid_, segs)) or True)
# 一张只有颜色的小 PNG（1x1），用于 image 段测试
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg==")

print("\n4. 端点：鉴权 / 解析 / 入队")
Q.Handler.bot = bot
fake = types.SimpleNamespace(path="/webhook/" + TOKEN, headers={},
                             _buf=b"", sent=[], body=None)
fake._read_body = lambda: fake._buf
fake.send_response = lambda code: fake.sent.append(("code", code))
fake.send_header = lambda k, v: fake.sent.append((k, v))
fake.end_headers = lambda: None
fake.wfile = types.SimpleNamespace(write=lambda b: fake.sent.append(("body", b)))
hook = Q.Handler._webhook.__get__(fake, Q.Handler)
fake._json_reply = Q.Handler._json_reply.__get__(fake, Q.Handler)

SENT.clear()
fake._buf = '{"text":"你好"}'.encode()
hook(TOKEN)
ok(("code", 200) in fake.sent and len(SENT) == 1, "合法 token 文字入队", str(fake.sent))
ev = SENT[-1]
ok(ev.get("post_type") == "webhook_deliver" and ev.get("group_id") == GID,
   "事件带群号、走 webhook_deliver", str(ev))
ok(ev.get("text") == "你好" and ev.get("images") == [], "文字解出", str(ev))

SENT.clear(); fake.sent.clear()
fake._buf = b'{"text":"","image":"https://x/a.png"}'
hook(TOKEN)
ok(len(SENT) == 1 and SENT[-1]["images"] == ["https://x/a.png"], "image 单张归一到数组")

SENT.clear(); fake.sent.clear()
fake._buf = b'{"images":["a","b"]}'
hook(TOKEN)
ok(len(SENT) == 1 and SENT[-1]["text"] == "" and len(SENT[-1]["images"]) == 2,
   "images 多张")

for bad, label in [(b'{"text":"","images":[]}', "空内容"),
                   (b'{"text":"' + b"x" * 3000 + b'"}', "超长文字"),
                   (b'not json', "坏 JSON")]:
    SENT.clear(); fake.sent.clear()
    fake._buf = bad
    hook(TOKEN)
    codes = [v for k, v in fake.sent if k == "code"]
    ok(codes and codes[0] >= 400 and not SENT, f"{label} → 4xx 且不入队", str(codes))

SENT.clear(); fake.sent.clear()
hook("错误token")
codes = [v for k, v in fake.sent if k == "code"]
ok(codes and codes[0] == 401 and not SENT, "无效 token → 401", str(codes))

cfg.put("webhook.enabled", False)
SENT.clear(); fake.sent.clear()
fake._buf = b'{"text":"x"}'
hook(TOKEN)
codes = [v for k, v in fake.sent if k == "code"]
ok(codes and codes[0] == 503 and not SENT, "开关关 → 503", str(codes))
cfg.put("webhook.enabled", True)

print("\n5. 投递：文字 / 图片 / 失败跳过")
OUT: list = []
bot.send_segments = lambda gid_, segs: (OUT.append((gid_, segs)) or True)
bot._download_image = lambda u: PNG if "bad" not in u else b""

bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "text": "你好呀", "images": []})
ok(OUT and OUT[-1][0] == GID and OUT[-1][1][0]["data"]["text"] == "你好呀",
   "文字发到指定群", str(OUT[-1:] if OUT else []))

bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "text": "", "images": ["https://x/a.png"]})
segs = OUT[-1][1]
ok(len(segs) == 1 and segs[0]["type"] == "image" and
   segs[0]["data"]["file"].startswith("base64://"), "URL 图片转 base64 段", str(segs))

b64src = "base64://" + base64.b64encode(PNG).decode()
bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "text": "", "images": [b64src]})
ok(len(OUT[-1][1]) == 1 and OUT[-1][1][0]["type"] == "image", "base64:// 图片")

datasrc = "data:image/png;base64," + base64.b64encode(PNG).decode()
bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "text": "", "images": [datasrc]})
ok(len(OUT[-1][1]) == 1 and OUT[-1][1][0]["type"] == "image", "data URL 图片")

bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "text": "文字还在", "images": ["https://x/bad.png"]})
segs = OUT[-1][1]
ok(len(segs) == 1 and segs[0]["type"] == "text", "图片失败跳过、文字照发", str(segs))

before = len(OUT)
cfg.put("webhook.enabled", False)
bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "text": "x", "images": []})
ok(len(OUT) == before, "开关关闭丢弃投递")
cfg.put("webhook.enabled", True)

print()
if fails:
    print(f"失败 {len(fails)} 项：{fails}")
    sys.exit(1)
print("全部通过")

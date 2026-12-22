# -*- coding: utf-8 -*-
"""1.23.0 webhook：外部 POST 往指定群发文字/图片，每群一个 token，可标题可定时。

跑法：python tests/test_webhook.py

不连网、不连 NapCat：Config 用临时文件，Bot 的底层发送全换假实现，
Handler 用假对象直接调 _webhook（不真起 HTTP 服务）。覆盖：
  · 配置：tokens 校验（非法群号/空 token 剔除）、token 反查群号、base_url 校验
  · 命令：私聊生成/列表脱敏/删除/开关、群里不许生成、完整 URL、地址设置
  · 端点：鉴权、JSON 解析、content/images 校验、targetTime 解析与定时入队
  · 投递：文字/标题空行、图片 URL/base64/data URL、下载失败跳过、开关丢弃
"""
import base64
from datetime import datetime, timedelta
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

GID = "966348161"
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
ok("966348161" in r and TOKEN not in r, "列表有群号、不泄明文 token", r)
r = ad.run(ADMIN, "#webhook 生成 966348161", private=False, gid=GID)
ok("只接受私聊" in r, "群里生成被拒", r)
# 未设 base_url：生成只给相对路径
cfg.put("webhook.base_url", "")
r = ad.run(ADMIN, "#webhook 生成 966348161", private=True)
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
r = ad.run(ADMIN, "#webhook 生成 966348161", private=True)
ok(f"URL：https://hook.example.com/webhook/" in r, "生成给完整 URL", r)
full_tok = ""
for line in r.splitlines():
    if line.startswith("URL："):
        full_tok = line.split("/webhook/", 1)[1].strip()
ok(full_tok == cfg.webhook_tokens()[GID], "完整 URL 里的 token 与配置一致", r)
ok("#webhook 格式" in r, "生成提示引导去看格式指令", r)
ok("base64:..." not in r, "生成提示不再写裸 base64:...（误导写法已修）", r)
r = ad.run(ADMIN, "#设置 webhook地址 hook.example.com", private=True)
ok("要以 http" in r and cfg.get("webhook.base_url") == "https://hook.example.com",
   "非法地址设置被拒、原值保留", r + " | " + str(cfg.get("webhook.base_url")))
cfg.put("webhook.base_url", "https://hook.example.com")
ok(ad.run(ADMIN, "#webhook 删除 966348161", private=True) and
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

print("\n4b. 新参数：content / title / targetTime")
# content 正文 + 兼容旧名 text
SENT.clear(); fake.sent.clear()
fake._buf = '{"content":"新正文"}'.encode()
hook(TOKEN)
ok(len(SENT) == 1 and SENT[-1]["text"] == "新正文", "content 作正文入队", str(SENT))
SENT.clear(); fake.sent.clear()
fake._buf = '{"title":"标题","content":"正文"}'.encode()
hook(TOKEN)
ok(SENT[-1].get("title") == "标题" and SENT[-1]["text"] == "正文", "title 入队", str(SENT))
# content/images 至少一个（用 content 判定）
SENT.clear(); fake.sent.clear()
fake._buf = b'{"content":"","images":[]}'
hook(TOKEN)
codes = [v for k, v in fake.sent if k == "code"]
ok(codes and codes[0] >= 400 and not SENT, "content/images 都空 → 4xx", str(codes))

# targetTime 解析（纯函数，now 可注入）
now = datetime(2026, 12, 16, 9, 0, 0)
ok(Q.webhook_delay("20261216090500", now=now) == 300, "合法 targetTime → 300 秒")
ok(Q.webhook_delay("20261216085500", now=now) == -300, "已过时间点 → 负数(当立即发)")
for bad in ("", "2026121609000", "202612160900000", "abcdefghijklmn", "20261316090000"):
    ok(Q.webhook_delay(bad, now=now) is None, f"非法 targetTime 当没传：{bad}")

# 定时入队：未来时间点走 submit_later，不入即时队列
LATER: list = []
orig_later = bot.submit_later
bot.submit_later = lambda ev, delay: LATER.append((ev, delay))
SENT.clear(); fake.sent.clear()
future = (datetime.now() + timedelta(seconds=600)).strftime("%Y%m%d%H%M%S")
fake._buf = ('{"content":"定时正文","targetTime":"' + future + '"}').encode()
hook(TOKEN)
ok(not SENT and len(LATER) == 1, "未来 targetTime → 走定时、不即时入队", str((SENT, LATER)))
ok(500 <= LATER[0][1] <= 601, "定时延迟约 600 秒", str(LATER[0][1]))
ok(LATER[0][0]["text"] == "定时正文", "定时事件带正文", str(LATER[0][0]))
# 格式错 / 已过 → 立即入队
for bad in ("2026121609", "20200101000000"):
    SENT.clear(); fake.sent.clear(); LATER.clear()
    fake._buf = ('{"content":"立即","targetTime":"' + bad + '"}').encode()
    hook(TOKEN)
    ok(len(SENT) == 1 and not LATER, f"targetTime 无效/已过 → 立即发：{bad}",
       str((SENT, LATER)))
bot.submit_later = orig_later

print("\n5. 投递：文字 / 图片 / 失败跳过")
OUT: list = []
bot.send_segments = lambda gid_, segs: (OUT.append((gid_, segs)) or True)
bot._download_image = lambda u: PNG if "bad" not in u else b""

bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "text": "你好呀", "images": []})
ok(OUT and OUT[-1][0] == GID and OUT[-1][1][0]["data"]["text"] == "你好呀",
   "文字发到指定群", str(OUT[-1:] if OUT else []))

# title 空行规则
bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "title": "标题", "text": "正文", "images": []})
ok(OUT[-1][1][0]["data"]["text"] == "标题\n\n正文", "标题+正文 → 中间空一行",
   str(OUT[-1][1]))
bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "title": "", "text": "正文", "images": []})
ok(OUT[-1][1][0]["data"]["text"] == "正文", "标题为空 → 不空行", str(OUT[-1][1]))
bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "title": "只有标题", "text": "", "images": []})
ok(OUT[-1][1][0]["data"]["text"] == "只有标题", "只有标题无正文 → 不空行", str(OUT[-1][1]))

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

print("\n6. 正文 [@qq号] @ 成员（纯函数，离网）")
QQ1, QQ2 = "2799282971", "12345678"
seg = Q.webhook_at_segments(f"早上好 [@{QQ1}] 和 [@{QQ2}]", lambda q: True)
ok([s["type"] for s in seg] == ["text", "at", "text", "at"],
   "两个 @ 切段正确", str(seg))
ok(seg[1]["data"]["qq"] == QQ1 and seg[3]["data"]["qq"] == QQ2,
   "at 段带正确 qq", str(seg))
ok(seg[0]["data"]["text"] == "早上好 " and seg[2]["data"]["text"] == " 和 ",
   "方括号被吃掉、周围文字保留，无空尾段", str(seg))
seg = Q.webhook_at_segments(f"点名 [@{QQ1}] 和 [@{QQ2}]", lambda q: q == QQ1)
ok([s["type"] for s in seg] == ["text", "at", "text"]
   and seg[2]["data"]["text"] == " 和 ", "不在群里：整段丢掉不占位", str(seg))
seg = Q.webhook_at_segments(f"[@{QQ2}]", lambda q: False)
ok(seg == [], "纯 @ 且人不在群里：整条没内容可发", str(seg))
seg = Q.webhook_at_segments(f"只有 [@{QQ2}]", lambda q: False)
ok(len(seg) == 1 and seg[0]["data"]["text"] == "只有 ",
   "人不在群里：@ 消失但周围文字保留", str(seg))
ok(Q.webhook_at_segments("没有 at 的正文", lambda q: True) ==
   [{"type": "text", "data": {"text": "没有 at 的正文"}}], "无 @ 时行为不变")
ok(Q.webhook_at_segments("", lambda q: True) == [], "空正文 → 空段")
# 非法/过短的方括号数字不被当成 @（5~12 位）
ok(Q.webhook_at_segments("版本 [12] 和 [1]", lambda q: True) ==
   [{"type": "text", "data": {"text": "版本 [12] 和 [1]"}}], "短方括号数字不误认")

print("\n7. images 里的 [#编号] 表情包")
ok(Q.webhook_meme_stem("[#3114]") == "3114", "#编号 → stem")
ok(Q.webhook_meme_stem("[#3]") == "3", "个位编号也认")
ok(Q.webhook_meme_stem("https://x/a.png") == "", "URL 不当编号")
ok(Q.webhook_meme_stem("#3114") == "", "缺 [] 不认")
ok(Q.webhook_meme_stem("[#3114 ]") == "", "带空格不认（严格）")

# 走 fetch_meme → 读缓存 → base64 段；这里替掉 fetch_meme 让它产一个临时文件
import tempfile as _tf
_meme_file = os.path.join(_tf.mkdtemp(), "3114.webp")
with open(_meme_file, "wb") as f:
    f.write(PNG)
orig_fetch = bot.fetch_meme
bot.fetch_meme = lambda stem: _meme_file if stem == "3114" else ""
bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "text": "看这个", "images": ["[#3114]"]})
segs = OUT[-1][1]
ok(len(segs) == 2 and segs[0]["type"] == "text" and segs[1]["type"] == "image",
   "图文混排：文字 + 表情包", str([s["type"] for s in segs]))
ok(segs[1]["data"]["file"].startswith("base64://"), "表情包转 base64 段")

before = len(OUT)
bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "text": "", "images": ["[#9999]"]})
ok(len(OUT) == before, "编号全取不到且无文字：整条不投递")
bot.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                     "text": "", "images": ["[#9999]", "https://x/ok.png"]})
ok(len(OUT) == before + 1 and len(OUT[-1][1]) == 1
   and OUT[-1][1][0]["type"] == "image",
   "坏编号跳过、好图片照发", str([s["type"] for s in OUT[-1][1]]))
bot.fetch_meme = orig_fetch

print("\n8. webhook_member_in_group：拿到有效 user_id 才算在群")
calls = []
orig_api = bot.api_call
bot.api_call = lambda action, **kw: (
    calls.append((action, kw)) or {"data": {"user_id": str(kw["user_id"])}})
ok(bot.webhook_member_in_group(GID, QQ1) is True, "data.user_id 对上 → 在群")
ok(calls[-1][0] == "get_group_member_info"
   and calls[-1][1] == {"group_id": int(GID), "user_id": int(QQ1)},
   "调用 get_group_member_info 参数正确", str(calls[-1]))
bot.api_call = lambda action, **kw: {"retcode": 404, "status": "failed", "data": None}
ok(bot.webhook_member_in_group(GID, QQ1) is False, "data:null → 不在群")
bot.api_call = lambda action, **kw: None
ok(bot.webhook_member_in_group(GID, QQ1) is False, "网络失败/异常 → 不在群")
bot.api_call = orig_api

print("\n9. #webhook 格式 —— 独立发送格式指令")
# 群里、私聊都能看（不含明文 token）
fmt_g = ad.run(ADMIN, "#webhook 格式", gid=GID, private=False)
fmt_p = ad.run(ADMIN, "#webhook 格式", private=True)
ok(fmt_g and fmt_p and fmt_g == fmt_p, "格式指令群里私聊都返回、内容一致")
ok("POST" in fmt_p and "JSON" in fmt_p, "讲清 POST + JSON")
ok("data:image/png;base64" in fmt_p, "图片 base64 明确写 data:image/png;base64,...")
ok("裸 \"base64:...\" 不认" in fmt_p, "点明裸 base64:... 不支持")
ok("data:image/jpeg;base64" in fmt_p, "说明 jpg 等其他类型写法")
ok("https://example.com/a.png" in fmt_p, "给出图片 URL 写法")
ok("[#3114]" in fmt_p and "[@123456]" in fmt_p, "给出表情包与 @人写法")
ok("targetTime" in fmt_p and "YYYYMMDDHHMMSS" in fmt_p, "定时字段与格式说明")
ok("content" in fmt_p and "images" in fmt_p and "title" in fmt_p, "三个 body 字段齐全")
ok("≤2000 字" in fmt_p and "≤5 张图" in fmt_p, "字数/图片上限说明")
ok('"content":"主线更新了 [@123456] 快看"' in fmt_p, "给出可复制的图文例子")
# 别名都能命中
for kw in ("说明", "用法", "format", "help", "?"):
    ok(ad.run(ADMIN, f"#webhook {kw}", private=True) == fmt_p, f"别名 #{kw} 命中格式说明")
# 格式指令本身不含 token 明文
ok(TOKEN not in fmt_p, "格式说明不泄 token 明文")

print("\n10. 掉线缓存：失败入队 / 恢复补发 / 顺序 / 上限")
# 用独立的 Bot，outbox 指向临时目录，发送可控
d2 = tempfile.mkdtemp()
cfg2 = B.Config.load(os.path.join(d2, "c.json"))
cfg2.put("admins", [ADMIN])
cfg2.put("webhook.enabled", True)
cfg2.put("webhook.queue_enabled", True)
cfg2.put("webhook.replay_gap_s", 0)
cfg2.put("webhook.tokens", {GID: TOKEN})
a2 = types.SimpleNamespace(self_id=SELF, napcat_api="http://x", scope="test",
                           db=":memory:", dry_run=False)
b2 = Q.Bot(a2, cfg2)
ok(b2._wh_outbox_path.startswith(d2) and b2._wh_log_path.startswith(d2),
   "缓存/日志路径落在配置目录（/data），重启不丢")
SENT2: list = []
b2.send_segments = lambda gid_, segs: (SENT2.append((gid_, segs)) or True)
b2._download_image = lambda u: PNG
# 三条：前两条投递失败（掉线），第三条成功
b2.send_segments = lambda gid_, segs: False
b2.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                    "text": "掉线第一条", "images": [], "_ip": "1.2.3.4"})
b2.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                    "text": "掉线第二条", "images": [], "_ip": "1.2.3.4"})
ok(len(b2._wh_outbox) == 2, "投递失败 → 入缓存两条", str(len(b2._wh_outbox)))
ok(b2._wh_outbox[0]["text"] == "掉线第一条" and
   b2._wh_outbox[1]["text"] == "掉线第二条", "缓存按先后排队")
ok(b2._wh_outbox[0]["ip"] == "1.2.3.4", "缓存记下来源 IP")
# 落盘：新 Bot 读同一路径能读回
b2b = Q.Bot(a2, cfg2)
ok(len(b2b._wh_outbox) == 2 and b2b._wh_outbox[0]["text"] == "掉线第一条",
   "重启后从磁盘读回缓存", str(len(b2b._wh_outbox)))
# 恢复在线：逐条补发（每次 flush 只发一条）
b2.send_segments = lambda gid_, segs: (SENT2.append((gid_, segs)) or True)
b2.flush_webhook_outbox()
ok(len(b2._wh_outbox) == 1 and len(SENT2) == 1, "恢复后补发一条、出队一条",
   str((len(b2._wh_outbox), len(SENT2))))
ok(SENT2[0][1][0]["data"]["text"] == "掉线第一条", "补发的是最早那条（FIFO）")
b2.flush_webhook_outbox()
ok(not b2._wh_outbox and len(SENT2) == 2, "第二条补发后缓存清空")
ok(SENT2[1][1][0]["data"]["text"] == "掉线第二条", "第二条内容正确")
# 补发失败不再生出新副本：tries 增加、条数不变
b2.send_segments = lambda gid_, segs: False
b2.deliver_webhook({"post_type": "webhook_deliver", "group_id": GID,
                    "text": "又掉线", "images": []})
ok(len(b2._wh_outbox) == 1, "再次失败入队一条")
b2.flush_webhook_outbox()
ok(len(b2._wh_outbox) == 1 and b2._wh_outbox[0]["tries"] == 1,
   "补发失败只加 tries，不生副本", str(b2._wh_outbox))
# 条数上限
cfg2.put("webhook.queue_max", 2)
for i in range(5):
    b2.webhook_queue({"group_id": GID, "text": f"堆{i}", "images": []})
ok(len(b2._wh_outbox) == 2, "超过 queue_max 丢最老的", str(len(b2._wh_outbox)))
ok(b2._wh_outbox[0]["text"] == "堆3" and b2._wh_outbox[1]["text"] == "堆4",
   "保留最新两条")
# 开关关闭不入队
cfg2.put("webhook.queue_enabled", False)
b2.webhook_queue({"group_id": GID, "text": "不该缓存", "images": []})
ok(len(b2._wh_outbox) == 2, "queue_enabled=false 不入队")
cfg2.put("webhook.queue_enabled", True)

print("\n11. 请求日志：IP / 时间 / 内容 / 摘要不外泄 base64")
lg = tempfile.mkdtemp()
lp = os.path.join(lg, "webhook.log")
line = Q.webhook_line("标题", "正文内容", ["https://x/a.png", "data:image/png;base64," + "A" * 500],
                      GID, "5.6.7.8", "已受理：即时入队")
Q.webhook_log_line(lp, line)
with open(lp, encoding="utf-8") as f:
    logged = f.read()
ok("IP=5.6.7.8" in logged and f"群={GID}" in logged, "日志记下来源 IP 和群号")
ok("标题=标题" in logged and "正文=正文内容" in logged, "日志记下标题和正文")
ok("2026-" in logged or "2025-" in logged, "日志记下时间")
ok("A" * 500 not in logged and "data(image/png" in logged,
   "base64 只记摘要、不写全文（防撑爆日志）")
# XFF 反代取真实 IP
hdr = types.SimpleNamespace(get=lambda k: "9.9.9.9, 10.0.0.1" if k == "X-Forwarded-For" else "")
ok(Q.webhook_client_ip(hdr, ("127.0.0.1", 123)) == "9.9.9.9",
   "X-Forwarded-For 优先（反代后拿真实 IP）")
ok(Q.webhook_client_ip(types.SimpleNamespace(get=lambda k: ""), ("127.0.0.1", 123)) == "127.0.0.1",
   "没有 XFF 时回落 client_address")
# 轮转
big = lp
Q.webhook_log_line(big, "x" * 10, max_kb=16)
ok(os.path.exists(big), "日志文件持续追加")
Q.webhook_log_line(big, "y" * (16 * 1024 + 100), max_kb=16)
Q.webhook_log_line(big, "z" * 10, max_kb=16)
ok(os.path.exists(big + ".1"), "超上限轮转成 .1")

print("\n12. 管理命令：#webhook 待发 / 清缓存")
ad2 = A.Admin(cfg2, os.path.join(d2, "c.json"),
              on_webhook_queue=b2.webhook_outbox_status,
              on_webhook_clear=b2.webhook_outbox_clear)
r = ad2.run(ADMIN, "#webhook 待发", private=True)
ok("掉线缓存" in r and "待发" in r, "待发命令报条数", r)
r = ad2.run(ADMIN, "#webhook 清缓存", private=True)
ok("已清空" in r and not b2._wh_outbox, "清缓存命令清空队列", r)
ok("没有待发" in ad2.run(ADMIN, "#webhook 待发", private=True), "清空后再查为空")

print()
if fails:
    print(f"失败 {len(fails)} 项：{fails}")
    sys.exit(1)
print("全部通过")

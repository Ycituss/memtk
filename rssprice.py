# -*- coding: utf-8 -*-
"""「今日菜价」：把订阅 RSS 里的价格提醒汇总成一张卡片。

这个 RSS 不是价目表，而是**越线提醒**的流水：每条 item 说的是「你订阅的辣椒
菜价大于 20，当前出现 24」。所以「今天的菜价」得自己从流水里还原：

  · 同一作物会重复出现（各种线都提醒一次），按作物归并；
  · 只留每种作物的**最高价**（用户明确要求），并记下这个最高价是哪条、
    什么时候出现的；
  · 阈值（大于 20 / 等于 24）一起留着——它是「为什么提醒我」的依据，
    丢掉了只剩一个数字，看不出这张卡的意义。

出图不依赖 Pillow：imgcard 里有一张烤好的字模，见那边的说明。
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone

import imgcard as C

TZ = timezone(timedelta(hours=float(__import__("os").environ.get("QQ_TZ_OFFSET", "8"))))

ITEM_RE = re.compile(r"<item>(.*?)</item>", re.S)
FIELD_RE = {
    "title": re.compile(r"<title>(.*?)</title>", re.S),
    "desc": re.compile(r"<description>(.*?)</description>", re.S),
    "pub": re.compile(r"<pubDate>(.*?)</pubDate>", re.S),
}
NUM_RE = re.compile(r"当前出现\s*([0-9]+(?:\.[0-9]+)?)")
RULE_RE = re.compile(r"菜价(大于|等于|小于)\s*([0-9]+(?:\.[0-9]+)?)")
CROP_RE = re.compile(r"^(.+?)菜价提醒$")


def _txt(m, s: str) -> str:
    return html.unescape(m.group(1)).strip() if m else ""


def _pub(s: str) -> float:
    """RFC822 时间 → epoch。解析不了就记 0（排序靠后，不丢数据）。"""
    s = (s or "").strip()
    for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%a, %d %b %Y %H:%M:%S %z"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return 0.0


def parse(xml_text: str) -> list[dict]:
    """RSS 原文 → 每种作物一条（取最高价），按价格降序。

    返回项：{crop, price, rule, at, publisher, code, hits}
    """
    best: dict[str, dict] = {}
    for raw in ITEM_RE.findall(xml_text or ""):
        title = _txt(FIELD_RE["title"].search(raw), raw)
        desc = _txt(FIELD_RE["desc"].search(raw), raw)
        pub = _pub(_txt(FIELD_RE["pub"].search(raw), raw))
        m = CROP_RE.match(title)
        crop = (m.group(1) if m else title.replace("菜价提醒", "")).strip()
        if not crop:
            continue
        pm = NUM_RE.search(desc)
        if not pm:
            continue                     # 没有「当前」的条目不参与比价
        try:
            price = float(pm.group(1))
        except ValueError:
            continue
        rm = RULE_RE.search(desc)
        rule = f"{rm.group(1)} {rm.group(2)}" if rm else ""
        pub_name = ""
        mm = re.search(r"发布者[:：]\s*([^，,。\s]+)", desc)
        if mm:
            pub_name = mm.group(1)
        code = ""
        mc = re.search(r"星空码[:：]\s*([A-Za-z0-9]+)", desc)
        if mc:
            code = mc.group(1)

        cur = best.get(crop)
        if cur is None:
            best[crop] = {"crop": crop, "price": price, "rule": rule,
                          "at": pub, "publisher": pub_name, "code": code,
                          "hits": 1}
        else:
            cur["hits"] += 1
            # 只在「更高价」时替换阈值与时间：同一价格出现多次时，保留最早
            # 那次「越过阈值」的时刻更接近事实（后面的是重复提醒）。
            if price > cur["price"]:
                cur.update(price=price, rule=rule, at=pub,
                           publisher=pub_name or cur["publisher"],
                           code=code or cur["code"])
            elif price == cur["price"] and pub and (not cur["at"] or pub < cur["at"]):
                cur["at"] = pub
    out = list(best.values())
    out.sort(key=lambda x: (-x["price"], x["crop"]))
    return out


def _fmt_price(p: float) -> str:
    return str(int(p)) if abs(p - int(p)) < 1e-9 else f"{p:g}"


def latest(crops: list[dict]) -> float:
    return max((c["at"] for c in crops), default=0.0)


def codes_line(crops: list[dict]) -> str:
    """只给「能直接复制」的一行：作物-星空码。同一个人多作物时合并。"""
    pairs = [(c["crop"], c.get("code") or "") for c in crops if c.get("code")]
    if not pairs:
        return ""
    return "星空码：" + "  ".join(f"{n}={code}" for n, code in pairs)


def to_text(crops: list[dict], now: float | None = None) -> str:
    """纯文字版（画不出图时用，也是发图时的兜底）。"""
    if not crops:
        return "今日菜价：订阅里这段时间没有任何价格提醒。"
    ts = latest(crops) or (now or 0)
    head = "今日菜价"
    if ts:
        head += f"（更新 {datetime.fromtimestamp(ts, TZ):%m-%d %H:%M}）"
    lines = [head]
    for c in crops:
        # 阈值（大于 20 / 等于 24）不进正文：用户明确说它是无效信息。
        # 数据里仍然留着，只是不展示——排查「为什么提醒我」时还查得到。
        rule = ""   # noqa: F841  （保留变量说明口径，别用又删）
        code = f"  星空码 {c['code']}" if c.get("code") else ""
        lines.append(f"{c['crop']}  {_fmt_price(c['price'])} 元{code}")
    lines.append(f"共 {len(crops)} 种 · 每种取最高价 · 来源 xbgd.sanha2333.cn")
    return "\n".join(lines)


def render(crops: list[dict], now: float | None = None) -> bytes:
    """画一张价目卡，返回 PNG 字节。字模缺字时调用方应改用 to_text。"""
    W = 760
    PAD = 32
    ROW = 56
    header_h = 96
    rows_h = max(1, len(crops)) * ROW
    footer_h = 72
    H = header_h + rows_h + footer_h
    c = C.Canvas(W, H)

    # 顶部：标题 + 更新时间（右对齐）
    c.text(PAD, 62, "今日菜价", (28, 28, 31), bold=True)
    ts = latest(crops) or (now or 0)
    if ts:
        when = datetime.fromtimestamp(ts, TZ).strftime("更新 %m-%d %H:%M")
        c.text(W - PAD - c.width(when), 62, when, (140, 138, 132))
    c.fill(PAD, 78, W - PAD * 2, 2, (226, 224, 218))

    if not crops:
        c.text(PAD, header_h + 40, "这段时间没有任何价格提醒", (110, 108, 104))
    else:
        y = header_h
        for i, item in enumerate(crops):
            if i:
                c.fill(PAD + 8, y, W - PAD * 2 - 16, 1, (238, 236, 231))
            base = y + 38
            c.text(PAD, base, item["crop"], (44, 44, 48), bold=True)
            # 星空码是用户要「能复制」的数据，卡片上也得看得见；真正可复制的那份
            # 在随图发出的文字里（图片里的字选不中）。
            code = item.get("code") or ""
            if code:
                c.text(PAD + 150, base, code, (138, 136, 130))
            # 右侧两列各自右对齐：阈值贴右边，价格在它左边留出 24px 空隙。
            # 早先按「价格右边留 104px」估的宽度会和时间一挤就叠在一起。
            price = f"{_fmt_price(item['price'])} 元"
            c.text(W - PAD - c.width(price), base, price, (196, 92, 42), bold=True)
            y += ROW

    # 页脚：分隔线画在表格**下面**（原来按 H-footer_h 算，会在最后一行中间
    # 穿过，跟页脚文字挤在一起），文字再往下 44px。
    y_end = header_h + rows_h
    c.fill(PAD, y_end + 8, W - PAD * 2, 1, (226, 224, 218))
    foot = f"共 {len(crops)} 种 · 每种取最高价 · 来源 xbgd.sanha2333.cn"
    c.text(PAD, y_end + 52, foot, (150, 148, 143))
    return c.png()

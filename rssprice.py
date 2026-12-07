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
import time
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


def _pub(s: str, now: float | None = None) -> float:
    """RFC822 时间 → epoch。

    这个站有个坑：pubDate 尾巴写着 GMT，**内容却是北京时间**。按 UTC 解析，
    每条都会往后偏 8 小时（实测 16:14 的一条会变成次日 00:14，于是「档」全错，
    卡片上还会出现比现在更晚的时间）。

    所以按本地时区解析，再用「不许出现在未来」做一道校验：真按 UTC 写的站，
    解析出来会比现在晚 8 小时，超过 5 分钟就当 UTC 重算一次。两种写法都能对。
    """
    s = (s or "").strip()
    now = time.time() if now is None else now
    for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%a, %d %b %Y %H:%M:%S %z"):
        try:
            dt = datetime.strptime(s, fmt)
        except ValueError:
            continue
        local = dt.replace(tzinfo=TZ).timestamp()
        if local > now + 300:                  # 未来时间：说明它真是 UTC
            return dt.replace(tzinfo=timezone.utc).timestamp()
        return local
    return 0.0


def slot_start(now: float | None = None) -> tuple[float, str]:
    """当前这一档的起点，以及它的叫法。

    菜价每日 12:00 / 20:00 清零，所以「这一档」的定义是：
        12:00 ≤ 现在 < 20:00  → 今天 12:00 之后
        20:00 ≤ 现在          → 今天 20:00 之后
        00:00 ≤ 现在 < 12:00  → 昨天 20:00 之后（跨零点还是同一档）
    返回 (起点 epoch, "12:00 后" / "20:00 后")。
    """
    now = time.time() if now is None else now
    dt = datetime.fromtimestamp(now, TZ)
    if dt.hour >= 20:
        start, label = dt.replace(hour=20, minute=0, second=0, microsecond=0), "20:00 后"
    elif dt.hour >= 12:
        start, label = dt.replace(hour=12, minute=0, second=0, microsecond=0), "12:00 后"
    else:
        y = dt - timedelta(days=1)
        start, label = y.replace(hour=20, minute=0, second=0, microsecond=0), "20:00 后"
    return start.timestamp(), label


def parse(xml_text: str, since: float | None = None) -> list[dict]:
    """RSS 原文 → 每种作物一条（取最高价），按价格降序。

    返回项：{crop, price, rule, at, publisher, code, hits}
    """
    best: dict[str, dict] = {}
    for raw in ITEM_RE.findall(xml_text or ""):
        title = _txt(FIELD_RE["title"].search(raw), raw)
        desc = _txt(FIELD_RE["desc"].search(raw), raw)
        pub = _pub(_txt(FIELD_RE["pub"].search(raw), raw))
        # since 是「这一档的起点」：20:01 的时候，上一条 19:5x 的提醒属于上一档，
        # 不能拿来当这一档的价——那正是「20:01 还在显示上个区间」的成因。
        if since is not None and pub and pub < since:
            continue
        if since is not None and not pub:
            continue                      # 没有时间就判不了档，宁可不收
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


def to_text(crops: list[dict], now: float | None = None,
            slot: str = "", pending: bool = False) -> str:
    """纯文字版（画不出图时用，也是发图时的兜底）。

    故意不写「更新 HH:MM」：RSS 里的 pubDate 是提醒生成时刻，跟菜价的刷新点
    对不上（菜价每日 12:00 / 20:00 清零，提醒却可能在两次刷新之间任意时刻
    生成）。写一个错的时间比不写更误导，所以只写口径。
    """
    head = "星布谷地今日菜价" + (f"（{slot}这一档）" if slot else "")
    if pending or not crops:
        # 「更新中」不是「没有菜价」：20:01 刚清零、新价还没出来时，说「暂无」
        # 会让人以为今天没行情，说「更新中」才是真实状态。
        return head + "\n更新中，本轮暂无推荐"
    lines = [head]
    for c in crops:
        # 阈值（大于 20 / 等于 24）不进正文：用户明确说它是无效信息。
        # 数据里仍然留着，只是不展示——排查「为什么提醒我」时还查得到。
        rule = ""   # noqa: F841  （保留变量说明口径，别用又删）
        code = f"  星空码 {c['code']}" if c.get("code") else ""
        lines.append(f"{c['crop']}  {_fmt_price(c['price'])} 元{code}")
    lines.append(f"共 {len(crops)} 种 · 每种取最高价 · 每日 12:00 / 20:00 清零")
    return "\n".join(lines)


def render(crops: list[dict], now: float | None = None,
           slot: str = "", pending: bool = False) -> bytes:
    """画一张价目卡，返回 PNG 字节。字模缺字时调用方应改用 to_text。"""
    W = 760
    PAD = 32
    ROW = 56
    header_h = 132
    rows_h = max(1, len(crops)) * ROW
    footer_h = 72
    H = header_h + rows_h + footer_h
    c = C.Canvas(W, H)

    # 顶部：只放标题。原来右上角写「更新 MM-DD HH:MM」，用的是 RSS 的
    # pubDate——那是提醒生成的时刻，与菜价刷新点（每日 12:00 / 20:00 清零）
    # 对不上，写出来是错的，索性不写。
    # 标题带上「星布谷地」：群里单看「今日菜价」不知道是哪个游戏的行情。
    c.text(PAD, 58, "星布谷地今日菜价", (28, 28, 31), bold=True)
    if slot:
        sub = f"本图对应 {slot}这一档"
        c.text(PAD, 100, sub, (140, 138, 132))
    c.fill(PAD, 116, W - PAD * 2, 2, (226, 224, 218))

    if pending or not crops:
        note = "更新中 · 本轮暂无推荐"
        c.text(PAD, header_h + 44, note, (120, 118, 112))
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
    foot = ("本轮暂无数据 · 每日 12:00 / 20:00 清零" if (pending or not crops)
            else f"共 {len(crops)} 种 · 每种取最高价 · 每日 12:00 / 20:00 清零")
    c.text(PAD, y_end + 52, foot, (150, 148, 143))
    return c.png()

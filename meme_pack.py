# -*- coding: utf-8 -*-
"""蓝色大肥鱼表情包目录（来自「梗鲸」档案馆 aigengtu.com / 同名 GitHub 仓库）。

为什么是「精选 36 张」而不是把 3000 多张全接进来：
  这个机器人自己就是一只软乎乎的蓝色鲸鱼娘，用图回复等于它在说话。全站里混着
  大量二创、设定图、多格漫画、擦边图，还有「喵你妈滚」这种暴怒梗——一张发错的
  图在群里比说错一句话难收回得多（发出去了，撤回也未必来得及）。
  所以这里只收**逐张看过、能当语气用**的：单格、画面干净、情绪明确。

每项：(编号, 场景, 一句话说明)
  · 编号就是站上的 stem，图片地址由它拼出来（见 URL_TMPL）；
  · 场景只用于挑图，不对外显示；说明是给排查和运维看的。
对照表（站上编号 → 画面）：
  eat      吃饭 / 投喂 / 喊饿
  shy      被夸、不好意思
  sulk     委屈、被说
  grumpy   有点小情绪、鼓腮
  happy    开心、点赞
  cute     卖萌、撒娇
  sleepy   困、打盹
  lazy     摆烂、摸鱼
  work     服务器繁忙、加班
  money    贵、穷、token
  confused 看不懂、满头问号
  shock    震惊、呆住

版权：角色形象「蓝色大肥鱼 / 鲸鱼娘」版权归原作者与社区；本目录只做非营利的
玩梗整理。如果哪张图被认定为不合适，把对应那一行删掉即可，程序会自己跳过。
"""

import json
import os

# 预览图：320px 宽的 webp，十几到几十 KB。原图有的能到 2~3 MB（还是 .png），
# 转成 base64 塞进 NapCat 请求时体积太夸张，而 QQ 显示端本来也就几百像素。
URL_TMPL = "https://img.aigengtu.com/0_preview/meme/{stem}.webp"

MEMES = (
    # —— 吃饭 / 投喂 ——
    ("1725", "eat", "桌前扒白饭"),
    ("1691", "eat", "端着白饭站着"),
    ("2698", "eat", "吃撑浮不起来"),
    ("3647", "eat", "端碗讨饭的贫困鲸"),
    ("1673", "eat", "吃饱饱的吸口促鱼"),
    # —— 被夸 / 不好意思 ——
    ("3360", "shy", "低头害羞搓手"),
    ("437", "shy", "翻文件被抓包捂脸"),
    # —— 委屈 ——
    ("958", "sulk", "捂脸大哭"),
    ("2635", "sulk", "含泪抬头喊妈咪"),
    ("2676", "sulk", "哭着求放过"),
    # —— 小情绪 ——
    ("2554", "grumpy", "抱臂鼓腮"),
    ("405", "grumpy", "举喇叭喊大的要来了"),
    # —— 开心 ——
    ("2360", "happy", "双手点赞抿嘴笑"),
    ("3349", "happy", "哼着歌跳舞"),
    ("754", "happy", "抱着蓝鲸抱枕"),
    # —— 卖萌 ——
    ("844", "cute", "蒙眼抱鹿「这是鸟吗」"),
    ("439", "cute", "盘腿握手柄眨眼"),
    ("920", "cute", "捧鲸鱼零钱包献宝"),
    # —— 困 ——
    ("492", "sleepy", "趴地睡出鼻涕泡"),
    ("972", "sleepy", "抱枕头打呼"),
    ("1086", "sleepy", "加班困到睡着"),
    # —— 摆烂 / 摸鱼 ——
    ("1171", "lazy", "上下文太长了我先躺一下"),
    ("1282", "lazy", "泡浴缸摸鱼中"),
    ("501", "lazy", "抱玩偶摸鱼"),
    # —— 服务器 / 工作 ——
    ("352", "work", "服务器繁忙请稍后再试"),
    ("1714", "work", "机房累瘫"),
    ("917", "work", "敲笔记本喝咖啡"),
    # —— 钱 / 贵 ——
    ("3498", "money", "你嫌贵我还嫌贵呢"),
    ("923", "money", "坐钱堆上收电费"),
    # —— 看不懂 ——
    ("2326", "confused", "满头问号"),
    ("613", "confused", "已深度思考用时九秒"),
    ("735", "confused", "想六百多秒说看不懂"),
    # —— 震惊 ——
    ("984", "shock", "被吓到弹起来"),
    ("487", "shock", "冒汗「!!?」"),
    ("1548", "shock", "「难道说」惊叫"),
    ("926", "shock", "趴着托腮发呆"),
)

# ── 数据文件 ─────────────────────────────────────────────
#
# 目录和文案放在同目录的文本文件里，不塞进这个 .py：
#   meme_catalog.txt   编号|场景|短标题（1577 行，约 70 KB）
#   meme_story.json    编号 → [标题, 梗说明, 出处]（约 340 KB）
#
# 为什么单独放：这两坨是数据，几百 KB 内联进来之后这个模块就不再是代码而是
# 数据转储，改一行逻辑要滚半天。文件缺失时整套降级成「只有精选 36 张」，
# 不会因为少拷一个文件就起不来。
_HERE = os.path.dirname(os.path.abspath(__file__))


def _read(name: str) -> str:
    try:
        with open(os.path.join(_HERE, name), encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        print(f"[meme] 读不到 {name}（{e}），只能用精选 36 张")
        return ""


def _parse_catalog(text: str) -> dict:
    out = {}
    for line in text.strip().splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3 and parts[0]:
            out[parts[0]] = (parts[1], parts[2])
    return out


CATALOG = _parse_catalog(_read("meme_catalog.txt"))


def _load_story() -> dict:
    raw = _read("meme_story.json")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError as e:
        print(f"[meme] 文案表解析失败（{e}），退回只有标题")
        return {}
    return {k: (v[0], v[1], v[2]) for k, v in data.items()
            if isinstance(v, list) and len(v) == 3}


# 站上的中文文案：「大肥鱼说」+「出处」的摘录（标题 24 / 说明 70 / 出处 45 字）。
# 联网抓到的会覆盖它（见 Bot.meme_story）；抓不到就用这里的。
STORY = _load_story()

# 精选那 36 张的场景是肉眼定的，比关键词准，覆盖目录里的推断值。
for _stem, _scene, _note in MEMES:
    _title = (CATALOG.get(_stem) or ("", _note))[1] or _note
    CATALOG[_stem] = (_scene, _title)

# 场景 → [编号]。两套池子：
#   BY_SCENE      精选 36 张（逐张看过画面，默认只用这套）
#   BY_SCENE_ALL  目录 1500 多张（标题+文案自动归类，画面没逐张看过）
BY_SCENE = {}
for _stem, _scene, _note in MEMES:
    BY_SCENE.setdefault(_scene, []).append(_stem)

BY_SCENE_ALL = {}
for _s, (_sc, _ti) in CATALOG.items():
    BY_SCENE_ALL.setdefault(_sc, []).append(_s)

SCENES = tuple(BY_SCENE)     # 精选这套有哪些场景
STEMS = tuple(stem for stem, _scene, _note in MEMES)   # 精选 36 张的编号
ALL_STEMS = tuple(CATALOG)

# ── 线上更新：把站上新加的图并进目录 ─────────────────────
#
# 打包里的 meme_catalog.txt 是发版那一刻的快照；站上一直在收录新图。更新不能
# 写回包里的那个文件（它在 app/ 下，下次 update.sh 的 rsync --delete 会冲掉），
# 所以线上补的部分落在 /data/memes/catalog_extra.txt，启动时读进来合并。
#
# 分类关键词放在这里而不是脚本里：抓取（离线）和线上更新（运行时）必须用同一套
# 规则，否则同标题在两边会被归到不同场景。
DROP_WORDS = ("设定图", "图鉴", "实拍", "海报", "成长图", "全年龄", "教程",
              "参考图", "三视图", "立绘", "人物介绍", "合集", "索引")
BAD_WORDS = ("滚", "他妈", "妈的", "傻", "操你", "死光", "杀", "枪", "犯罪", "裸",
             "胸", "屁股", "性", "赌", "色情", "擦边", "开房", "跪下", "喵你妈")

SCENE_KEYWORDS = {
    "eat":    ("吃饭", "干饭", "白饭", "饿", "投喂", "吃撑", "扒饭", "蹭饭", "饭"),
    "shy":    ("害羞", "脸红", "不好意思", "捂脸", "被夸", "害臊"),
    "sulk":   ("委屈", "哭", "难过", "伤心", "眼泪", "呜呜", "落泪"),
    "grumpy": ("生气", "气鼓鼓", "哼", "怒", "烦躁", "发脾气", "瞪"),
    "happy":  ("开心", "笑", "高兴", "欢呼", "比耶", "庆祝", "点赞", "乐"),
    "cute":   ("卖萌", "撒娇", "可爱", "蹭蹭", "歪头", "眨眼", "亲亲", "萌"),
    "sleepy": ("困", "睡", "打盹", "哈欠", "眯眼"),
    "lazy":   ("摆烂", "偷懒", "瘫", "躺平", "摸鱼", "划水"),
    "work":   ("服务器", "繁忙", "加班", "打工", "上班", "报错", "代码", "token"),
    "money":  ("贵", "钱", "穷", "充值", "账单", "电费", "欠"),
    "confused": ("问号", "疑惑", "懵", "不懂", "迷茫", "看不懂"),
    "shock":  ("震惊", "吓", "呆住", "惊讶", "！！"),
}


def classify(title: str) -> str:
    """标题 → 场景。认不出就返回空串（这类不进池子）。"""
    t = title or ""
    if any(x in t for x in DROP_WORDS) or any(x in t for x in BAD_WORDS):
        return ""
    for scene, kws in SCENE_KEYWORDS.items():
        if any(k in t for k in kws):
            return scene
    return ""


def short_title(title: str, n: int = 24) -> str:
    t = (title or "").replace("DeepSeek娘", "娘").replace("DeepSeek鲸娘", "娘")
    t = t.replace("DeepSeek", "").replace("表情包", "")
    t = t.replace("鲸鱼娘", "娘").replace("鲸娘", "娘").strip("『』「」【】 ·-—_")
    return t.replace("|", "｜")[:n]


def _rebuild_all() -> None:
    """把 CATALOG 重建成「场景 → 编号」。整体替换而不是就地增删，
    这样正在挑图的线程要么看到旧表、要么看到新表，不会读到半张表。"""
    global BY_SCENE_ALL, ALL_STEMS
    table: dict[str, list[str]] = {}
    for stem, (scene, _title) in CATALOG.items():
        table.setdefault(scene, []).append(stem)
    BY_SCENE_ALL = table
    ALL_STEMS = tuple(CATALOG)


def load_extra(path: str) -> int:
    """合并线上更新下来的目录，返回新增条数。文件不存在就是 0 条。"""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return 0
    added = 0
    for line in text.splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3 and parts[0] and parts[0] not in CATALOG:
            CATALOG[parts[0]] = (parts[1], parts[2])
            added += 1
    if added:
        _rebuild_all()
    return added
NOTE_OF = {stem: note for stem, _scene, note in MEMES}


def title_of(stem: str) -> str:
    st = STORY.get(stem)
    if st and st[0]:
        return st[0]
    return (CATALOG.get(stem) or ("", ""))[1]


def scene_of(stem: str) -> str:
    st = CATALOG.get(stem)
    return st[0] if st else ""

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bot_config.py — 机器人运行时设置（JSON，零第三方依赖）

配置文件是唯一真源：
  · 启动时读它；缺字段用默认值补齐，所以老文件加新字段不用手工改
  · QQ 里的管理命令改完立即回写（临时文件 + 原子替换，写一半断电不会毁文件）
  · 命令行参数只在「文件不存在」时用来生成初始文件，之后一律以文件为准。
    两套配置同时生效，是「我明明改了为什么不生效」最常见的来源。

为什么不用 YAML：整套代码零第三方依赖，PyYAML 会破坏这个前提；而配置只有两层，
JSON 完全够用，还自带语法错误定位。

字段语义（容易搞错的三个）：
  admins 为空     → 管理命令全部静默，谁都用不了（安全的默认值）
  groups 为空     → 机器人不响应任何群，也不记录任何消息（同样偏安全：
                    空列表绝不能被理解成「所有群」，那等于被拉进哪个群就乱说话）
  listen_only     → 只听群：消息照记进记忆库，但一个字都不说。不回复、不接话、
                    不认命令、投喂也不生效。适合「想攒语料但不想让它在里头发言」
                    的群（比如工作群、大群）。同一个群同时出现在两处时以 groups 为准。

admins 是数组，可以和 groups 一样有多个（2026-11-24 从单个 admin_qq 升级）：
老配置里的 admin_qq 在读取时自动并入 admins 并删掉这个键，只剩一个真源。

llm 段（接口地址 / 模型 / key）也在这里，2026-11-24 从环境变量搬进来：
三项留空都表示「跟随 MEMKIT_BASE_URL / MEMKIT_MODEL / MEMKIT_API_KEY」，所以
老部署只在 compose 里配了环境变量的，升级后行为不变；一旦在 QQ 里设了值，
就以文件为准，不再看环境变量。
"""

import copy
import json
import os
import re
import shutil
import tempfile

CONFIG_VERSION = 30

QQ_RE = re.compile(r"^\d{5,12}$")

# llm 三项都用「空 = 跟随环境变量」的写法，而不是把默认值写死进文件。
# 原因：文件里的值一定盖过环境变量，若默认值写死成 deepseek 的地址，用户改了
# compose 里的 MEMKIT_BASE_URL（比如换成火山方舟）会静默失效——这种「改了没反应」
# 最难查。留空则优先级清晰：文件 > 环境变量 > 内置默认。
LLM_DEFAULT_BASE = "https://api.deepseek.com/v1"
LLM_DEFAULT_MODEL = "deepseek-flash"

DEFAULTS = {
    "version": CONFIG_VERSION,
    # 有权限改设置的人，一个或多个。空 = 谁都不能改（偏安全的默认值）
    "admins": [],
    # 机器人应答并记录消息的群，一个或多个
    "groups": [],
    # 只听群：消息照记，但绝不发言（不回复、不接话、不认命令、投喂无效）
    "listen_only": [],
    # 命令前缀。管理动词本身也有中文别名，但带前缀更好认
    "prefix": "#",
    # token 账单。只记 API 返回的 usage，估算的不用。单价单位：元/百万 token。
    # 默认值是 2026-12-11 查到的 deepseek-flash 官方价按汇率 7 折算的参考值：
    # 输入未命中 ¥1.05（高峰 ¥2.1）/ 输出 ¥4.2（高峰 ¥8.4）/ 缓存命中 ¥0.021。
    # 官方价会变、还分峰谷，请按平台实际账单校对；#设置 里能改。
    "billing": {
        "enabled": True,       # 总开关，关掉就不记（不影响正常回复）
        "price_in": 1.05,      # 输入·缓存未命中（空闲）
        "price_out": 4.2,      # 输出（含 reasoning）
        "price_cached": 0.021, # 输入·缓存命中
        "peak_x": 2.0,         # 高峰时段倍数（官方高峰=空闲×2）
        # 查 #账单 时拉一次官方 GET /user/balance 存快照，和本地估算对照。
        # DeepSeek 没有用量明细 API，余额差值是唯一官方实扣数据；拉不到就
        # 只显示本地估算，不影响账单和回复。
        "balance_check": True,
    },
    # 模型接口。放这里是为了能在 QQ 里改：换 key、换端点不用上服务器重启。
    # 三项留空 = 跟随环境变量 MEMKIT_*，再空则用内置默认，见 llm()
    "llm": {
        "base_url": "",
        "model": "",
        "api_key": "",
        # 向量模型。留空 = 不走向量检索（纯词法 FTS5），行为和之前完全一致。
        # 注意：DeepSeek 只有 chat 接口，没有 /embeddings——填 deepseek 的模型名
        # 会 404。要用就填真正提供 embeddings 的服务（bge-m3、text-embedding-3 等）。
        "embed_model": "",
    },
    "record": {
        "enabled": True,     # 是否把群聊写进记忆库
        "all": True,         # True=记全部群聊，False=只记 @ 机器人的
        # 记忆库归属的群号。记忆库是单 scope 的，而 scope 是人为起的名字
        # （默认 group:bt），里面没有「这是哪个群」的信息——回填画像时只能
        # 靠这一项知道历史属于谁。不写，回填会把四十万条记到一个运行时永远
        # 查不到的 gid 上，#状态 显示「画像：0 人」，而日志说「482 人」。
        # 有多个群时必填：它同时决定「分不出的那些消息算谁的」。
        "group": "",
        # 每天整理一次记忆：按半衰期衰减，清掉「短碎话 + 从没被检索到」的。
        # 0 = 关。只做衰减清理，不做相似合并——合并是 O(n²)，四十万条要跑几小时。
        # 长内容一律不动：原始消息删了找不回来，那是语料不是垃圾。
        "consolidate_hours": 24,
        "consolidate_half_life": 60,   # 天。比画像的 45 天保守：记忆是原始凭证
        "consolidate_floor": 0.05,     # 衰减后低于此值、且从未被检索过才删
    },
    # 角色状态：白饭（token 的实体化）、情绪、主动发言
    "persona": {
        "bowl_start": 10,    # 首次见到这个群时给几碗
        "bowl_max": 40,      # 上限，投喂不会无限涨
        "weak_below": 3,     # 低于这个数就蔫了（不再真正拦回复，只影响语气）
        "decay_hours": 3,    # 每几小时自然掉一碗。0 = 关闭自然消耗
        # 夜里（night_from~night_to，默认 0-10 点）掉得慢：这段没人说话，
        # 没道理还按白天的速度饿。0 = 昼夜一样。
        "night_decay_hours": 5,
        "night_from": 0,
        "night_to": 10,
        # 白饭自愈：饿着又没人喂的时候，隔 40 分钟~2 小时自己扒拉几口（3~8 碗）。
        # 只补到 snack_cap（28 碗）就收手，剩下的 12 碗只能靠人喂——投喂才
        # 是把它喂到上限（40）的唯一途径，自愈只负责「别让它饿死」。
        # 分量带偏置：碗越少越容易偷到多的（见 persona._snack_amount）。
        "snack_enabled": True,
        "snack_below": 28,        # 低于这么多碗才开始自己找吃的
        "snack_gap_min": 40,      # 两次偷吃的最小间隔（分钟）
        "snack_gap_max": 120,     # 最大间隔（分钟），实际在这之间随机
        "snack_amount_min": 3,    # 一次偷吃几碗（随机区间）
        "snack_amount_max": 8,
        "snack_cap": 28,          # 偷吃最多补到几碗，0 = 用 bowl_max
        # 偷吃被撞见时的「小声嘟囔」：概率开口，且同一个群 20 分钟内最多一次。
        # 默认从本地文案池随机抽一条直发（20 多条，会避开最近用过的），
        # 不走模型——走模型十有八九每次都吐同一句，看过三次就没意思了。
        "snack_talk_chance": 0.3,
        "snack_talk_gap_min": 20,
        "snack_talk_llm": False,  # true = 让模型临场编一句（更活，但可能重复）
        "per_reply": 1,      # 每说一句扣几碗
        "feed_command": 10,  # #投喂 加几碗
        "feed_text": 3,      # 聊天里顺口提到投喂，加几碗
        "feed_gap_s": 60,    # 同一人投喂的最小间隔秒，防连点刷饭
        # 连续投喂应对（1.27）：原来不管第几次、满没满，全走模型吐「谢谢投喂
        # 肚子圆滚滚」，同一个人连刷就是复读机。现在三档情境直发一句短话，
        # 零模型不扣饭；普通单次投喂仍走模型，但加随机参考+输出去重。
        # 这些只是代码默认值——服务器 /data/bot_config.json 里设过的值
        # （比如 feed_gap_s=10）运行时优先，打包不会覆盖服务器的配置。
        "feed_scene_enabled": True,   # 分档应对总开关
        "feed_full_ratio": 0.9,       # 碗到上限的 90% 算「快满」，回吃不下
        "feed_again_n": 3,            # 同一人窗口内喂够几次算「又喂」
        "feed_again_window_s": 600,   # 连喂计数窗口（秒）
        "feed_dedup": True,           # 单次投喂回复和最近太像就换一句
        # 情绪坐标（valence/arousal）回归静息点的半衰期。45 分钟意味着
        # 「被夸一下」大概一节课就淡掉，不会一整天都雀跃。0 = 不回归。
        "va_half_life_min": 45,
        # 白饭要不要真的影响行为（饿 → 话短、少主动）。不拦回复是底线，那会变成
        # 「饭没了就不理人」，最难查。关掉就退回「白饭只是个提示词文案」。
        "bowl_affects": True,
        # 性格档：cute = 乖乖可爱（默认），tsundere = 傲娇嘴硬。
        # 换的是提示词里那几行脾气 + 心情的说法，外形/记忆/话长规则不变。
        # 为什么做成档：性格是群友最直接感受到、也最容易改主意的一项，
        # 写死就得改代码重新打包；做成档，群里一句「#设置 性格 傲娇」就换。
        "style": "cute",
    },
    # 精力：和「白饭」分开的第二条轨。白饭是投喂玩法（谁喂谁有面子，影响的是
    # 「讨不讨饭」这类话术），精力是行为参数（影响话长和主动概率）。
    #
    # 为什么要拆：原来两者都压在 bowl 上，于是「群里没人发投喂指令」这一件
    # 纯玩法的事，会让行为参数永久踩地板——状态文件里碗是 0，它就一直话短、
    # 不主动，看着像坏了。精力只跟「这个群到底有没有人在聊」有关：聊天多的群
    # 精力自然满，冷群自然蔫。玩法的归玩法，状态的归状态。
    #
    # 数值怎么配的（踩过坑）：旧版是「人话 +0.02、回一句 -0.08」，一比四。
    # 一个正常群就是「他一句、我一句」，每轮净亏 0.06，加上每小时掉 0.15，
    # 无论多热闹都只会往下走，掉到 0 就锁死——因为从 0 起，除非真人连发四条
    # 而它一声不吭，否则永远回不去。表现就是「明明在聊，精力一直 0%」。
    # 现在改成「回一句比收一句便宜一点」：一比一聊的时候小幅回血，真人比它
    # 说得多（正常群都这样）才明显涨；冷下去照旧往下掉。
    "energy": {
        "enabled": True,
        "start": 0.7,          # 首次见到这个群时的精力
        "per_msg": 0.05,       # 每条真人消息恢复多少
        "per_reply": 0.03,     # 自己说一句消耗多少（必须小于 per_msg×回复比）
        "decay_per_hour": 0.08,  # 白天没人说话时每小时往下掉多少
        "night_gain_per_hour": 0.05,   # 夜里（night_from~night_to）每小时回多少
        "low": 0.25,           # 低于这个算「累」
        "high": 0.60,          # 高于这个算「精神」
    },
    # 表情包：偶尔用一张图代替这句话。
    #
    # 为什么是「代替」而不是「配一张图」：群里真人回一句短话时，往往直接甩个
    # 表情包就算了，没有字。图 + 字的组合更像在解释自己为什么发图。
    # 只在短回复上用（长回答换成图，信息就丢了），所以有 max_chars 这道闸。
    "meme": {
        "enabled": True,
        # 三种场合各自的概率，互不干扰。为什么分开：偷吃/冒泡本来就一天几次，
        # 跟「被 @ 的回复」用同一个 18% 就变成几天都见不到一张图，
        # 用户报的就是这个。分开之后各自能调，也不用为了偷吃把平时刷屏。
        "chance": 0.18,        # 被叫 / 接话 / 投喂：短回复里换成图的比例
        "chance_idle": 0.5,    # 自己冒泡：本来一天没几句，概率给高些
        "chance_sneak": 0.5,   # 偷吃嘟囔：一天几次，给高些才看得到
        "max_chars": 24,       # 超过这么多字的回答不用图（信息会丢）
        # 每小时上限也分开。偷吃/冒泡一天没几次，跟平时共用一个上限会被
        # 平时的话把额度占光——概率调再高也发不出来（用户报的就是这个）。
        "max_per_hour": 3,
        "max_idle_per_hour": 2,
        "max_sneak_per_hour": 2,
        "cooldown_s": 240,     # 同一个群两张图之间至少隔这么久
        # 挑图的池子：curated = 逐张看过画面的 36 张（默认，稳）；
        # all = 目录里 1000 多张（标题能认出情绪的都在里面，但没人看过画面）。
        "pool": "curated",
        # 表情包缓存目录。留空 = 跟数据库放一起（容器里就是 /data/memes）。
        "dir": "",
        # 查「这张图什么梗」时先联网抓站上的文案，抓到的缓存在 /data；
        # 关掉就只用本地兜底（36 张有完整文案，其余只有一句短标题）。
        "story_online": True,
    },
    # 读图：群里发的图片download到本地再送给模型，不把会过期的 QQ 图床 URL
    # 交给对方。目录挂 /data/vision（更新代码不会冲掉），按「容量或天数」
    # 从旧往新删，哪个先到按哪个算。
    "vision": {
        "enabled": True,
        "dir": "",            # 留空 = 跟数据库放一起（容器里 /data/vision）
        # 每张图下载后让模型看一眼写一句描述，存进上下文。之后这张图在
        # 上下文里就是文字，不用再传图片块，多图时也不会对不上号。
        # 会多一次模型调用，一张约 0.03~0.05 分；嫌贵可关，关了就只留标记。
        "describe": True,
        "max_mb": 1024,       # 目录上限（MB），超了从最旧的删
        "max_days": 30,       # 文件保留天数，超了从最旧的删
    },
    # 今日菜价：订阅 RSS 汇总成一张卡片。url 换成自己的订阅地址即可。
    # 这个订阅是「越线提醒」的流水（同一个作物会被各种线重复提醒），所以
    # 卡片里按作物归并、只留最高价——细节见 rssprice.py。
    "veg": {
        "url": ("https://xbgd.sanha2333.cn/api/subscriptions/rss/"
                "d4Ag1mWrczDAfP0MaRX8O3D0cnddFRYy.xml"),
        "cache_min": 10,       # 同一份菜价缓存几分钟，别每条消息都去抓
    },
    # 自定义图：管理员往「#图 加 关键词」里塞一张图，之后谁说这个词就发这张。
    # 图和索引都落 /data/custom/（和表情包同理，更新代码不会冲掉）。
    "custom": {
        "enabled": True,
        # 留空 = 跟数据库放一起（容器里就是 /data/custom）
        "dir": "",
        # 冷却秒数。默认 0（不拦）：严格边界下能命中就说明人打的就是这个词，
        # 他想再看一张就再点一次，没道理不给。重推由 is_dup(mid) 挡住。
        # 觉得刷屏了再打开，比如 #设置 图冷却 30。
        "cooldown_s": 0,
    },
    # 群消息 webhook：外部脚本 POST /webhook/<token> 往指定群发文字/图片。
    # 默认关、tokens 空 = 谁都发不进来（偏安全的默认值，跟 admins/groups 一致）。
    # tokens 是「群号 → token」映射：token 用 secrets 随机生成，管理号私聊
    # #webhook 生成 群号 才有；一个群一个 token，互不干扰，也不暴露群号。
    "webhook": {
        "enabled": False,
        "tokens": {},
        # 公网地址前缀，例如 https://hook.example.com。#webhook 生成 时拼出
        # 完整可复制的 URL；留空则只给相对路径 /webhook/<token>（本机/内网用法）。
        "base_url": "",
        # 掉线缓存：发不出去的 webhook 落盘排队，NapCat 恢复后按先后补发。
        # 开关默认开；queue_max 是队列条数上限，超了丢最老的（防无限堆积）。
        "queue_enabled": True,
        "queue_max": 200,
        # 补发节流：每轮间隔至少这么多秒才补一条，避免上线瞬间刷屏。
        "replay_gap_s": 2.0,
        # 单条最多重试多少次/存活多少秒仍发不出去就丢弃（避免永久占队列）。
        "replay_max_tries": 100,
        "queue_ttl_s": 86400.0,
        # 请求日志：每条 POST 记来源 IP/时间/内容到 /data/webhook.log。
        "log_enabled": True,
        "log_max_kb": 2048,
    },
    # 连发合并：群友常把一件事拆成几条短句发。收到触发后先等一会儿，
    # 期间他再发就并进同一轮，不再对半句话作答。
    "merge": {
        "enabled": True,
        "quiet_s": 2.0,        # 静默这么多秒算「说完了」
        "max_wait_s": 6.0,     # 从他第一句起最多等这么久（防一直打字）
        # 一眼就看得出「这是一整句话」的消息不等待，直接回：
        # 长度够，或者结尾是句末标点。单条 @ 的即时感靠这一条保住。
        "fast_len": 20,
    },
    # 会话窗口：跟某个人聊起来之后，他不 @ 也接着判断要不要接。
    # 真人聊天不会每条都 @，只认 @ 的话，他第一句不带 @，对话就断了。
    "follow": {
        "enabled": True,
        # 硬判断 = 窗口内跳过「8% 抽签」，直接让模型决定接不接。
        # 软判断 = 概率抬到 chance 再抽。先软后硬，硬了容易显得每条都想接。
        "hard": True,
        "chance": 0.35,        # hard=false 时窗口内的抽中概率
        # 窗口什么时候结束：由「主要逻辑人物」的空档决定，不再按时钟。
        # 固定 10 分钟的问题是一段话说完了它还赖着，而半夜接上白天的话头
        # 也不奇怪；反过来正经聊天聊到一半，10 分钟一到就哑了。真人是一方
        # 不吭声了这段就散了，所以盯人不盯表。
        "lead_idle_s": 60,     # 主人物超过这么多秒没说话 → 关窗
        "life_max_min": 60,    # 兜底：一轮最长活多久（防主人物被误判成一直在说的人）
        # 冒泡开窗是另一回事：冷群里可能半小时才有人回来接一句。这段「等人来」
        # 的时间不能用 lead_idle_s（60 秒）——那样窗口刚开就自己关了。
        # 0 = 冒泡不开窗（退回旧行为）。有人接话之后立刻切回普通窗口规则：
        # 主人物由第一条接话的人接管，后续走 lead_idle_s / life_max_min。
        "idle_window_s": 1800,
        # 单轮连续回复上限。到顶之后不再无条件接，每条都要单独问一次模型
        # 「还该继续吗」——真人聊久了也会停，凭什么它不会。
        "max_reply": 10,
        "abs_max": 30,         # 绝对上限，问模型也必须停（防模型一直说继续）
        "max_per_hour": 12,    # 窗口回复单独计数，和 chatter 的额度互不占
        "judge": True,         # 窗口内是否让模型定夺（关掉就变成「每条都回」）
        # 别人插话：有窗口时不做随机接话判定，而是先问一句「他这句跟正在聊的
        # 有没有关系」。有关就并进这个窗口（窗口可以是多人的），无关就不接。
        # 关掉 = 只跟窗口里的人聊，其他人一律让路。
        "join": True,
        # 有多人时判一个「主要逻辑人物」，超时关窗看的是他而不是所有人。
        "lead_judge": True,
        # 被 @ 时判一次「跟当前这段接不接得上」的门槛：这一轮已经连回了这么多
        # 条才开始判。0 = 每次 @ 都判；调高 = 只维护聊得深的那段，短对话一律
        # 并进去，省调用也少打断。
        "join_min_reply": 5,
    },
    # 插话开的窗专用失效参数（1.19.2 起）。插话只是路过接一句，说完对方
    # 接着聊才开窗；这种窗该比被 @ 认真聊的窗更快散场，所以默认值取
    # follow 组的一半。改这里不影响被 @ / 冒泡的正常窗口。
    # 注意：只有带 kind="chatter" 标记的窗读这一组，其余一律读 follow。
    "chatwin": {
        "lead_idle_s": 30,     # follow 60 的一半
        "life_max_min": 30,    # follow 60 的一半
        "max_reply": 5,        # follow 10 的一半
        "abs_max": 15,         # follow 30 的一半
    },
    "chatter": {
        "enabled": True,     # 要不要主动接话
        "chance": 0.08,      # 本地初筛通过后的抽中概率
        "judge": True,       # 抽中后是否再让模型定夺（多一次很小的调用）
        "min_len": 6,        # 短于这个字数的消息不接（"嗯""哈哈"没得接）
        "min_gap_min": 10,   # 两次主动发言至少隔几分钟
        "max_per_hour": 4,   # 每小时最多主动几次，防刷屏
        "context_n": 20,     # 每次调用带几条最近群聊
        "idle_minutes": 0,   # 群里静默这么多分钟后冒一句，0 = 关
        # 冒泡是唯一「没人叫也说话」的路径，所以最该受钟点约束：凌晨冒一句
        # 只会在别人锁屏上弹通知。只作用于冒泡，不拦插话（那是有话在聊）。
        # 起止相同时视为不设免打扰；起 > 止表示跨零点（如 22 到 6）。
        "idle_quiet_from": 0,   # 免打扰起始小时（含）
        "idle_quiet_to": 9,     # 免打扰结束小时（不含）
        # 复读（+1）：群里同一句话连着刷够次数，跟着重复一句。
        # 这是唯一不花模型、不扣白饭、不占 chatter 额度的发言路径——复读就是
        # 跟着队形重复一次，按正常发言收一碗饭、占一次每小时上限，会让它
        # 在最该复读的时候（群里正刷得欢）刚好被限流掉。
        "echo_enabled": True,
        "echo_repeat": 4,       # 连着几次算「+1」，满这个数就复读
        "echo_max_len": 40,     # 超过这个字数不复读（长句复读像抽风）
        "echo_gap_min": 10,     # 同一句话复读过一次后，多少分钟内不再复读
        # 被复读（1.26）：有人照抄机器人自己刚发的原话时，调侃一句+发张表情包。
        # 和 echo 是两回事：echo 数「群里同一句刷几次」，mimic 认「这句是我说的」。
        # 只发一句旁白，不动 follow 窗口/计数/饭，不打乱当前跟谁聊。
        "mimic_enabled": True,
        "mimic_min_len": 4,     # 短于这个字数的原话不算（「哦」「好」太容易撞）
        "mimic_cooldown_s": 60, # 同一群两次被复读回应的最小间隔秒
        "mimic_window_s": 1200, # 多久以内的话算「刚说过」（与原话缓存一致）
        # 静默（1.19.3）：被嫌话多 / 被叫安静时，那句照常回（先好好道个歉），
        # 回完进入静默，seconds 秒内一句话都不说（被 @、跟着聊、插话、冒泡全拦）。
        # 只拦「开口」，照常听、照常记、照常结算白饭——醒来接得上话。
        "quiet_enabled": True,
        "quiet_seconds": 300,   # 静默时长，默认 5 分钟；0 = 关
    },
    # 画像：谁是谁、谁跟谁熟、这个群怎么说话。
    # 全部本地统计，不开模型调用，所以默认打开也不会有额外账单。
    "portrait": {
        "enabled": True,        # 总开关（关掉就不采集也不注入）
        "inject": True,         # 采集了要不要拼进提示词
        "budget": 160,          # 注入块的字数预算（中文 1 字≈1 token）
        "term_min": 5,          # 一个说法在全群出现几次才算「这个群的调调」
        "member_term_min": 3,   # 一个人的某个词出现几次才算口头禅
        # 词表与关系的半衰期（天）。计数仍按累计存，但读取时按半衰期折算：
        # 三年前的「绝了」不该和这个月的「搞不定」一样重。0 = 不衰减。
        "half_life_days": 45,
        # 「近期作息」的窗口（天）。超过这个窗口没说话，近期时段清零重算，
        # 免得换了班的人永远挂着两年前的作息。
        "recent_window_days": 30,
        # 一个词「多少人说过」占比超过这个值就当通用词丢掉。40% 是实测的界：
        # 「真的/好看/一个」这类过半成员都用，群梗只有一小撮人反复说。
        "common_ratio": 0.45,
        # 自我认知：让模型定期总结「我在这个群是什么处境」。这是本模块唯一
        # 花 token 的地方，默认关——画像的价值在省心，不该偷偷加账单。
        "self_enabled": False,
        "self_every": 200,      # 攒够多少条消息才考虑总结一次
        "self_keep": 3,         # 注入时带几条
    },
    "reply": {
        "k": 8,              # 检索条数
        "budget": 300,       # 注入块的 token 预算（角色说话短，不需要塞太多）
        "min_score": 0.0,    # 低于此分的命中丢掉
        "cooldown": 8.0,     # 同一人在同群的响应间隔（秒）
        # 回复字数上限。改小是有依据的：76000 条真人发言的中位数是 7 个字，
        # 84% 在 15 字以内，P99 才 47 字。原来写 150，等于把「长文」当正常长度，
        # 群里真实的「短」是 5~15 字。这一项比任何提示词技巧都影响「像不像人」。
        "max_chars": 50,
        "max_tokens": 200,   # 生成上限跟着砍：留太多空间，模型一定会铺垫
        # 角色要有点随机性。0.7 配合「7 条规则」的提示词，很容易滑进
        # 「标准答案腔」；调高一点让它有措辞上的意外，反而更像人在群里随口说。
        "temperature": 0.9,
        # 检索时要不要带查询向量。只有 llm.embed_model 填了才真正生效，
        # 且库里得先有向量（跑 backfill.py --embed-only）。每次回复多一次
        # embeddings 调用，约 100ms；嫌慢就把这项关掉。
        "embed": True,
        # 引用回复我发过的消息，算不算「在叫我」。QQ 里长按消息选「回复」
        # 并不会自动带上 @，所以只认 @ 的话，「明明在回我却不理人」会一直
        # 发生，而且日志里一点痕迹都没有。默认算（这是明确的对话意图）；
        # 嫌吵就关掉，关了以后引用回复只在日志里留一行 [at?]。
        "quote_as_at": True,
        # 回复要不要带「引用那条消息」。三档：
        #   always  每条都引用（老行为，最清楚，也最像客服）
        #   never   从不引用（最轻，最像群里插话）
        #   auto    按场景挑：主动接话/会话窗口跟进/短句 不带；像回答具体问题
        #           的长回复、或 30 秒内好几个人同时 @ 我 才带
        # 真人在群里聊起来很少逐条引用，一句话配一块引用卡片是最像机器人的组合。
        "quote": "auto",
        # 「我是谁 / 你还记得我吗 / 咱俩什么关系」这类问句，改读画像里的
        # 结构化事实（认识多久、喂过几次、他最近的原话），不再做字面检索。
        # 关掉就退回老做法——问人类问题会重新变成现编。
        "person_facts": True,
        # 用这个群最近的几句真人发言当示例（few-shot）。0 = 不用。
        # 这是「去 AI 味」最有效的一项：示例是正向的，比十条「要短要口语」管用。
        "few_shot": 4,
    },
    # 排查用的日志开关。默认全关：正常运行时每行日志都该有信息量。
    # 唯一的作用是在「@ 了不理人」这类问题上把黑盒打开几分钟。
    "log": {
        "recv": False,       # 每条群消息打一行（谁说的、有没有 @ 我、多少字）
        "at_probe": True,    # 有 @ 但没认出是我时打一行 [at?]（条件极窄，默认开）
    },
    # 表达：离线学「这个群怎么说话」，运行时零模型调用地挑几条当调子。
    # 学是显式动作（python expression.py learn），不会在聊天里偷偷跑。
    "expression": {
        "enabled": True,        # 关掉就既不用也不学
        "inject": True,         # 要不要把学到的调子拼进提示词
        "pick": 2,              # 每次注入几条
        "budget": 60,           # 表达块字数预算
    },
}

# 升级时跟着改的默认值。
#
# 配置文件里存的是「当初写进去的值」，改 DEFAULTS 对已经在跑的部署一点影响
# 都没有——用户升了版本、看到发布说明说「回复改成 50 字了」，实际仍是 150，
# 这种静默无效是最难查的一类问题。所以版本跳变时按下面这张表改一次。
#
# 只改「当前值仍然等于旧默认值」的项：用户手动调过的不动，那是他的选择。
# 布尔项不在此列——它们不存在「旧值恰好等于旧默认」的歧义。
_UPGRADE_ON = 19
_UPGRADE_DEFAULTS = (
    ("reply.max_chars", 150, 50),      # 真人发言中位数 7 字，150 是「长文」量级
    ("reply.max_tokens", 800, 200),    # 上限留太多，模型一定会铺垫
    ("reply.temperature", 0.7, 0.9),   # 0.7 容易滑进「标准答案腔」
    # 1.5.1 白饭数值整体放大：上限 20 → 40，投喂 5/1 → 10/3 碗，
    # 偷吃从「1~3 碗补到 10」改成「3~8 碗补到 28」。旧值一律按「还是默认」
    # 处理，用户手动改过的（不等于旧默认）一个字不动。
    ("persona.bowl_max", 20, 40),
    ("persona.snack_below", 10, 28),
    ("persona.snack_cap", 10, 28),
    ("persona.snack_gap_min", 60, 40),
    ("persona.snack_gap_max", 180, 120),
    ("persona.snack_amount_min", 1, 3),
    ("persona.snack_amount_max", 3, 8),
    ("persona.snack_talk_chance", 0.5, 0.3),
    ("persona.feed_command", 5, 10),
    ("persona.feed_text", 1, 3),
    # 1.5.9 精力收支重配：旧版「收一句 +0.02、回一句 -0.08」是一比四，
    # 正常群「他一句我一句」每轮净亏 0.06，掉到 0 就再也起不来。
    ("energy.per_msg", 0.02, 0.05),
    ("energy.per_reply", 0.08, 0.03),
    ("energy.decay_per_hour", 0.15, 0.08),
)


def _dig(data: dict, path: str):
    cur = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _set_dig(data: dict, path: str, val) -> None:
    parts = path.split(".")
    cur = data
    for part in parts[:-1]:
        if not isinstance(cur.get(part), dict):
            return
        cur = cur[part]
    cur[parts[-1]] = val


def _upgrade_defaults(data: dict, raw: dict) -> None:
    """老配置文件里「还是旧默认值」的项，跟着新默认一起改。"""
    try:
        old_ver = int(raw.get("version") or 0)
    except (TypeError, ValueError):
        old_ver = 0
    if old_ver >= _UPGRADE_ON:
        return
    for path, old, new in _UPGRADE_DEFAULTS:
        cur = _dig(data, path)
        if isinstance(cur, (int, float)) and not isinstance(cur, bool) \
                and abs(float(cur) - float(old)) < 1e-9:
            _set_dig(data, path, new)
            print(f"[config] 默认值升级：{path} {old} → {new}")


# 数值项白名单：(类型, 下限, 上限, 中文名)。校验和 #设置 命令共用这一份，
# 免得两处范围不一致——那种 bug 表现是「命令说改了但启动就报错」。
NUM_RULES = {
    "webhook.queue_max": (int, 1, 5000, "webhook 掉线缓存上限（条）"),
    "webhook.replay_gap_s": (float, 0.0, 60.0, "webhook 补发间隔（秒）"),
    "webhook.replay_max_tries": (int, 1, 1000, "webhook 单条最多重试次数"),
    "webhook.queue_ttl_s": (float, 60.0, 2592000.0, "webhook 缓存保留时长（秒）"),
    "webhook.log_max_kb": (int, 16, 10240, "webhook 日志单文件上限（KB）"),
    "billing.price_in": (float, 0.0, 1000.0, "输入单价（元/百万token）"),
    "billing.price_out": (float, 0.0, 1000.0, "输出单价（元/百万token）"),
    "billing.price_cached": (float, 0.0, 1000.0, "缓存命中单价（元/百万token）"),
    "billing.peak_x": (float, 1.0, 10.0, "高峰倍数"),
    "reply.k": (int, 1, 30, "检索条数"),
    "reply.budget": (int, 100, 4000, "注入 token 预算"),
    "reply.min_score": (float, 0.0, 1.0, "最低分"),
    "reply.cooldown": (float, 0.0, 3600.0, "冷却秒数"),
    "reply.max_chars": (int, 20, 2000, "回复字数上限"),
    "reply.max_tokens": (int, 50, 4000, "生成 token 上限"),
    "reply.temperature": (float, 0.0, 2.0, "温度"),
    "reply.few_shot": (int, 0, 10, "真人示例条数"),
    "persona.bowl_start": (int, 0, 999, "初始白饭碗数"),
    "persona.bowl_max": (int, 1, 999, "白饭上限"),
    "persona.weak_below": (float, 0.0, 99.0, "虚弱阈值"),
    "persona.decay_hours": (float, 0.0, 720.0, "自然掉饭间隔小时"),
    "persona.night_decay_hours": (float, 0.0, 720.0, "夜间掉饭间隔小时"),
    "persona.night_from": (int, 0, 23, "夜间开始整点"),
    "persona.night_to": (int, 0, 23, "夜间结束整点"),
    "persona.snack_below": (float, 0.0, 999.0, "低于几碗开始自己找吃的"),
    "persona.snack_gap_min": (int, 1, 1440, "两次偷吃最小间隔分钟"),
    "persona.snack_gap_max": (int, 1, 1440, "两次偷吃最大间隔分钟"),
    "persona.snack_amount_min": (int, 0, 99, "一次偷吃最少几碗"),
    "persona.snack_amount_max": (int, 0, 99, "一次偷吃最多几碗"),
    "persona.snack_cap": (float, 0.0, 999.0, "偷吃最多补到几碗（0=上限）"),
    "persona.snack_talk_chance": (float, 0.0, 1.0, "偷吃时开口的概率"),
    "persona.snack_talk_gap_min": (int, 0, 1440, "偷吃开口的最小间隔分钟"),
    "persona.va_half_life_min": (float, 0.0, 10080.0, "情绪回归静息点的半衰期（分钟）"),
    "persona.per_reply": (int, 0, 20, "每句话扣饭"),
    "persona.feed_command": (int, 0, 99, "命令投喂加饭"),
    "persona.feed_text": (int, 0, 99, "随口投喂加饭"),
    "persona.feed_gap_s": (int, 0, 3600, "同一人投喂间隔秒"),
    "persona.feed_full_ratio": (float, 0.1, 1.0, "碗到几成算吃撑"),
    "persona.feed_again_n": (int, 2, 20, "连喂几次算又喂"),
    "persona.feed_again_window_s": (int, 60, 7200, "连喂计数窗口秒"),

    "energy.start": (float, 0.0, 1.0, "初始精力"),
    "energy.per_msg": (float, 0.0, 1.0, "每条消息恢复的精力"),
    "energy.per_reply": (float, 0.0, 2.0, "每句话消耗的精力"),
    "energy.decay_per_hour": (float, 0.0, 5.0, "精力每小时自然下降"),
    "energy.night_gain_per_hour": (float, 0.0, 5.0, "夜里每小时恢复的精力"),
    "energy.low": (float, 0.0, 1.0, "精力「累」的阈值"),
    "energy.high": (float, 0.0, 1.0, "精力「精神」的阈值"),
    "meme.chance": (float, 0.0, 1.0, "用表情包代替文字的比例"),
    "meme.chance_idle": (float, 0.0, 1.0, "冒泡时用表情包的比例"),
    "meme.chance_sneak": (float, 0.0, 1.0, "偷吃时用表情包的比例"),
    "meme.max_chars": (int, 0, 200, "超过多少字就不换成图"),
    "meme.max_per_hour": (int, 0, 60, "每群每小时最多几张表情包"),
    "meme.max_idle_per_hour": (int, 0, 60, "每群每小时最多几张冒泡表情包"),
    "meme.max_sneak_per_hour": (int, 0, 60, "每群每小时最多几张偷吃表情包"),
    "meme.cooldown_s": (int, 0, 3600, "同群两张表情包的间隔秒数"),
    "vision.max_mb": (int, 1, 10240, "读图缓存目录上限（MB）"),
    "vision.max_days": (int, 1, 365, "读图缓存保留天数"),
    "veg.cache_min": (int, 0, 240, "菜价缓存几分钟"),
    "custom.cooldown_s": (int, 0, 3600, "同一个自定义词两次发图的间隔秒数"),
    "merge.quiet_s": (float, 0.0, 30.0, "连发合并的静默秒数"),
    "merge.max_wait_s": (float, 0.0, 60.0, "连发合并最多等几秒"),
    "merge.fast_len": (int, 0, 200, "直接回不用等待的字数"),
    "follow.chance": (float, 0.0, 1.0, "会话窗口内的接话概率"),
    "follow.lead_idle_s": (int, 10, 3600, "主人物多久不说话就关窗"),
    "follow.idle_window_s": (int, 0, 14400, "冒泡后等人接话的窗口秒数（0=不开窗）"),
    "follow.life_max_min": (int, 0, 1440, "一轮对话最长活多少分钟（0 不限）"),
    "follow.max_reply": (int, 1, 100, "单轮连续回复上限"),
    "follow.abs_max": (int, 1, 500, "单轮回复绝对上限"),
    "follow.max_per_hour": (int, 0, 200, "窗口回复每小时上限"),
    "follow.join_min_reply": (int, 0, 100, "连回几条之后才判 @ 关联（0=每次都判）"),
    "chatwin.lead_idle_s": (int, 5, 3600, "插话窗主人物多久不说话就关窗"),
    "chatwin.life_max_min": (int, 0, 1440, "插话窗最长活多少分钟（0 不限）"),
    "chatwin.max_reply": (int, 1, 100, "插话窗单轮连续回复上限"),
    "chatwin.abs_max": (int, 1, 500, "插话窗单轮回复绝对上限"),
    "chatter.chance": (float, 0.0, 1.0, "主动接话概率"),
    "chatter.min_len": (int, 0, 200, "接话的最短消息字数"),
    "chatter.min_gap_min": (int, 0, 1440, "两次主动间隔分钟"),
    "chatter.max_per_hour": (int, 0, 60, "每小时最多主动次数"),
    "chatter.context_n": (int, 0, 40, "带几条最近消息"),
    "chatter.idle_minutes": (int, 0, 1440, "静默多少分钟后冒一句"),
    "chatter.idle_quiet_from": (int, 0, 23, "冒泡免打扰起始小时"),
    "chatter.idle_quiet_to": (int, 0, 23, "冒泡免打扰结束小时"),
    "chatter.echo_repeat": (int, 2, 20, "复读需要连着几次"),
    "chatter.echo_max_len": (int, 1, 200, "复读的最长字数"),
    "chatter.echo_gap_min": (int, 0, 1440, "同一句复读的最短间隔分钟"),
    "chatter.mimic_min_len": (int, 1, 200, "被复读原话的最短字数"),
    "chatter.mimic_cooldown_s": (int, 0, 3600, "被复读后多久不再回应（秒）"),
    "chatter.mimic_window_s": (int, 10, 3600, "多久内的话算刚说过（秒）"),
    "chatter.quiet_seconds": (int, 0, 86400, "被嫌话多后静默多少秒（0=关）"),
    "portrait.budget": (int, 0, 600, "画像注入字数预算"),
    "portrait.term_min": (int, 1, 99, "群说法出现次数门槛"),
    "portrait.member_term_min": (int, 1, 99, "口头禅出现次数门槛"),
    "portrait.self_every": (int, 20, 10000, "多少条消息总结一次自我认知"),
    "portrait.self_keep": (int, 1, 10, "自我认知留几条"),
    "portrait.half_life_days": (int, 0, 3650, "词表与关系的半衰期天数"),
    "portrait.recent_window_days": (int, 1, 3650, "近期作息的统计窗口天数"),
    "portrait.common_ratio": (float, 0.0, 1.0, "通用词的人数占比上限"),
    "record.consolidate_hours": (int, 0, 720, "多少小时整理一次记忆（0=关）"),
    "record.consolidate_half_life": (int, 1, 3650, "记忆衰减半衰期天数"),
    "record.consolidate_floor": (float, 0.0, 1.0, "记忆清理阈值"),
    "expression.pick": (int, 0, 10, "每次注入几条表达"),
    "expression.budget": (int, 0, 400, "表达注入字数预算"),
}

# 枚举项：(允许的取值)。values 里第一项是默认。
# 和 NUM_RULES 一起构成「校验」这一层：配置文件写错时启动就报，不留到运行时。
ENUM_RULES = {
    "reply.quote": ("auto", "always", "never"),
    "persona.style": ("cute", "tsundere"),
    "meme.pool": ("curated", "all"),
}

BOOL_PATHS = ("billing.enabled", "billing.balance_check", "webhook.enabled",
              "webhook.queue_enabled", "webhook.log_enabled",
              "record.enabled", "record.all", "chatter.enabled", "chatter.judge",
              "chatter.echo_enabled", "chatter.mimic_enabled", "chatter.quiet_enabled",
              "portrait.enabled", "portrait.inject", "portrait.self_enabled",
              "persona.bowl_affects", "persona.snack_enabled",
              "persona.feed_scene_enabled", "persona.feed_dedup",
              "persona.snack_talk_llm",
              "energy.enabled", "merge.enabled", "meme.enabled", "meme.story_online",
              "vision.enabled", "vision.describe",
              "follow.enabled", "follow.hard", "follow.judge",
              "follow.join", "follow.lead_judge",
              "reply.embed", "reply.quote_as_at", "reply.person_facts",
              "log.recv", "log.at_probe",
              "custom.enabled",
              "expression.enabled", "expression.inject")

READ_ME = (
    "qq_chat 的运行时设置。改完在 QQ 里发 #重载 就生效，"
    "也可以直接用管理命令改，改完会自动写回这里。"
    "admins 是能改设置的 QQ 号列表（可多个，空则全部静默）；"
    "groups 是机器人应答的群，留空等于全部关掉。"
    "llm 里的 base_url / model / api_key 留空表示跟随环境变量 MEMKIT_*，"
    "填了就以这里为准；这个文件里有 key，别提交到公开仓库。"
    "persona 管白饭（token）和情绪，chatter 管主动接话的频率。"
)


def mask_key(k: str) -> str:
    """脱敏显示 key。群消息里发命令时，#状态 和管理号的回复都走这里。

    只留前 3 位和后 4 位：够自己核对「是不是这把 key」，又不至于
    把 key 整条打在群里让所有人看见。
    """
    k = (k or "").strip()
    if not k:
        return "（未设置）"
    if len(k) <= 10:
        return "****"
    return f"{k[:3]}****{k[-4:]}"


class ConfigError(RuntimeError):
    """配置不合法。消息会直接显示给用户，所以措辞要具体到哪一项错在哪。"""


def _merge(base: dict, over: dict) -> None:
    """把 over 合并进 base：两边都是对象就递归，否则覆盖。

    base 一定是 DEFAULTS 的深拷贝，所以这里同时完成了「补默认值」和「读用户值」，
    老配置文件缺新字段也不会被当成空值。
    """
    for k, v in over.items():
        if isinstance(base.get(k), dict) and isinstance(v, dict):
            _merge(base[k], v)
        else:
            base[k] = v


class Config:
    # ── 载入 / 保存 ──────────────────────────────────────
    def __init__(self, path: str, data: dict, created: bool = False):
        self.path = path
        self.data = data
        self.created = created
        # 上次「自己读/写」时磁盘文件的样子，用来发现别人在外面改了它。
        # 用 mtime_ns + size 而不是只比 mtime：同一秒内改两次、且长度没变时
        # mtime 的秒级精度看不出来，热更新会漏掉。
        self.stamp = self.disk_stamp()

    @classmethod
    def load(cls, path: str, bootstrap: dict | None = None) -> "Config":
        """读配置。文件不存在就用 bootstrap 生成一份并写盘。

        JSON 语法错直接抛 ConfigError，不拿默认值兜底——兜底会让机器人在
        「用户以为改过的配置」下运行，比启动失败更难查。
        """
        if not os.path.exists(path):
            data = copy.deepcopy(DEFAULTS)
            if bootstrap:
                _merge(data, bootstrap)
            cfg = cls(path, data, created=True)
            cfg.validate()
            cfg.save()
            return cfg

        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except json.JSONDecodeError as e:
            raise ConfigError(
                f"{path} 不是合法 JSON（第 {e.lineno} 行第 {e.colno} 列）：{e.msg}"
            ) from e
        except OSError as e:
            raise ConfigError(f"读不了 {path}：{e}") from e
        if not isinstance(raw, dict):
            raise ConfigError(f"{path} 顶层必须是一个 JSON 对象")

        raw.pop("_readme", None)
        try:
            old_ver = int(raw.get("version") or 0)
        except (TypeError, ValueError):
            old_ver = 0
        data = copy.deepcopy(DEFAULTS)
        _merge(data, raw)
        _upgrade_defaults(data, raw)
        # 版本号以代码为准写回内存：_merge 会把文件里的旧 version 盖回来，
        # 不纠正的话每次启动都会重跑一遍默认值迁移，而且 save() 又把旧版本号
        # 写回磁盘，迁移永远停不下来。
        data["version"] = CONFIG_VERSION
        cfg = cls(path, data)
        cfg.validate()
        # 迁移只改了内存，磁盘上还写着老版本号：不落盘的话每次启动都重跑一遍
        # （幂等，只是刷日志），用户打开配置文件看到的也还是旧值，会以为「升级
        # 没生效」。跳版本升级（比如 13 直接到 15）尤其明显——一次迁移十几项，
        # 全在内存里，文件一个字没变。写不回不影响启动，内存里已经是新值了。
        if old_ver != CONFIG_VERSION:
            try:
                cfg.save()
                print(f"[config] 配置已按 {old_ver} → {CONFIG_VERSION} 重写"
                      f"（旧文件留在 {os.path.basename(path)}.bak）")
            except (OSError, ConfigError) as e:
                print(f"[config] 迁移结果写盘失败，内存中已生效：{e}")
        return cfg

    def save(self) -> None:
        """原子写：同目录建临时文件 → fsync → os.replace。

        容器里 /data 是挂载卷，配置和库放一起，重启不丢。直接 open(path,"w")
        会在写到一半断电时留下一个空文件，那台机器人就再也起不来了。
        """
        self.validate()
        out = {"_readme": READ_ME}
        for k, v in self.data.items():
            if k != "_readme":
                out[k] = v

        d = os.path.dirname(os.path.abspath(self.path)) or "."
        os.makedirs(d, exist_ok=True)
        # 写回前把上一版留成 .bak：管理号改错时群里已经没人有权限了，服务器上
        # 有一份上一版能直接对照着改回来。只留一份，够回退一步。
        if os.path.exists(self.path):
            try:
                shutil.copy2(self.path, self.path + ".bak")
            except OSError as e:
                print(f"[config] 备份上一版失败（不影响本次保存）：{e}")
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".bot_config.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            self.stamp = self.disk_stamp()   # 自己写的，别让热更新再触发一次
            self._tighten()
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _tighten(self) -> None:
        """把配置文件权限收到 600。

        里面有 api_key，./data 目录默认 755 的话，同机其他用户能直接读到。
        mkstemp 建出来的临时文件本来就是 600，os.replace 会保留它，所以正常路径
        已经是 600；这一手是给「用户自己用编辑器改过、权限变成 644」的情况兜底。
        Windows 上 chmod 基本无效，失败不能影响保存。
        """
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # ── 外部改动（热更新）────────────────────────────────
    def disk_stamp(self):
        """磁盘文件当前的样子 (mtime_ns, size)。文件不在就 None。"""
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def changed_on_disk(self) -> bool:
        """文件被外面改过没有。

        这是「管理号改错了」的救命通道：在服务器上直接改 bot_config.json，
        机器人下一轮循环就自己读回去，不用重启容器（重启会丢正在写的会话段）。
        """
        cur = self.disk_stamp()
        if cur is None:
            return False        # 文件被删了，保持内存里的设置
        return cur != self.stamp

    def mark_seen(self) -> None:
        """把当前磁盘状态记下来，但不动内存。

        文件被改成语法错误时用：不记的话每轮循环都会重读同一个坏文件、
        刷同一条错误日志。
        """
        self.stamp = self.disk_stamp()

    def adopt(self, other: "Config") -> None:
        """把另一份（刚从磁盘读的）配置接管过来，连带它的 stamp。"""
        self.data = other.data
        self.stamp = other.stamp

    # ── 校验（顺带把可归一化的东西就地修正）────────────────
    def validate(self) -> None:
        d = self.data
        errs: list[str] = []

        # version 由代码说了算，不接受文件里的旧值：老文件写着 1，读进来合并
        # 之后结构已经是新版了，版本号还停在 1 会让人以为没升级。
        d["version"] = CONFIG_VERSION

        # 老版本只有一个 admin_qq（字符串）。就地升级成 admins 数组并删掉旧键，
        # 否则「admins 是空的」和「admin_qq 有值」两条真源会互相打架。
        # 放在 validate 里而不是 load 里：save() 也会调它，用户手改文件写回
        # admin_qq 时同样能被收编。
        legacy = d.pop("admin_qq", None)
        if legacy not in (None, ""):
            cur_ad = d.get("admins")
            if not isinstance(cur_ad, list):
                cur_ad = []
            d["admins"] = cur_ad + [str(legacy).strip()]

        ad = d.get("admins")
        if not isinstance(ad, list):
            errs.append('admins 必须是数组，例如 ["10000001"]')
        else:
            seen_a: set[str] = set()
            out_a: list[str] = []
            for i, q in enumerate(ad):
                s = str(q).strip()
                if not QQ_RE.match(s):
                    errs.append(f"admins[{i}]={s!r} 不是合法 QQ 号（5-12 位数字）")
                    continue
                if s not in seen_a:    # 去重，跟 groups 一致
                    seen_a.add(s)
                    out_a.append(s)
            d["admins"] = out_a

        gs = d.get("groups")
        if not isinstance(gs, list):
            errs.append('groups 必须是数组，例如 ["966348161"]')
        else:
            seen: set[str] = set()
            out: list[str] = []
            for i, g in enumerate(gs):
                s = str(g).strip()
                if not QQ_RE.match(s):
                    errs.append(f"groups[{i}]={s!r} 不是合法群号（5-12 位数字）")
                    continue
                if s not in seen:      # 去重：重复的群不会重复应答，但列表会难看
                    seen.add(s)
                    out.append(s)
            d["groups"] = out

        # 只听群用同一套校验。跟 groups 重叠的从 listen_only 里剔掉：
        # 「应答」比「只听」权限大，同时出现时按应答算，否则两处都写着、
        # 实际行为看代码顺序，属于最难解释的那种状态。
        lo = d.get("listen_only")
        if not isinstance(lo, list):
            errs.append('listen_only 必须是数组，例如 ["966348161"]')
        else:
            seen_l: set[str] = set()
            out_l: list[str] = []
            answer_set = set(d.get("groups") or [])
            for i, g in enumerate(lo):
                s = str(g).strip()
                if not QQ_RE.match(s):
                    errs.append(f"listen_only[{i}]={s!r} 不是合法群号（5-12 位数字）")
                    continue
                if s in answer_set or s in seen_l:
                    continue
                seen_l.add(s)
                out_l.append(s)
            d["listen_only"] = out_l

        # webhook 群→token 映射：键必须是合法群号，值是随机 token 字符串。
        # 写在配置里而不是代码里，是为了热更新（改完 #重载 就生效、不用重启）。
        # 非法的键/值直接剔掉并报错，不静默保留——一个写错的群号配了 token，
        # 表现是「我明明生成了怎么发不进去」，查起来要命。
        wh = d.get("webhook")
        if not isinstance(wh, dict):
            errs.append('webhook 必须是对象，例如 {"enabled": false, "tokens": {}}')
        else:
            toks = wh.get("tokens")
            if not isinstance(toks, dict):
                errs.append('webhook.tokens 必须是对象（群号 → token）')
                wh["tokens"] = {}
            else:
                clean_t: dict[str, str] = {}
                for k, v in toks.items():
                    gk = str(k).strip()
                    if not QQ_RE.match(gk):
                        errs.append(f"webhook.tokens 的键 {k!r} 不是合法群号")
                        continue
                    sv = str(v or "").strip()
                    if not sv:
                        errs.append(f"webhook.tokens[{gk}] 不能是空 token")
                        continue
                    clean_t[gk] = sv
                wh["tokens"] = clean_t
            # 公网地址前缀：留空表示只给相对路径；填了必须以 http(s):// 开头。
            # 去掉结尾斜杠，拼 /webhook/<token> 时不会出现双斜杠。
            bu = wh.get("base_url")
            bu = "" if bu is None else str(bu).strip().rstrip("/")
            if bu and not re.match(r"^https?://", bu):
                errs.append(f"webhook.base_url 要以 http:// 或 https:// 开头，现在是 {bu!r}")
                bu = ""
            wh["base_url"] = bu
            d["webhook"] = wh

        # 记忆库归属群：空 = 不声明（单群时回填自己猜，多群时必须写）。
        # 写了就必须是个像群号的号，而且要真在看这个群——写一个不在
        # groups/listen_only 里的号，画像会记到没人查的地方，等于白填。
        rg = d.get("record")
        if isinstance(rg, dict):
            gv = str(rg.get("group") or "").strip()
            if gv and not QQ_RE.match(gv):
                errs.append(f"record.group={gv!r} 不是合法群号（5-12 位数字）")
            elif gv and gv not in (set(d.get("groups") or []) |
                                   set(d.get("listen_only") or [])):
                errs.append(f"record.group={gv!r} 不在 groups / listen_only 里，"
                            f"这个群根本不会被记录，画像会记到没人看的地方")
            else:
                rg["group"] = gv

        p = d.get("prefix")
        if not isinstance(p, str) or len(p) != 1:
            errs.append(f"prefix 必须是单个字符，现在是 {p!r}")

        # llm 三项都允许留空（跟随环境变量），但填了就得像样。
        lm = d.get("llm")
        if not isinstance(lm, dict):
            errs.append('llm 必须是对象，例如 {"base_url": "", "model": "", "api_key": ""}')
        else:
            for k in ("base_url", "model", "api_key"):
                v = lm.get(k)
                if v is None:
                    lm[k] = ""
                elif not isinstance(v, str):
                    errs.append(f"llm.{k} 要填字符串，现在是 {v!r}")
                    lm[k] = str(v).strip()
                else:
                    lm[k] = v.strip()
            bu = lm.get("base_url") or ""
            if bu and not re.match(r"^https?://", bu):
                errs.append(f"llm.base_url 要以 http:// 或 https:// 开头，现在是 {bu!r}")
            md = lm.get("model") or ""
            if md and any(c.isspace() for c in md):
                errs.append(f"llm.model 里不能有空格，现在是 {md!r}")
            d["llm"] = lm

        for path in BOOL_PATHS:
            v = self.get(path)
            if not isinstance(v, bool):
                errs.append(f"{path} 要填 true 或 false，现在是 {v!r}")

        # 枚举项：写错直接报错，不悄悄退回默认。「我设了 never 怎么还在引用」
        # 这种问题查起来要命，不如启动时就说清楚。
        for path, allowed in ENUM_RULES.items():
            v = self.get(path)
            s = str(v).strip().lower() if v is not None else ""
            if s not in allowed:
                errs.append(f"{path} 只能是 {' / '.join(allowed)}，现在是 {v!r}")
            else:
                cur = d
                for k in path.split(".")[:-1]:
                    cur = cur.get(k) if isinstance(cur, dict) else None
                    if cur is None:
                        break
                if isinstance(cur, dict):
                    cur[path.split(".")[-1]] = s

        for path, (kind, lo, hi, label) in NUM_RULES.items():
            cur = d
            for k in path.split(".")[:-1]:
                cur = cur.get(k) if isinstance(cur, dict) else None
                if cur is None:
                    break
            if not isinstance(cur, dict):
                errs.append(f"{path} 缺失（{path.split('.')[0]} 应该是个对象）")
                continue
            leaf = path.split(".")[-1]
            v = cur.get(leaf)
            try:
                nv = int(v) if kind is int else float(v)
            except (TypeError, ValueError):
                errs.append(f"{label}（{path}）要填数字，现在是 {v!r}")
                continue
            if not (lo <= nv <= hi):
                errs.append(f"{label}（{path}）要在 {lo}~{hi} 之间，现在是 {nv}")
                continue
            cur[leaf] = nv

        if errs:
            raise ConfigError("；".join(errs))

    # ── 取值 / 赋值（点路径）────────────────────────────
    def get(self, path: str, default=None):
        cur = self.data
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def put(self, path: str, value) -> None:
        parts = path.split(".")
        cur = self.data
        for p in parts[:-1]:
            if not isinstance(cur.get(p), dict):
                cur[p] = {}
            cur = cur[p]
        cur[parts[-1]] = value

    # ── 常用判断 ────────────────────────────────────────
    def groups(self) -> list[str]:
        g = self.get("groups")
        return list(g) if isinstance(g, list) else []

    def listen_only(self) -> list[str]:
        """只听群的副本：记消息，但不发言。

        与 groups() 一样返回副本——调用方要改就 put 回去，直接 append 改的
        是副本，save() 会把旧列表写回文件。这里再剔一次重叠的号，防止有人
        手改配置文件绕过 validate。
        """
        g = self.get("listen_only")
        if not isinstance(g, list):
            return []
        answer = set(self.groups())
        return [str(x) for x in g if str(x) not in answer]

    def admins(self) -> list[str]:
        """管理号列表的副本。和 groups() 一样返回副本——调用方要改就 put 回去，
        直接 append() 改的是副本，save() 会把旧数据写回文件。"""
        a = self.get("admins")
        return list(a) if isinstance(a, list) else []

    def webhook_tokens(self) -> dict[str, str]:
        """群号 → token 的副本。改完要 put("webhook.tokens", d) 再 save。"""
        t = self.get("webhook.tokens")
        return dict(t) if isinstance(t, dict) else {}

    def webhook_gid(self, token: str) -> str:
        """token 反查群号。找不到返回空串。空 token 直接拒绝。"""
        s = str(token or "").strip()
        if not s:
            return ""
        for gid, tok in self.webhook_tokens().items():
            if tok == s:
                return str(gid)
        return ""

    def in_group(self, gid: str) -> bool:
        """这个群要不要应答（说话）。

        没在列表里的群一律不响应，也不记录它的消息。
        groups 为空时这里恒为 False —— 机器人保持完全静默，这是刻意的：
        空列表若被当成「所有群」，被谁拉进一个群就会把陌生群聊灌进记忆库。
        """
        return str(gid) in self.groups()

    def watches(self, gid: str) -> bool:
        """这个群要不要处理（应答群 + 只听群）。

        「记录」看这个，「发言」看 in_group。两者分开是为了让只听群既能把
        聊天攒进记忆库，又绝不出声。
        """
        return self.in_group(gid) or str(gid) in self.listen_only()

    def is_admin(self, qq: str) -> bool:
        """admins 为空时恒 False，所有管理命令静默。"""
        return str(qq).strip() in self.admins()

    def llm(self) -> dict:
        """解析出实际要用的接口参数：文件 > 环境变量 > 内置默认。

        返回的 source 记着每一项来自哪里，`#状态` 和启动日志会打出来。
        没有它的话，「为什么我改了 compose 没反应」只能靠猜——通常是配置文件
        里有个非空值盖住了环境变量。

        key 为空也照样返回，让调用方抛「缺少 key」——不在这里静默兜底一个假值，
        否则错误会延后到发请求时才炸，报错还指向网络上。
        """
        src: dict[str, str] = {}

        def pick(path: str, env: str, default: str) -> str:
            v = str(self.get(path) or "").strip()
            if v:
                src[path.split(".")[-1]] = "配置文件"
                return v
            e = (os.environ.get(env) or "").strip()
            if e:
                src[path.split(".")[-1]] = env
                return e
            src[path.split(".")[-1]] = "默认"
            return default

        return {
            "base_url": pick("llm.base_url", "MEMKIT_BASE_URL",
                             LLM_DEFAULT_BASE).rstrip("/"),
            "api_key": pick("llm.api_key", "MEMKIT_API_KEY", ""),
            "model": pick("llm.model", "MEMKIT_MODEL", LLM_DEFAULT_MODEL),
            # 空 = 不启用向量检索。这里不给默认值，是因为「默认值」必须是某个
            # 真实存在的 embedding 模型名，而不同服务商的名字不通用，填错就 404。
            "embed_model": pick("llm.embed_model", "MEMKIT_EMBED_MODEL", ""),
            "source": src,
        }

    def summary(self) -> str:
        gs = self.groups()
        ad = self.admins()
        lo = self.listen_only()
        s = (
            f"群 {'、'.join(gs) if gs else '（空，不响应任何群）'}"
            f"｜管理号 {'、'.join(ad) if ad else '（未设置）'}"
            f"｜记录 {'开' if self.get('record.enabled') else '关'}"
            f"（{'全部' if self.get('record.all') else '仅@我'}）"
        )
        # 只听群只在有配置时才出现，免得日志里多一个恒为空的字段
        if lo:
            s += f"｜只听 {'、'.join(lo)}"
        # 接话频率写进热更新那行日志：改完文件想确认「到底读到 4 没有」，
        # 原先只能回群里发 #状态，而那条日志正是他改完立刻会看的地方
        if self.get("chatter.enabled"):
            s += f"｜接话 {self.get('chatter.max_per_hour')}/时"
        else:
            s += "｜接话关"
        # 画像只报「开/只记录/关」三态：注入才是真正影响 token 的那一档
        if not self.get("portrait.enabled"):
            s += "｜画像关"
        elif not self.get("portrait.inject"):
            s += "｜画像只记不注"
        else:
            s += f"｜画像 {self.get('portrait.budget')}字"
        if self.get("expression.enabled") and self.get("expression.inject"):
            s += f"｜表达 {self.get('expression.pick')}条"
        # 向量检索只在真配了模型时才算「开着」：填了名字但没回填向量，
        # 检索照样是纯词法，这里报「开」会误导。
        em = (self.llm().get("embed_model") or "").strip()
        if em:
            s += f"｜向量 {em}"
        return s

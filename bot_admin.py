#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bot_admin.py — QQ 聊天界面里的管理命令（纯代码，不接模型）

设计约束（用户明确要求）：
  · 只有配置文件里的 admins 能动设置（可以多个，跟 groups 一样是数组）
  · 无权限时**完全静默**：不回复、不提示「你没权限」、不留任何痕迹
    （连「命令格式错了」这种提示都不能给——那等于告诉对方这里有机器人）
  · 交互全部在 QQ 聊天界面里完成，不需要 SSH 或改文件

两条容易被忽略的规则：
  1. 只认白名单动词。群里有人打「#今天的天气」不会因为带 # 就被当命令吞掉，
     它照常走记忆检索。命令识别在回写之前，所以命令消息不会进记忆库——
     否则以后搜「群」会命中一堆配置命令。
  2. 改完立刻写回文件，写失败就回滚内存。配置是唯一真源，内存和磁盘不一致
     会让「QQ 里显示已改、重启后变回去」这种问题极难查。
"""

import copy
import os
import re
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone

from bot_config import BOOL_PATHS, NUM_RULES, Config, ConfigError, mask_key
from token_ledger import TAG_CN

# 和 persona/portrait 同一个时区口径：QQ_TZ_OFFSET 默认 +8。
TZ = timezone(timedelta(hours=float(os.environ.get("QQ_TZ_OFFSET", "8"))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


# 动词表：中文为主，英文别名方便脚本化
VERBS = {
    "帮助": "help", "help": "help", "?": "help", "？": "help", "菜单": "help",
    "状态": "status", "status": "status",
    "账单": "bill", "bill": "bill", "花费": "bill", "token": "bill",
    "消耗": "bill", "用了多少": "bill",
    # 可调：所有能改的值，带当前值和调整命令。和帮助分工——
    # 帮助管「有哪些命令」，这个管「哪些值能改、现在多少、怎么改」。
    "可调": "tunable", "可改": "tunable", "配置项": "tunable",
    "选项": "tunable", "tunable": "tunable",
    "群": "group", "group": "group", "群组": "group",
    "记录": "record", "record": "record",
    "设置": "set", "set": "set",
    "管理": "admin", "admin": "admin",
    "重载": "reload", "reload": "reload", "重读": "reload",
    # 更新：打包后自动触发；#更新 留作手动兜底（走文件信箱，见 update_bridge）
    "更新": "update", "update": "update", "升级": "update",
    # 版本：查当前版本号 + 最近几次更新的简介
    "版本": "version", "version": "version", "版本号": "version",
    "更新记录": "version", "更新历史": "version",
    # 画像三件：谁是谁（人物）、群里怎么说（说法）、整体统计（画像）
    "人物": "who", "who": "who", "成员": "who",
    "说法": "style", "style": "style", "口头禅": "style", "黑话": "style",
    "画像": "portrait", "portrait": "portrait",
    # 表达：这个群的句式习惯，命令行离线学，这里只查看
    "表达": "expression", "expression": "expression", "语气": "expression",
    # 性格档：注意不能叫「style」——那个词已经归「说法/口头禅」了，两回事
    "性格": "persona", "脾气": "persona", "persona": "persona",
    # 曾用名：换过名的号占多数，叫三年前的名字是最常见的情形
    "曾用名": "nicks", "昵称": "nicks", "曾用昵称": "nicks",
    "nick": "nicks", "names": "nicks",
    # 表情包：看状态 / 开关 / 调概率
    "表情包": "meme", "表情": "meme", "meme": "meme",
    # 查某张图的梗（站上的「大肥鱼说」+ 出处）
    "梗": "story", "什么梗": "story", "story": "story",
    # 最近还在不在说话、哪天说了几句（和 #人物 的累计画像互补）
    "发言": "speak", "说话": "speak", "活跃": "speak", "speak": "speak",
    # 自定义图：自己挂「说这个词就发这张」
    "图": "custom", "图库": "custom", "自定义图": "custom", "custom": "custom",
    # 群消息 webhook：外部脚本往群里发文字/图片，每群一个 token
    "webhook": "webhook", "钩子": "webhook", "回调": "webhook", "推送": "webhook",
}

SUB_ADD = {"加", "添加", "add", "+", "新增"}
SUB_DEL = {"删", "删除", "移除", "del", "rm", "remove", "-", "退"}
# 撤回「最后加的那张」。加错了要能只修这一步——整个词删掉重来等于把
# 攒好的七八张全扔了，人就不愿意往一个词上多攒图了。
SUB_UNDO = {"撤", "撤回", "撤销", "undo", "back"}
SUB_LIST = {"", "列表", "list", "ls"}
ON = {"开", "开启", "on", "1", "是", "true"}
OFF = {"关", "关闭", "off", "0", "否", "false"}
REC_ALL = {"全部", "所有", "all"}
REC_AT = {"仅at", "at", "只at", "atonly", "仅@"}

# #设置 的键别名 → 配置点路径
SET_KEYS = {
    "账单": "billing.enabled", "记账": "billing.enabled",
    "输入单价": "billing.price_in", "输出单价": "billing.price_out",
    "缓存单价": "billing.price_cached", "高峰倍数": "billing.peak_x",
    "对账": "billing.balance_check", "余额对账": "billing.balance_check",
    "k": "reply.k", "条数": "reply.k", "检索条数": "reply.k",
    "budget": "reply.budget", "预算": "reply.budget",
    "min_score": "reply.min_score", "分数": "reply.min_score",
    "cooldown": "reply.cooldown", "冷却": "reply.cooldown",
    "max_chars": "reply.max_chars", "字数": "reply.max_chars",
    "max_tokens": "reply.max_tokens", "长度": "reply.max_tokens",
    "生成上限": "reply.max_tokens",
    "temperature": "reply.temperature", "温度": "reply.temperature",
    "prefix": "prefix", "前缀": "prefix",
    # 角色相关
    "白饭": "persona.bowl_max", "饭量": "persona.bowl_max",
    "掉饭": "persona.decay_hours", "饿": "persona.weak_below",
    # 「半衰期」已经被词表占用了，情绪的单独给一个名字，避免歧义
    "情绪半衰期": "persona.va_half_life_min", "心情半衰期": "persona.va_half_life_min",
    "投喂量": "persona.feed_command",
    "概率": "chatter.chance", "接话": "chatter.chance",
    "上下文": "chatter.context_n", "冒泡": "chatter.idle_minutes",
    "主动": "chatter.enabled", "插话": "chatter.enabled",
    "判断": "chatter.judge",
    # 限流三项原先只能改配置文件，等于「想调频率就得上服务器」，补上别名
    "每小时": "chatter.max_per_hour", "上限": "chatter.max_per_hour",
    "刷屏": "chatter.max_per_hour", "频率": "chatter.max_per_hour",
    "间隔": "chatter.min_gap_min", "冷场": "chatter.min_gap_min",
    # 冒泡的免打扰时段。起止成对设，起 > 止表示跨零点（如 22 到 6）
    "静音起": "chatter.idle_quiet_from", "免打扰起": "chatter.idle_quiet_from",
    "静音止": "chatter.idle_quiet_to", "免打扰止": "chatter.idle_quiet_to",
    # 复读（+1）。「复读」给次数——开关默认是开的，要关用「复读开关」，
    # 一个词只指向一个配置点，否则 #设置 复读 关 / 复读 4 会互相打架
    "复读": "chatter.echo_repeat", "加一": "chatter.echo_repeat",
    "复读开关": "chatter.echo_enabled", "跟队形": "chatter.echo_enabled",
    "复读间隔": "chatter.echo_gap_min", "复读长度": "chatter.echo_max_len",
    # 被复读（1.26）：有人照抄我刚说的话。一个词一个配置点。
    "被复读": "chatter.mimic_enabled", "被复读开关": "chatter.mimic_enabled",
    "被复读间隔": "chatter.mimic_cooldown_s", "被复读窗口": "chatter.mimic_window_s",
    "被复读长度": "chatter.mimic_min_len",
    "最短": "chatter.min_len", "长度门槛": "chatter.min_len",
    # 「引用回复我」算不算在叫我。默认算；关了以后引用回复只在日志里留一行
    "引用算@": "reply.quote_as_at", "引用算at": "reply.quote_as_at",
    "引用回复": "reply.quote_as_at",
    # 问人类问题（我是谁/记得我吗/咱俩什么关系）改读事实卡而不是检索
    "事实卡": "reply.person_facts", "问人": "reply.person_facts",
    # 用群里几句真人原话当示例（few-shot）。0 = 不用，AI 味会明显回来
    "示例": "reply.few_shot", "原话": "reply.few_shot",
    # 白饭要不要真的影响话长短和主动性
    "饱腹": "persona.bowl_affects", "饿影响": "persona.bowl_affects",
    # 白饭自愈：饿着又没人喂的时候，隔 40 分钟~2 小时自己偷吃 3~8 碗（夜里不吃）
    "偷吃": "persona.snack_enabled", "自愈": "persona.snack_enabled",
    "偷吃线": "persona.snack_below", "偷吃上限": "persona.snack_cap",
    "开口间隔": "persona.snack_talk_gap_min",
    # 白饭组剩下的英文项：这些原来只能写全路径，#可调 里显示成英文没法用
    "饭量起点": "persona.bowl_start", "投喂间隔": "persona.feed_gap_s",
    # 连续投喂应对（1.27）。一个词一个配置点，别和「投喂间隔」混。
    "投喂应对": "persona.feed_scene_enabled", "连喂开关": "persona.feed_scene_enabled",
    "吃撑阈值": "persona.feed_full_ratio", "连喂次数": "persona.feed_again_n",
    "连喂窗口": "persona.feed_again_window_s", "投喂去重": "persona.feed_dedup",
    "随口投喂": "persona.feed_text", "每句扣饭": "persona.per_reply",
    "夜里起": "persona.night_from", "夜里止": "persona.night_to",
    "偷吃最少": "persona.snack_amount_min", "偷吃最多": "persona.snack_amount_max",
    "偷吃间隔最短": "persona.snack_gap_min", "偷吃间隔最长": "persona.snack_gap_max",
    "偷吃概率": "persona.snack_talk_chance",
    "偷吃台词": "persona.snack_talk_llm",   # 开 = 让模型临场编（默认从文案池抽）
    # 夜里的自然消耗（默认 0-10 点，5 小时掉一碗）
    "夜耗": "persona.night_decay_hours", "夜里掉饭": "persona.night_decay_hours",
    # 精力：第二条轨。以前只能改配置文件，等于「觉得它太蔫了也调不了」
    "精力": "energy.enabled", "精力开关": "energy.enabled",
    "精力恢复": "energy.per_msg", "精力消耗": "energy.per_reply",
    "精力衰减": "energy.decay_per_hour", "夜里精力": "energy.night_gain_per_hour",
    "精力起点": "energy.start", "精神线": "energy.high", "疲累线": "energy.low",
    # 性格档：说的是提示词里那几行脾气，外形和记忆不变
    "性格": "persona.style", "人格": "persona.style", "脾气": "persona.style",
    # 表情包三项概率。新项名字必须带「图」字：「偷吃概率」早就是
    # persona.snack_talk_chance（偷吃完嘟囔的概率），「冒泡概率」早先是
    # chatter 的近邻称呼。同名后写会覆盖前面的字典项，把旧入口顶掉——
    # 用户报的就是这个。旧别名保持原样，新项只加新名字。
    "表情包概率": "meme.chance", "表情概率": "meme.chance",
    "冒泡图概率": "meme.chance_idle", "偷吃图概率": "meme.chance_sneak",
    "冒泡出图": "meme.chance_idle", "偷吃出图": "meme.chance_sneak",
    # 表情包剩下几项原来只能写全路径，#可调 里显示成英文看不懂，补齐
    "表情开关": "meme.enabled", "表情上限": "meme.max_per_hour",
    "冒泡图上限": "meme.max_idle_per_hour", "偷吃图上限": "meme.max_sneak_per_hour",
    "表情字数": "meme.max_chars", "表情冷却": "meme.cooldown_s",
    "梗文案联网": "meme.story_online",
    # 记录与记忆：这几个原来只能写全路径，#可调 里是英文
    "记录开关": "record.enabled", "记录范围": "record.all",
    "记忆整理阈值": "record.consolidate_floor",
    "记忆整理半衰期": "record.consolidate_half_life",
    # 向量检索（是否把向量拼进提示词）
    "向量注入": "reply.embed",
    # 菜价
    "菜价缓存": "veg.cache_min",
    "读图": "vision.enabled", "读图开关": "vision.enabled",
    "图片描述": "vision.describe", "图描述": "vision.describe",
    "图缓存大小": "vision.max_mb", "图缓存容量": "vision.max_mb",
    "图缓存天数": "vision.max_days", "图保留天数": "vision.max_days",
    # @ 探针：排查「明明 @ 了却没认出来」时打开
    "@探针": "log.at_probe",
    # 自定义图：开关和同词冷却
    "图库": "custom.enabled", "自定义图": "custom.enabled",
    "图冷却": "custom.cooldown_s", "图间隔": "custom.cooldown_s",
    # 连发合并：群友把一件事拆几条发，等他说完再一起看
    "合并": "merge.enabled", "连发": "merge.enabled",
    "合并等待": "merge.quiet_s", "等他说完": "merge.quiet_s",
    "合并上限": "merge.max_wait_s", "最多等": "merge.max_wait_s",
    # 会话窗口：聊起来之后不 @ 也接着判断要不要接
    "跟聊": "follow.enabled", "接着聊": "follow.enabled",
    "连回": "follow.max_reply", "连回上限": "follow.max_reply",
    "窗口": "follow.life_max_min", "窗口分钟": "follow.life_max_min",
    "主人物": "follow.lead_idle_s", "空档": "follow.lead_idle_s",
    "冒泡窗口": "follow.idle_window_s", "等人接话": "follow.idle_window_s",
    # 「插话」从 1.4.1 起就是 follow.join，把 chatter.enabled 的旧名顶掉了。
    # 这里恢复：chatter.enabled 有「主动」当正名，但「插话」在帮助和老配置里
    # 都指向它；follow.join 改用「让别人插话」这组名字，语义也更准。
    "让别人插话": "follow.join", "允许插话": "follow.join",
    # 被 @ 时判关联的门槛：这一轮连回了几条才值得为「不被打断」花一次调用
    "判关联": "follow.join_min_reply", "关联门槛": "follow.join_min_reply",
    "跟聊频率": "follow.max_per_hour",
    "窗口上限": "follow.abs_max", "接话概率": "follow.chance",
    # 插话窗（chatwin）：插话开的那一轮的短失效参数，别和 follow 的别名撞
    "插话空档": "chatwin.lead_idle_s", "插话窗口": "chatwin.life_max_min",
    "插话连回": "chatwin.max_reply", "插话上限": "chatwin.abs_max",
    # 静默：被嫌话多/叫安静后闭嘴一阵（被 @ 不受影响）
    "静默": "chatter.quiet_enabled", "静默开关": "chatter.quiet_enabled",
    "静默时长": "chatter.quiet_seconds", "安静时长": "chatter.quiet_seconds",
    "跟聊硬判": "follow.hard", "跟聊判断": "follow.judge",
    "主人物判断": "follow.lead_judge", "短句长度": "merge.fast_len",
    # 引用回复三档：auto / always / never
    "引用": "reply.quote", "引用方式": "reply.quote",
    # 排查用：把每条群消息打一行（谁、有没有 @ 我、多少字），查完记得关
    "收信日志": "log.recv", "收信": "log.recv",
    # 画像三项。注意「画像」在这里是配置键（#设置 画像 关），
    # 单独发 #画像 走的是查看统计的动词分支，两者不冲突。
    "画像": "portrait.enabled", "注入": "portrait.inject",
    "成员词门槛": "portrait.member_term_min", "回填天数": "portrait.recent_window_days",
    "自我频率": "portrait.self_every", "自我保留": "portrait.self_keep",
    "自我": "portrait.self_enabled", "自我认知": "portrait.self_enabled",
    "画像预算": "portrait.budget", "说法门槛": "portrait.term_min",
    "半衰期": "portrait.half_life_days", "衰减": "portrait.half_life_days",
    "通用词": "portrait.common_ratio", "通用词比例": "portrait.common_ratio",
    # 表达两项：总开关和每次挑几条
    "表达": "expression.enabled", "语气": "expression.enabled",
    "表达注入": "expression.inject",
    "表达条数": "expression.pick", "表达预算": "expression.budget",
    # 记忆整理：0 = 不整理
    "整理": "record.consolidate_hours", "记忆整理": "record.consolidate_hours",
    # 记忆库/画像归属哪个群。记忆库是单 scope 的，scope 名不是群号，
    # 回填画像只能靠这一项知道历史属于谁——不填就可能记到没人查的 gid 上。
    "归属群": "record.group", "主群": "record.group", "记忆群": "record.group",
    # 向量模型是字符串项，走 STR_KEYS
    "向量": "llm.embed_model", "embed": "llm.embed_model",
    # 接口三项是字符串，走单独的 STR_KEYS 分支（数字规则管不到）
    "key": "llm.api_key", "密钥": "llm.api_key", "apikey": "llm.api_key",
    "url": "llm.base_url", "接口": "llm.base_url", "地址": "llm.base_url",
    "模型": "llm.model", "model": "llm.model",
    # 群消息 webhook 总开关（tokens 是 dict，用 #webhook 命令管，不在 #设置 里）
    "webhook": "webhook.enabled", "推送": "webhook.enabled",
    "钩开关": "webhook.enabled",
    # 公网地址前缀：#webhook 生成 时拼出完整 URL
    "webhook地址": "webhook.base_url", "钩子地址": "webhook.base_url",
    "推送地址": "webhook.base_url", "webhookurl": "webhook.base_url",
    # 掉线缓存 / 请求日志（发不出去先排队、恢复后补发；每条 POST 留痕）
    "缓存开关": "webhook.queue_enabled", "待发缓存": "webhook.queue_enabled",
    "缓存上限": "webhook.queue_max", "补发间隔": "webhook.replay_gap_s",
    "补发重试": "webhook.replay_max_tries", "缓存时长": "webhook.queue_ttl_s",
    "日志开关": "webhook.log_enabled", "日志上限": "webhook.log_max_kb",
}

# 字符串项：字段 → (中文名, 是否敏感)
STR_KEYS = {
    "llm.api_key": ("模型 key", True),
    "llm.base_url": ("接口地址", False),
    "llm.model": ("模型名", False),
    "llm.embed_model": ("向量模型", False),
    "record.group": ("记忆库归属群", False),
    "reply.quote": ("引用回复", False),
    "persona.style": ("性格档", False),
    "webhook.base_url": ("webhook 公网地址", False),
}

# 「清空」的几种说法：清掉后回落到环境变量 / 内置默认
CLEAR_WORDS = {"空", "清空", "默认", "-", "none", "null", '""', "''"}

# BOOL / STR 项没有 label 字段（NUM_RULES 才有），#可调 里光秃秃一个
# 「开 / 关」看不出管什么。这里补一份说明，和 NUM_RULES 的 label 一起用。
# 写法按「现在是什么状态」而不是「开了会怎样」——第一行已经显示了当前值，
# 说明接着往下说才不重复。
TUNABLE_DESC = {
    "billing.enabled": "是否记录每次模型调用的 token 用量",
    "billing.balance_check": "查账单时是否拉官方余额做实扣对账",
    "webhook.enabled": "是否接受外部 POST 往群里发消息（token 用 #webhook 生成）",
    "webhook.base_url": "生成 token 时拼出的公网前缀，留空只给相对路径",
    "webhook.queue_enabled": "掉线发不出去时是否缓存、恢复后逐条补发",
    "webhook.log_enabled": "是否把每条 webhook 的来源 IP/时间/内容记进日志",
    "record.enabled": "是否把群聊写进记忆库",
    "record.all": "记全部消息还是只记 @ 我的",
    "chatter.enabled": "没人叫时要不要主动接话",
    "chatter.judge": "接话前要不要先问模型判断",
    "chatter.echo_enabled": "别人刷同一句话时跟着复读",
    "chatter.mimic_enabled": "有人照抄我刚说的话时，调侃一句+发张表情包",
    "chatter.mimic_min_len": "被复读的原话至少几个字才算",
    "chatter.mimic_cooldown_s": "被复读后隔多少秒才肯再回应",
    "chatter.mimic_window_s": "多久以内我说的话被照抄才算被复读",
    "chatter.quiet_enabled": "被嫌话多/叫安静后是否进入静默（被 @ 不受影响）",
    "chatter.quiet_seconds": "被嫌话多/叫安静后静默多少秒",
    "portrait.enabled": "是否采集人物画像",
    "portrait.inject": "是否把画像注入提示词（记归记）",
    "portrait.self_enabled": "是否让模型定期总结自己的处境",
    "persona.bowl_affects": "白饭多少要不要影响语气",
    "persona.feed_scene_enabled": "连续投喂/碗满/喂太急时改用短话回应（不扣饭）",
    "persona.feed_dedup": "单次投喂回复和上次太像时换一句",
    "persona.snack_enabled": "饿着没人喂时是否自己加饭",
    "persona.snack_talk_llm": "偷吃台词让模型现编还是从本地池抽",
    "energy.enabled": "精力系统是否生效",
    "merge.enabled": "群友连发短句是否合并成一次回答",
    "meme.enabled": "短回复是否可以换成表情包",
    "meme.story_online": "查梗文案时是否先联网抓",
    "follow.enabled": "聊起来后不 @ 是否也接着回",
    "follow.hard": "窗口里是否强制接话（不管关联）",
    "follow.judge": "窗口中的话是否判关联",
    "follow.join": "有窗口时别人能不能被判进来",
    "follow.lead_judge": "主人物说话时是否也判关联",
    "reply.embed": "检索时是否用向量（要先回填）",
    "reply.quote_as_at": "引用回复算不算在叫我",
    "reply.person_facts": "问「我是谁」时是否读事实卡",
    "log.recv": "每条群消息打一行收信日志",
    "log.at_probe": "@ 没认出来时打近似号提示",
    "custom.enabled": "自定义图功能是否开",
    "expression.enabled": "是否把学到的说话样子注入",
    "expression.inject": "表达库是否参与生成",
    "vision.enabled": "图片是否下载到本地再送给模型",
    "vision.describe": "是否为图片生成文字描述存进上下文",
    "llm.api_key": "模型密钥，只显示前后几位",
    "llm.base_url": "接口地址，留空跟随环境变量",
    "llm.model": "模型名，留空跟随环境变量",
    "llm.embed_model": "向量模型名，留空不启用向量",
    "record.group": "记忆库归属哪个群（多群隔离）",
    "reply.quote": "回复是否带引用原消息",
    "persona.style": "性格档：乖巧或傲娇",
}

# #可调 的分组。按配置路径前缀切，不另存一份「可改项清单」——
# 那份清单要是手写，加配置项时必然漏，而且当前值会过时。
# 这里只分组，具体项目从 NUM_RULES / BOOL_PATHS / STR_KEYS 现算。
TUNABLE_GROUPS = [
    ("账单", ("billing.",), "token 记账开关、单价、高峰倍数、余额对账"),
    ("推送", ("webhook.",), "群消息 webhook 总开关（token 用 #webhook 管）"),
    ("回复", ("reply.",), "检索、字数、冷却、引用、示例"),
    ("接话", ("chatter.",), "接话概率、复读、静音时段、被嫌话多后的静默"),
    ("窗口", ("follow.", "chatwin.", "merge."), "聊起来之后：窗口、连回、插话、合并；插话窗单独短参数"),
    ("白饭", ("persona.bowl", "persona.feed", "persona.night", "persona.per_reply",
              "persona.style", "persona.va", "persona.decay_hours", "persona.weak_below"),
     "饭量、投喂、昼夜、性格"),
    ("偷吃", ("persona.snack",), "偷吃线、间隔、嘟囔概率"),
    ("精力", ("energy.",), "精力的恢复、消耗、昼夜"),
    ("表情", ("meme.",), "表情包概率、上限、冷却"),
    ("画像", ("portrait.", "expression."), "词表、注入、表达"),
    ("记忆", ("record.",), "记录范围、归属群、整理"),
    ("模型", ("llm.",), "key、接口、模型名（key 只显示前后几位）"),
    ("自定义", ("custom.",), "自定义图开关、冷却"),
    ("菜价", ("veg.",), "菜价缓存"),
    ("读图", ("vision.",), "本地图片缓存的开关、容量、天数"),
    ("排查", ("log.",), "收信日志、@ 探针"),
]

HELP = """命令速查 · 只有管理号能用，且只在私聊生效（群里发一律不回应）
例外：#投喂 谁都能发，那是玩法，也只有它在群里会回应

【先看这个】
#可调        所有能改的值：分组、当前值、改法（例：#可调 回复、#可调 白饭）
#状态        整体现状：群、管理号、模型、库规模、白饭和心情
#账单        token 用量、估算花费、官方余额实扣对账
#账单 昨天    也认：7（近7天）、群、12-10、12-08~12-10、时段（峰谷/小时）
#帮助        这张表

【管人和群】
#群          列出应答群和只听群；#群 加 123456 / #群 删 123456
#群 听 加 123456   加只听群（照记不发言）；#群 听 删 123456 / #群 听 列出
#管理        列出管理号；#管理 123456 只留一个 / #管理 加 / #管理 删
#记录 开 / 关   是否写进记忆库；#记录 全部 / 仅at 记哪些消息
#webhook     群消息推送：格式（发什么 JSON）/列表/生成 群号/删除 群号/开/关
             #webhook 格式   看完整发送格式要求（图片 base64 只认 data:image/png;base64,...）
             #webhook 待发   看掉线缓存了几条（恢复后自动逐条补发）；#webhook 清缓存 清空
             #设置 webhook地址 https://域名  设置公网地址，生成时给完整 URL
#人物        说话最多的人（私聊默认主群，可带群号）；#人物 张三 看详情
#人物 称呼    登记过的叫法；#人物 称呼 加 老张 123456 / 删 老张
#曾用名 张三   这人换过哪些昵称（也认 QQ 号）

【怎么说话】
#性格        看性格档；#性格 傲娇 / 乖巧 切换（两档）
#说法        这个群反复出现的说法（会拼进提示词）
#画像        采集规模、注入预算、自我认知开关
#表达        学到的说话样子、分数；#表达 学 120 学一遍（花钱，等二三十秒）
#表达 清 40   只留分数最高的 40 条
#表情包      开关、三类概率、上限、冷却
#图          自定义图：词表、每个词几张
#图 加 关键词  引用一张图再发；同一个词再加就是攒随机池
#图 撤 / 删 关键词  撤最后一张 / 删掉整个词
#梗 1171     某张表情包是什么梗（也认关键词，如 #梗 白饭）
#发言 张三    最近每天说几句；末尾加天数（#发言 张三 14）

【改数值】
#可调 组名     ← 查当前值和改法，从这里开始
#设置 名字 值   直接改；认中文别名、英文短名、配置路径
#设置 k 清空    key / url / 模型 三项清空 = 跟随环境变量（key 只许私聊）

【其他】
今日菜价     群里 @ 我、或私聊发这四个字，出一张订阅菜价卡片（带星空码）
#投喂        谁都能发，给肥鱼加饭
#重载        立刻重读配置文件（平时改文件自动生效，这个用于马上核对）
#版本        当前版本号 + 最近几次更新的简要记录
#更新        私聊手动兜底触发更新（平时打包会自动触发，无需这个）
#账单        token 用量、估算花费、官方余额实扣对账
#账单 昨天    也认：7（近7天）、群、12-10、12-08~12-10、时段（峰谷/小时）
#帮助        这张表

数值项有 114 个，不在这里逐条列——发 #可调 看分组，再发 #可调 组名 看那组的当前值和可直接照抄的改法。"""


class Admin:
    """命令解析与执行。所有方法都在 Store 所属的那个工作线程里被调用。"""

    def __init__(self, cfg: Config, path: str, stats=None, on_record=None,
                 dry_run: bool = False, self_id: str = "", on_llm=None,
                 persona=None, profiles=None, expressions=None, on_learn=None,
                 resolver=None, nicks=None, meme_info=None, meme_story=None,
                 meme_refresh=None, speak_stats=None, custom_info=None,
                 custom_add=None, custom_del=None, custom_keys=None,
                 msg_image=None, custom_undo=None, on_bill=None, on_update=None,
                 on_version=None, on_webhook_queue=None, on_webhook_clear=None):
        self.cfg = cfg
        self.path = path
        self.stats = stats              # () -> dict，取运行时规模
        self.on_record = on_record      # (bool) -> None，同步 live.enabled
        # () -> None：接口三项改完要重算 Bot.llm_args。不通知的话会出现
        # 「命令回你改好了、下一条提问还在用旧 key」，而且日志里毫无痕迹。
        self.on_llm = on_llm
        # (gid) -> str：取某个群的白饭/情绪状态，给 #状态 用
        self.persona = persona
        # () -> Portrait|None：画像实例是 boot() 之后才有的，所以用取值函数
        # 而不是直接传对象，否则 Admin 在 __init__ 里只能拿到 None
        self._profiles = profiles
        # 同上：表达实例在 boot() 之后才有
        self._exprs = expressions
        # (gid, samples, batch, dry_run) -> dict：真的去调模型学表达。
        # 采样要用记忆库连接、调用要用最新的 key，这些都只有 Bot 手上有，
        # Admin 不引进来（否则命令层就跟 DB 绑死了，也没法单测）。
        self.on_learn = on_learn
        # (名字) -> {"qq":…}|None：查导入库的昵称历史（曾用名）。
        # 画像表里只有「当前昵称」，而 66.9% 的号换过名，叫三年前的名字最正常。
        # 这个能力在 QQIndex 上，Admin 不直接持有它，所以传一个函数进来。
        self.resolver = resolver
        # (qq) -> {"qq","current","rows":[(昵称, 次数, 最近时间)]}：查曾用名。
        # 昵称历史在导入库里（nick_history），只有 QQIndex 拿得到，所以同样用回调。
        self.nicks = nicks
        # () -> dict：#表情包 用。缓存目录/张数这些只有 Bot 知道（它管着 /data），
        # Admin 不碰文件系统，所以同样走回调。
        self.meme_info = meme_info
        # (stem) -> (标题, 梗说明, 出处)：查文案。联网抓取和缓存都在 Bot 那边，
        # Admin 不碰网也不碰 /data。
        self.meme_story = meme_story
        # (notify_qq) -> str：从站上拉一次目录（后台线程，抓完私聊通知）。
        self.meme_refresh = meme_refresh
        # (gid, qq, days) -> dict：最近 N 天的发言分布。查库只能在 Bot 那边做。
        self.speak_stats = speak_stats
        # 自定义图三件，同样走回调：图片字节要落 /data，Admin 不碰文件系统。
        #   custom_info() -> dict      现状（几个词、目录、冷却）
        #   custom_add(key, bytes)    存图 + 记词
        #   custom_keys() -> [str]    词表（按长度排好，用来给「你是指」提示）
        self.custom_info = custom_info
        self.custom_add = custom_add
        self.custom_del = custom_del
        # custom_undo(key) -> (bool, str)：撤掉最后加的那张
        self.custom_undo = custom_undo
        # () -> dict：token 账单汇总。只有 Bot 知道 db 路径，所以走回调。
        self.on_bill = on_bill
        # (qq) -> {"ok":bool,"message":str}：私聊 #更新 发起服务器更新。
        # 真正执行在宿主机的计划任务里，回调只负责往 /data 写信箱文件。
        self.on_update = on_update
        self.on_version = on_version
        # () -> dict：#webhook 待发 查掉线缓存状态（条数/最老时间/开关）。
        # () -> int：#webhook 清缓存 清空缓存，返回清掉几条。Admin 不碰文件。
        self.on_webhook_queue = on_webhook_queue
        self.on_webhook_clear = on_webhook_clear
        self.custom_keys = custom_keys
        # 这条命令要读「引用那条消息里的图」，只能从 NapCat 的 get_msg 拿
        # （事件里的 message 段只有那张图的临时 URL，几小时就 403）。
        # 下载和解析都在 Bot 那边，Admin 只说要哪条。
        self.msg_image = msg_image
        self.dry_run = dry_run
        # 机器人自己的号。用来拦住「把机器人号设成管理号」——它发的消息在入口
        # 就被当成机器人自己的过滤掉，设了也永远收不到命令，是最容易踩的坑。
        self.self_id = str(self_id or "")

    # ── 识别 ─────────────────────────────────────────────
    def _strip_prefix(self, text: str) -> tuple[str, bool]:
        """去掉命令前缀，返回 (剩下的话, 是否带了前缀)。

        match() 和 run() 共用这一份：run() 平时收到的是 match() 已经剥过前缀的
        结果，但直接传原始「#帮助」进来也得认——两处各写一遍迟早会不一致。
        """
        t = (text or "").strip()
        p = str(self.cfg.get("prefix") or "#")
        for cand in (p, "/", "／"):
            if cand and t.startswith(cand):
                return t[len(cand):].strip(), True
        return t, False

    def match(self, text: str) -> str | None:
        """是不是管理命令？返回去掉前缀后的命令串，不是则 None。

        不带前缀也认，但要求整句就是一个动词（「@机器人 状态」这种短句）。
        「状态怎么样」长度超限、也不在动词表里，会正常走记忆检索。
        """
        if not text:
            return None
        t, had_prefix = self._strip_prefix(text)
        if not t:
            return None

        if not had_prefix:
            # 无前缀：必须极短且整句命中动词，避免把正常聊天当命令
            return t if (len(t) <= 6 and t.lower() in VERBS) else None

        head = t.split()[0].lower()
        return t if head in VERBS else None

    # ── 执行 ─────────────────────────────────────────────
    def run(self, qq: str, line: str, private: bool = False,
            gid: str = "", mid: str = "", reply_id: str = "") -> str | None:
        """执行命令，返回要回的话；None 表示静默。

        无权限时返回 None 而不是「你没权限」：静默是明确要求，而且回一句
        「你没权限」等于告诉对方这里有机器人在监听。

        private 用来区分命令来自私聊还是群。只有 key 这一项在乎：群消息所有
        成员都能看见，让它只在私聊里设。

        mid / reply_id 只给 #图 用：它要把某条消息里的图片存下来，
        优先认引用的那条（管理员引用图再发命令），其次认命令本身那条。
        """
        if not self.cfg.is_admin(qq):
            print(f"  [admin] 忽略 {qq} 的命令（非管理号，静默）")
            return None

        t, _ = self._strip_prefix(line)   # 带不带 # 都认
        parts = t.replace("\u3000", " ").split()
        if not parts:
            return None
        verb = VERBS.get(parts[0].lower())
        if verb is None:
            return None
        args = parts[1:]

        # 私聊里没有「当前群」，查询类命令允许把群号写在最前面
        # （#人物 966348161 张三）。没写就回落到主群，见 _qgid。
        # 统一在这里处理，免得四个命令各写一遍、各漏一个。
        if not gid and verb in ("who", "style", "portrait", "expression", "speak"):
            _g, args = self._split_gid_arg(args)
            if _g:
                gid = _g

        if verb == "help":
            return HELP
        if verb == "status":
            return self._status(gid)
        if verb == "bill":
            return self._bill(args, gid)
        if verb == "tunable":
            return self._tunable(args)
        if verb == "persona":
            return self._persona(args)
        if verb == "nicks":
            return self._nicks(args, gid)
        if verb == "meme":
            return self._meme(args, qq)
        if verb == "story":
            return self._story(args)
        if verb == "speak":
            return self._speak(args, gid)
        if verb == "group":
            return self._group(args)
        if verb == "record":
            return self._record(args)
        if verb == "set":
            return self._set(args, private)
        if verb == "admin":
            return self._admin(qq, args)
        if verb == "reload":
            return self._reload()
        if verb == "update":
            if not private:
                return "#更新 只在私聊里能用（更新会重启我，别在群里发）。"
            if not self.on_update:
                return "更新通道还没接上，等重启。"
            return self.on_update(qq)
        if verb == "version":
            return self.on_version() if self.on_version else "版本通道还没接上，等重启。"
        if verb == "who":
            return self._who(args, gid)
        if verb == "style":
            return self._style(gid)
        if verb == "portrait":
            return self._portrait(args, gid)
        if verb == "expression":
            return self._expression(args, gid, private)
        if verb == "custom":
            return self._custom(args, qq, private, reply_id or mid)
        if verb == "webhook":
            return self._webhook(args, gid, private)
        return None

    def _pf(self):
        """取画像实例。boot() 之前、或画像关了，都返回 None。"""
        try:
            p = self._profiles() if self._profiles else None
        except Exception:
            return None
        return p if p and getattr(p, "enabled", False) else None

    # ── 群号解析（私聊场景）──────────────────────────────

    def _all_groups(self) -> list[str]:
        """在看的全部群：会说话的 + 只听群。

        只听群也得算进来：主群常常就是只听那个（大群不插话，但语料全在
        它身上），画像几十万人也挂它名下。漏掉它，#状态 里就永远看不见
        主群有多少人，看着像画像没生效。
        """
        gs = [str(g) for g in (self.cfg.groups() or [])]
        for g in (self.cfg.listen_only() or []):
            g = str(g)
            if g not in gs:
                gs.append(g)
        return gs

    def _main_group(self) -> str:
        """主群：record.group 声明的那个；没声明就取在看的第一个群。"""
        declared = str(self.cfg.get("record.group") or "").strip()
        if declared:
            return declared
        gs = self._all_groups()
        return gs[0] if gs else ""

    def _qgid(self, gid: str) -> str:
        """画像查询实际用哪个群号。

        带 # 的命令基本都在私聊里发（群里发要么被忽略，要么是只听群不认
        命令），而私聊的 gid 是空的。原来四个查询命令都在这上面硬拒绝——
        「这个命令要在群里发」——等于它们根本没有可用的场合。

        私聊没有「当前群」这个概念，就回落到主群：那是语料和历史画像所在
        的地方，也是想问的东西。
        """
        if gid:
            return str(gid)
        return self._main_group()

    def _split_gid_arg(self, args: list[str]) -> tuple[str, list[str]]:
        """私聊里想在别的群查东西时，把群号写在最前面。

        #人物 966348161 张三 —— 第一个参数是正在看的群号才算，不然
        「#人物 123456」这种查 QQ 号的写法会被吃掉。
        """
        if args:
            a0 = str(args[0]).strip()
            if (a0.isdigit() and 5 <= len(a0) <= 12
                    and a0 in self._all_groups()):
                return a0, args[1:]
        return "", args

    # ── 画像三件 ─────────────────────────────────────────
    def _who(self, args: list[str], gid: str) -> str:
        p = self._pf()
        if not p:
            return "画像没开（配置文件里 portrait.enabled=true 才采）"
        # 私聊没有当前群，回落到主群；真要看别的群，把群号写在命令最前面
        gid = self._qgid(gid)
        if not gid:
            return "现在没配置任何群，先 #群 加 群号"
        # 称呼子命令必须先判断：否则「#人物 称呼 加 老张 123456」会被当成
        # 「一个叫『称呼』的人跟一个叫『加』的人熟不熟」。
        if args and args[0] in ("称呼", "别名", "叫法"):
            return self._alias(p, gid, list(args[1:]))
        if not args:
            rows = p.top_members(gid, 8)
            if not rows:
                return "这个群还没攒到画像：说几句话以后再看"
            lines = [f"说话最多的人（{gid}）"]
            for r in rows:
                card = p.member_card(gid, r["qq"]) or "（还没什么可说的）"
                lines.append(f"· {r['nick'] or r['qq']}：{card}")
            lines.append("要看某个人发 #人物 QQ号 或 #人物 昵称（默认给详细卡片）")
            return "\n".join(lines)

        # 详略开关：默认详细——发这条命令就是想了解一个人，「一句话」留作备选。
        # 放在最前面剥掉，否则「#人物 123456 简」会被当成「123456 和 简熟不熟」。
        words = list(args)
        verbose = True
        tail = words[-1].lower() if words else ""
        if tail in ("简", "简版", "一句", "brief", "short"):
            verbose = False
            words.pop()
        elif tail in ("详", "详细", "全", "detail", "full"):
            words.pop()
        if not words:
            return "看谁？发 #人物 QQ号（详细）或 #人物 QQ号 简"

        kw = " ".join(words).strip()

        # 两个人名当参数时，查的是「这俩人熟不熟」。昵称里可能有空格，
        # 所以先试着在第一个空格处切开——两边都能找到人才按两人处理。
        if len(words) >= 2:
            a_hit = p.find_member(gid, words[0])
            b_hit = p.find_member(gid, " ".join(words[1:])) if a_hit else None
            if a_hit and b_hit and a_hit["qq"] != b_hit["qq"]:
                return self._two(p, gid, a_hit, b_hit)

        hit = p.find_member(gid, kw)
        if not hit and self.resolver:
            # 画像表里只有当前昵称。叫人家三年前的名字，这里查不到是正常的，
            # 但导入库的 nick_history 里有——那才是「他以前叫这个」的出处。
            who = self.resolver(kw) or {}
            if who.get("qq"):
                hit = p.find_member(gid, str(who["qq"]))
        if not hit:
            return f"没找到「{kw}」的记录。可能他没说过话，或者昵称不一样\n（群里用的叫法要先登记：#人物 称呼 加 {kw} QQ号）"
        head = f"{hit['nick'] or hit['qq']}（{hit['qq']}）"
        if verbose:
            detail = p.member_detail(gid, hit["qq"])
            if detail:
                return f"{head}\n{detail}"
        # 关系不用另外拼：member_card 里已经带「常主动找谁」了，再加一遍会重复
        card = p.member_card(gid, hit["qq"]) or "（数据太少，说不上什么）"
        return f"{head}\n{card}"

    def _alias(self, p, gid: str, args: list[str]) -> str:
        """称呼的增删查。

        为什么单独留一组命令：群里叫「老张」「印刷佬」的人，QQ 昵称里很可能
        一个字都不沾。这类叫法不登记，任何匹配都查不到人——不是算法不够好，
        是信息根本不在库里。登记一次，之后 #人物 老张、提示词里「别人叫他」
        检索时把问句里的叫法换成真名，全都通了。
        """
        if not args:
            rows = p.alias_rows(gid)
            if not rows:
                return ("还没登记过叫法。\n"
                        "群里管人叫「老张」「印刷佬」这种，QQ 昵称里往往一个字都不沾，\n"
                        "不登记就永远查不到人：#人物 称呼 加 老张 123456")
            lines = [f"登记过的叫法（{gid}）："]
            for r in rows:
                nm = p.nick_of(gid, r["qq"]) or "（不在群里）"
                tag = "手填" if r["source"] == "manual" else "挖出来的"
                lines.append(f"· {r['alias']} → {nm}（{r['qq']}）{tag}")
            lines.append("删：发 #人物 称呼 删 老张")
            return "\n".join(lines)

        sub = args[0]
        if sub in SUB_ADD:
            if len(args) < 3:
                return "格式：#人物 称呼 加 老张 123456"
            alias, qq = args[1], args[2]
            return p.add_alias(gid, alias, qq, source="manual", conf=1.0)
        if sub in SUB_DEL:
            if len(args) < 2:
                return "格式：#人物 称呼 删 老张（群里有两个老张时，后面再带 QQ 号）"
            return p.del_alias(gid, args[1], args[2] if len(args) > 2 else "")
        # 不带子命令的「#人物 称呼 老张」当作查这个人被怎么叫
        alias = sub
        rows = [r for r in p.alias_rows(gid) if r["alias"] == alias]
        if not rows:
            return f"没人登记过「{alias}」。要登记：发 #人物 称呼 加 {alias} QQ号"
        lines = [f"「{alias}」可能是指："]
        for r in rows:
            nm = p.nick_of(gid, r["qq"]) or "（不在群里）"
            lines.append(f"· {nm}（{r['qq']}）")
        return "\n".join(lines)

    def _two(self, p, gid: str, a: dict, b: dict) -> str:
        """两个人的关系。原先 relationship() 写好了却没接进来，
        于是「谁跟谁熟」只有提示词里看得到，人发命令看不到。"""
        na = a["nick"] or a["qq"]
        nb = b["nick"] or b["qq"]
        txt, n = p.relationship(gid, a["qq"], b["qq"])
        back, n2 = p.relationship(gid, b["qq"], a["qq"])
        if not txt and not back:
            return f"{na} 和 {nb} 还没有过互动（@ 或引用回复都算）"
        lines = [f"{na} ↔ {nb}"]
        lines.append(f"· {na} 主动找 {nb}：{txt or '没主动过'}（折算 {n} 次）")
        lines.append(f"· {nb} 主动找 {na}：{back or '没主动过'}（折算 {n2} 次）")
        # 单向才说明问题：一头热和互相搭话，在群里是完全不同的两种人
        if n and not n2:
            lines.append(f"基本上只有 {na} 在找 {nb}")
        elif n2 and not n:
            lines.append(f"基本上只有 {nb} 在找 {na}")
        elif max(n, n2) >= 1 and min(n, n2) / max(n, n2) >= 0.5:
            lines.append("两个人来往得挺对等")
        return "\n".join(lines)

    def _style(self, gid: str) -> str:
        p = self._pf()
        if not p:
            return "画像没开"
        gid = self._qgid(gid)
        if not gid:
            return "现在没配置任何群"
        terms = p.group_style(gid, limit=12)
        if not terms:
            d = p.term_diag(gid) if hasattr(p, "term_diag") else {}
            if not d.get("all"):
                return (f"这个群（{gid}）的词表是空的。\n"
                        "多半是回填时门牌挂错了：数据挂在别的群号上，这里一个词都没有。\n"
                        "查：私聊发 #状态，看哪一行有「群说法」；或用 #设置 归属群 指对群号")
            if not d.get("ge"):
                return (f"学到 {d['all']} 个词，但没有一个出现到 {d['need']} 次。\n"
                        "消息量还不够，或者这些消息的时间跨度太短——再多聊几天就有了")
            return (f"学到 {d['all']} 个词，其中 {d['ge']} 个够 {d['need']} 次，"
                    f"但都被当成了通用词或成员昵称。\n"
                    "想让它们留下，把 #设置 通用词 调高（比如 0.8），"
                    "或在 #设置 说法门槛 里降低门槛")
        return (f"这个群常这么说（出现 ≥{self.cfg.get('portrait.term_min', 5)} 次）：\n"
                + "、".join(terms)
                + "\n\n这些词会拼进提示词，让她说话像这个群里的人")

    def _portrait(self, args: list[str], gid: str) -> str:
        p = self._pf()
        if not p:
            return ("画像：关\n"
                    "开：配置文件 portrait.enabled=true，或 #设置 画像 开")
        gid = self._qgid(gid)
        if not gid:
            return "现在没配置任何群，画像没有可看的对象"
        # 群说法表会随消息量一直长：长尾词（只出现一两次的）留着既没用又占注入预算，
        # 所以给一个手动清理入口，顺手把「表有多大」报出来让人知道该不该清
        if args and args[0].lower() in ("清理", "clean", "prune"):
            msg = p.prune(gid)
            return f"{msg}\n{p.stats(gid)}"
        on = self.cfg.get("portrait.inject", True)
        return "\n".join([
            p.stats(gid),
            f"注入：{'开' if on else '关（只记不注）'}"
            f"｜预算 {self.cfg.get('portrait.budget', 120)} 字",
            f"口头禅门槛：一个人出现 {self.cfg.get('portrait.member_term_min', 3)} 次",
            f"自我认知：{'开' if self.cfg.get('portrait.self_enabled') else '关'}"
            f"（开了才会花 token，默认关）",
            "看人：#人物 / #人物 昵称；看说法：#说法",
            "长尾词太多时发 #画像 清理（删掉只出现一次的）",
        ])

    # ── 表达 ─────────────────────────────────────────────
    def _expression(self, args: list[str], gid: str,
                    private: bool = False) -> str | None:
        """#表达：看 / 学 / 清。

        原来这里只「看」，学全靠上服务器敲命令。但管理号的活动场景就是私聊，
        要为了学一次去开终端，实际结果就是「永远不学」——状态里那个 0 条挂了
        好几天。现在加两条子命令，学仍然只在私聊触发（理由见 _expr_learn）。
        """
        e = None
        try:
            e = self._exprs() if self._exprs else None
        except Exception:
            e = None
        if not e or not getattr(e, "enabled", False):
            return ("表达：关\n开：配置文件 expression.enabled=true，或 #设置 表达 开")
        gid = self._qgid(gid)
        if not gid:
            return "现在没配置任何群，表达没有可看的对象"

        sub = (args[0].lower() if args else "")
        if sub in self.SUB_LEARN:
            return self._expr_learn(args[1:], gid, private)
        if sub in self.SUB_PRUNE:
            return self._expr_prune(args[1:], gid, e)
        return self._expr_show(args, gid, e)

    def _expr_show(self, args: list[str], gid: str, e) -> str:
        rows = e.list_all(gid)
        d = e.detail(gid)
        want = self._arg_int(args, 8, 1, 40, "条数")
        lines = [e.stats(gid)]
        if d.get("last"):
            lines[0] += f"（最近学于 {self._ago(d['last'])}）"
        lines.append(f"注入：{'开' if self.cfg.get('expression.inject') else '关'}"
                     f"｜每次 {self.cfg.get('expression.pick')} 条"
                     f"｜预算 {self.cfg.get('expression.budget')} 字")
        if d.get("n"):
            # 平均分是要看的：学第二遍时被重复提到的句子会涨，平均分该往上走。
            # 一直不涨说明每次采的都是新语料，该固定一批反复学。
            lines.append(f"分数：平均 {d.get('avg'):.2f} / 最高 {d.get('hi'):.2f}"
                         f"｜累计用过 {d.get('used')} 次")
            sc = "、".join(f"{s or '未分场景'} {c}" for s, c in d.get("scenes") or [])
            if sc:
                lines.append(f"分布：{sc}")
        if rows:
            lines.append("")
            for r in rows[:want]:
                lines.append(f"[{r['scene']}] {r['text']}"
                             f"（{r['score']:.2f}，用过 {r['n_used']} 次）")
            if len(rows) > want:
                lines.append(f"……还有 {len(rows) - want} 条（#表达 看 {min(len(rows), 40)}）")
            lines.append("")
            lines.append("再学一遍：#表达 学 120（私聊才认，几毛钱一次）"
                         f"｜精简：#表达 清 40")
        else:
            lines.append("")
            lines.append("还没学过。学要花 token，但要先有东西可学：")
            lines.append(f"  私聊发「#表达 学 120」——从记忆库抽 120 条群聊喂给模型，"
                         f"分 2 批调用，约 20~40 秒")
            if not self.on_learn:
                lines.append("  （当前进程没接上学接口，只能跑命令行 "
                             "python expression.py learn）")
        return "\n".join(lines)

    def _expr_learn(self, args: list[str], gid: str, private: bool) -> str | None:
        """学：唯一会花 token 的命令，两道锁——管理号（run 已拦）+ 私聊。

        第一道锁在 handle()：群里出现的命令消息一律静默吞掉，连 run() 都不进。
        这里是第二道：万一哪天有人为了「方便」把命令接回群里，花钱的操作不该
        跟着放行。两道锁都只做「不响应」，不做「拒绝并说明」——群里任何一句
        回话都是一次发言，而群规是除投喂不主动说话。
        """
        if not private:
            return None
        if not self.on_learn:
            return ("这个进程没接上学接口，只能用命令行：\n"
                    "docker exec -it qq-chat sh -c 'cd /app && python expression.py "
                    "learn --config /data/bot_config.json'")
        want = self._arg_int(args, 120, 30, 400, "样本数")
        r = self.on_learn(gid, want, 60, False)
        if not isinstance(r, dict):
            return f"学是跑了，但返回了什么看不懂：{r!r}"
        if r.get("error"):
            return f"没学成：{r['error']}"
        # 真跑一次 2 批调用要二三十秒，回来必须把「花了什么、换到多少」说清，
        # 否则下次没人敢再点。「新增」和「加分」要分开报：学第二遍时全是老句子，
        # 说成「入库 12 条」会让人以为重复写了一遍。
        new = int(r.get("new") or 0)
        bump = int(r.get("bumped") or 0)
        if new and bump:
            detail = f"新增 {new} 条，给已有的 {bump} 条加分"
        elif new:
            detail = f"新增 {new} 条"
        elif bump:
            detail = f"全是老句子，给 {bump} 条各加了一次分（这批语料很典型）"
        else:
            detail = "没提炼出可用的话（模型这批没给出东西，换个样本量再试）"
        lines = [f"学完了：采样 {r.get('samples')} 条（scope {r.get('scope')}）"
                 f"→ 调用 {r.get('calls')} 次，耗时 {r.get('seconds')} 秒",
                 detail]
        d = None
        try:
            e = self._exprs() if self._exprs else None
            d = e.detail(gid) if e else None
        except Exception:
            d = None
        if d and d.get("n"):
            lines.append(f"库里现在 {d['n']} 条，平均分 {d.get('avg'):.2f}")
        lines.append("同一句被多批同时提到会加分，所以隔一阵再学一遍比一次"
                     "学很多更划算；学多了用 #表达 清 40 收敛。")
        return "\n".join(lines)

    def _expr_prune(self, args: list[str], gid: str, e) -> str:
        keep = self._arg_int(args, 40, 5, 200, "保留条数")
        before = e.detail(gid).get("n") or 0
        if not before:
            return "库里一条都没有，没东西可清。先发「#表达 学 120」。"
        msg = e.prune(gid, keep)
        after = e.detail(gid).get("n") or 0
        if after == before:
            return (f"{msg}\n一条都没删：现在只有 {before} 条，没超过 {keep} 条的上限。")
        return (f"{msg}\n留 {after} 条（原来 {before} 条，删了 {before - after} 条）\n"
                f"删掉的是分数最低的——注入预算就那么多，库里有 200 条和 30 条"
                f"对模型来说没区别，只是挑中的那两条变随机。")

    @staticmethod
    def _arg_int(args: list[str], default: int, lo: int, hi: int,
                 label: str = "") -> int:
        """从参数里取一个小整数并卡在区间内。

        不用 _pick_num：那个要求 5-12 位，是给群号/QQ 号用的，120 这种样本数
        根本匹配不上。超出范围就夹住而不是报错——#表达 学 5000 的人真实意思
        是「尽量多」，回一句格式错误只会让人重发一遍。
        """
        for a in args or []:
            try:
                v = int(float(a))
            except (TypeError, ValueError):
                continue
            if v < lo:
                return lo
            if v > hi:
                return hi
            return v
        return default

    @staticmethod
    def _ago(ts: float) -> str:
        """把时间戳说成人话。状态里要的是「多久以前」，不是一串秒数。"""
        d = max(0.0, time.time() - float(ts or 0))
        if d < 90:
            return "刚刚"
        if d < 3600:
            return f"{int(d // 60)} 分钟前"
        if d < 86400:
            return f"{int(d // 3600)} 小时前"
        return f"{int(d // 86400)} 天前"

    # ── 可调项清单 ──────────────────────────────────────
    def _tunable_alias(self, path: str) -> str:
        """一个配置点最好用的中文别名。

        优先中文（人记这个），其次英文短名，最后才用配置路径末段。
        NUM_RULES 的 label 是说明不是名字（「每群每小时最多几张表情包」），
        太长，放不进一行，所以只在完全没有别名时才拿来截短用。
        """
        aliases = [k for k, v in SET_KEYS.items() if v == path]
        cn = [a for a in aliases if any("\u4e00" <= c <= "\u9fff" for c in a)]
        if cn:
            return min(cn, key=len)      # 「条数」比「检索条数」好打
        if aliases:
            return min(aliases, key=len)
        return path.split(".")[-1]

    def _tunable_value(self, path: str) -> str:
        v = self.cfg.get(path)
        if path == "llm.api_key":
            return mask_key(v)
        if isinstance(v, bool):
            return "开" if v else "关"
        if v is None or v == "":
            return "（未设置）"
        if isinstance(v, float):
            return f"{v:g}"
        return str(v)

    def _tunable_hint(self, path: str) -> str:
        """调整示例。给当前值一个温和的偏移，而不是范围上限——
        「#设置 偷吃线 499.5」这种照抄过去直接把玩法改废了。
        """
        rule = NUM_RULES.get(path)
        if rule:
            kind, lo, hi, _label = rule
            now = self.cfg.get(path)
            try:
                cur = float(now)
            except (TypeError, ValueError):
                cur = (lo + hi) / 2
            # 在原值上动 20%，至少动一格；再夹回合法范围。
            step = max(abs(cur) * 0.2, 1 if kind is int else 0.05)
            sample = cur + step if cur + step <= hi else cur - step
            sample = max(lo, min(hi, sample))
            # int 项必须给整数：NUM_RULES 的转换用 int(float(raw))，
            # 写「#设置 字数 60」能过，但显示成「9.6」会让人以为支持小数。
            if kind is int:
                sample = int(sample)
                if sample == cur:
                    sample = int(max(lo, min(hi, sample + 1)))
            val = f"{sample:g}" if isinstance(sample, float) else str(sample)
            return f"#设置 {self._tunable_alias(path)} {val}"
        if path in BOOL_PATHS:
            now = bool(self.cfg.get(path))
            return f"#设置 {self._tunable_alias(path)} {'关' if now else '开'}"
        if path in STR_KEYS:
            if path == "llm.api_key":
                return "#设置 key sk-xxx（只许私聊）"
            if path == "llm.base_url":
                return "#设置 url https://..."
            if path == "webhook.base_url":
                return "#设置 webhook地址 https://你的域名"
            if path == "reply.quote":
                return "#设置 引用 自动 / 总是 / 从不"
            if path == "persona.style":
                return "#性格 乖巧 / 傲娇"
            return f"#设置 {self._tunable_alias(path)} <新值>"
        return ""

    def _tunable(self, args: list[str]) -> str:
        """#可调 [组名] —— 看能改什么、现在多少、怎么改。

        为什么要它：帮助里只有「#设置 字数 40」这种孤立示例，看不到当前值；
        状态里只有「回复：50 字以内」，看不到该发什么命令改。两边各说一半，
        调一个值要来回翻。这里把两半合到一行，并且从规则表现算，不会过时。
        """
        from collections import defaultdict
        allp = set(NUM_RULES) | set(BOOL_PATHS) | set(STR_KEYS)
        by_group = {}
        used = set()
        for name, prefixes, _desc in TUNABLE_GROUPS:
            paths = sorted(p for p in allp if p.startswith(prefixes))
            by_group[name] = (prefixes, paths, _desc)
            used.update(paths)
        left = sorted(allp - used)          # 新加的配置项不能因为忘了分组就消失
        if left:
            by_group["其他"] = ((), left, "新加的、还没归类的项")

        if not args:
            lines = ["可调：发「#可调 组名」看那组的当前值和改法", ""]
            for name, (_pf, paths, desc) in by_group.items():
                if paths:
                    lines.append(f"  {name:<6s} {len(paths):>3d} 项  {desc}")
            lines.append("")
            lines.append(f"共 {len(allp)} 项。例：#可调 回复、#可调 表情、#可调 白饭")
            lines.append("另一种改法：#设置 字段名 新值（认中英文别名和配置路径）")
            lines.append("看整体现状发 #状态；看命令清单发 #帮助")
            return "\n".join(lines)

        q = args[0].lower()
        # 口语别名 → 正式组名，必须一一对应。别用「两个集合交叉」的写法——
        # 那样三个别名都会被排在前面的白饭组先截胡（表情包/画像与表达都返回白饭）。
        group_alias = {"白饭与精力": "白饭", "画像与表达": "画像", "表情包": "表情"}
        q = group_alias.get(q, q)
        picked = []
        for name, (_pf, paths, _desc) in by_group.items():
            if name.lower() == q:
                picked = paths
                title = name
                break
        if not picked:
            # 也认直接输入配置路径末段或别名，比如 #可调 字数
            alias = SET_KEYS.get(q)
            if alias and alias in allp:
                picked = [alias]
                title = self._tunable_alias(alias)
            elif q in allp:
                picked = [q]
                title = q
            else:
                return (f"没有「{args[0]}」这一组。发 #可调 看分组列表。")

        lines = [f"可调 · {title}（{len(picked)} 项）"]
        for p in picked:
            name = self._tunable_alias(p)
            val = self._tunable_value(p)
            hint = self._tunable_hint(p)
            # 说明从两处来：NUM_RULES 自带 label；BOOL/STR 用 TUNABLE_DESC。
            # 没有说明的项不硬凑——空着比编一句错话强。
            desc = ""
            rule = NUM_RULES.get(p)
            if rule:
                desc = rule[3]
            if not desc:
                desc = TUNABLE_DESC.get(p, "")
            lines.append(f"  {name:<10s} {val:<14s} {hint}")
            if desc:
                lines.append(f"      {desc}")
        lines.append("")
        lines.append("改完立刻生效；发 #状态 看整体。")
        return "\n".join(lines)

    # ── 状态 ─────────────────────────────────────────────
    def _bill(self, args: list[str], gid: str = "") -> str:
        """#账单：token 用量、分时段统计、官方余额对账。

        #账单                全部时间、全部群，带峰谷拆分；加「时段」看四时段
        #账单 7 / 30          近 7 / 30 天（也认 1）
        #账单 群              只看当前/主群（私聊回落到主群）
        #账单 今天/昨天/前天    按自然日（QQ_TZ_OFFSET，默认北京时间）
        #账单 12-10           某一天；#账单 12-08~12-10 一段日期
        #账单 上午/下午/晚上/凌晨  只看那几个小时
        #账单 9点-12点         指定小时段（也认 9:00-12:00）
        #账单 时段            专门看峰谷和小时分布
        参数可组合，例：#账单 昨天 群 时段
        """
        now = datetime.now(TZ)
        days = 0
        only_gid = False
        show_period = False
        t0 = t1 = None
        hours = None
        hint = ""

        def day_start(y, m, d, flex=False):
            try:
                dt = datetime(int(y), int(m), int(d), tzinfo=TZ)
            except (ValueError, TypeError):
                return None
            # 只写月日时，把未来的日期当去年（跨年那几天）
            if flex and dt.timestamp() > now.timestamp() + 86400:
                try:
                    dt = dt.replace(year=now.year - 1)
                except ValueError:
                    pass
            return dt.timestamp()

        for a in args:
            a = str(a).strip()
            if a in ("群", "本群", "group") or (a.isdigit() and 9 <= len(a) <= 10):
                only_gid = True
            elif a in ("时段", "分段", "峰谷", "period"):
                show_period = True
            elif a in ("今天", "今日", "today"):
                t0 = day_start(now.year, now.month, now.day)
                t1 = t0 + 86400 if t0 is not None else None
            elif a in ("昨天", "昨日", "yesterday"):
                d = now.date() - timedelta(days=1)
                t0 = day_start(d.year, d.month, d.day)
                t1 = t0 + 86400 if t0 is not None else None
            elif a == "前天":
                d = now.date() - timedelta(days=2)
                t0 = day_start(d.year, d.month, d.day)
                t1 = t0 + 86400 if t0 is not None else None
            elif a in ("凌晨", "上午", "下午", "晚上", "晚"):
                show_period = True
                hours = {"凌晨": (0, 6), "上午": (6, 12), "下午": (12, 18),
                         "晚上": (18, 24), "晚": (18, 24)}[a]
            elif (re.match(r"^\d{1,2}\s*点\s*[-~]\s*\d{1,2}\s*点$", a)
                  or re.match(r"^\d{1,2}:\d{2}\s*[-~]\s*\d{1,2}:\d{2}$", a)):
                if ":" in a:
                    hh = [int(x.split(":")[0]) for x in re.split(r"[-~]", a)]
                else:
                    hh = [int(x) for x in re.findall(r"\d+", a)[:2]]
                if len(hh) == 2 and 0 <= hh[0] < hh[1] <= 24:
                    hours, show_period = (hh[0], hh[1]), True
                else:
                    hint = "小时段写成 9点-12点 这种"
            elif (re.match(r"^\d{1,2}-\d{1,2}\s*[~～-]\s*\d{1,2}-\d{1,2}$", a)
                  or re.match(r"^\d{4}-\d{1,2}-\d{1,2}\s*[~～]\s*\d{4}-\d{1,2}-\d{1,2}$", a)):
                parts = re.split(r"\s*[~～]\s*", a)
                if len(parts) != 2:
                    parts = [a[:5], a[6:]]

                def parse_day(s):
                    p = s.split("-")
                    if len(p) == 3:
                        return day_start(*p)
                    if len(p) == 2:
                        return day_start(now.year, p[0], p[1], flex=True)
                    return None

                x, y = parse_day(parts[0]), parse_day(parts[1])
                if x is not None and y is not None and x <= y:
                    t0, t1 = x, y + 86400
                else:
                    hint = "日期没认出来，用 12-10 或 12-08~12-10"
            elif re.match(r"^\d{4}-\d{1,2}-\d{1,2}$", a):
                x = day_start(*a.split("-"))
                if x is not None:
                    t0, t1 = x, x + 86400
                else:
                    hint = "日期没认出来，用 2026-12-10 这种写法"
            elif re.match(r"^\d{1,2}-\d{1,2}$", a):
                m, d = a.split("-")
                x = day_start(now.year, m, d, flex=True)
                if x is not None:
                    t0, t1 = x, x + 86400
                else:
                    hint = "日期没认出来，用 12-10 这种写法"
            elif a.isdigit() and len(a) <= 3:
                days = int(a)
            elif a in ("天", "近7天"):
                days = 7
        if not self.cfg.get("billing.enabled", True):
            return "账单关着（#设置 账单 开 打开）"
        if not self.on_bill:
            return "账单还没接上，等重启"
        # 私聊里没有「当前群」，本群要回落到主群，否则拿空串去查一条也查不到
        want_gid = (gid or self._main_group()) if only_gid else None
        s = self.on_bill(days=days, gid=want_gid, t0=t0, t1=t1, hours=hours) or {}
        total = int(s.get("total") or 0)

        def n(x) -> str:
            x = int(x or 0)
            return f"{x/1000:.1f}k" if x >= 1000 else str(x)

        def cny(x) -> str:
            return f"¥{float(x or 0):.4f}"

        bal = s.get("balance") or {}
        if not total:
            msg = "还没有账单记录——发出第一条模型回复后就有了。"
            if bal.get("ok"):
                msg += f"\n账户余额 ¥{float(bal['total']):.2f}"
            return msg

        inp = int(s.get("fresh") or 0) + int(s.get("cached") or 0)
        if t0 is not None and t1 is not None:
            scope = (f"{datetime.fromtimestamp(t0, TZ):%m-%d} ~ "
                     f"{datetime.fromtimestamp(t1 - 1, TZ):%m-%d}")
        elif days:
            scope = f"近 {days} 天"
        else:
            scope = "全部时间"
        scope += (" · 本群" if only_gid else " · 全部群")
        if hours:
            scope += f" · {hours[0]}点-{hours[1]}点"
        lines = [
            f"账单 · {scope}（估算，按平台账单核对）",
            f"调用 {total} 次 · 输入 {n(inp)} · 输出 {n(s.get('out'))}"
            f"（缓存命中 {n(s.get('cached'))}）",
            f"合计 {cny(s.get('cost'))}",
        ]
        if s.get("by_tag"):
            lines.append("按用途：")
            for r in s["by_tag"][:8]:
                label = TAG_CN.get(r["tag"], r["tag"])
                lines.append(f"  {label}  {r['n']}次  "
                             f"入{n(r['in'])} 出{n(r['out'])} {cny(r['cost'])}")
        if (days or t0 is not None) and s.get("by_day"):
            lines.append("按天（最近）：")
            for r in s["by_day"][:5]:
                lines.append(f"  {r['day'][5:]}  入{n(r['in'])} 出{n(r['out'])} {cny(r['cost'])}")
        if s.get("by_peak") or (show_period and s.get("by_hour")):
            lines.append("分时段（估算）：")
            for r in s.get("by_peak") or []:
                lines.append(f"  {r['label']}  {r['n']}次  "
                             f"入{n(r['in'])} 出{n(r['out'])} {cny(r['cost'])}")
            if show_period or hours:
                for r in s.get("by_hour") or []:
                    lines.append(f"  {r['label']}  {r['n']}次  "
                                 f"入{n(r['in'])} 出{n(r['out'])} {cny(r['cost'])}")
        if bal:
            lines.append("官方对账：")
            if not bal.get("ok"):
                if not bal.get("disabled"):
                    lines.append(f"  余额没取到：{bal.get('error', '未知原因')}")
            else:
                flag = "可用" if bal.get("available") else "余额不足"
                lines.append(f"  账户余额 ¥{float(bal['total']):.2f}（{flag}）")
                if hours or t0 is not None:
                    lines.append("  注：余额实扣是账户全量，不随筛选变化")
                if bal.get("delta") is not None:
                    since = (datetime.fromtimestamp(bal["since"], TZ).strftime("%m-%d %H:%M")
                             if bal.get("since") else "?")
                    lines.append(f"  区间实扣 ¥{float(bal['delta']):.4f}（自 {since}）"
                                 f"｜本地估算 {cny(s.get('cost'))}")
                else:
                    lines.append("  下一次查账单可看区间实扣")
        lines.append("单价：#可调 账单 看（官方价会变，可改）")
        if hint:
            lines.append(hint)
        return "\n".join(lines)

    def _status(self, gid: str = "") -> str:
        gs = self.cfg.groups()
        ad = self.cfg.admins()
        r = self.cfg.get("reply") or {}
        s = {}
        if self.stats:
            try:
                s = self.stats() or {}
            except Exception as e:
                print(f"  [admin] 取运行状态失败: {e}")

        main_g = self._main_group()
        gs_txt = ("、".join(f"{g} ★主群" if str(g) == main_g else str(g) for g in gs)
                  if gs else "（空，现在不响应任何群）")
        lines = [
            "状态",
            f"群：{gs_txt}",
            f"管理号：{'、'.join(ad) if ad else '（未设置，命令全静默）'}",
            f"记录：{'开' if self.cfg.get('record.enabled') else '关'}"
            f"（{'全部消息' if self.cfg.get('record.all') else '仅 @ 我的'}）",
            f"检索：{r.get('k')} 条 / 注入 {r.get('budget')} token / 冷却 {r.get('cooldown')}s",
            f"回复：{r.get('max_chars')} 字以内 / 生成上限 {r.get('max_tokens')} token",
            f"性格：{self._style_label()}（发 #性格 傲娇 / #性格 乖巧 换）",
        ]
        # 主动接话的频率原先不显示，改了配置也没处核对，只能上服务器 grep
        c = self.cfg.get("chatter") or {}
        if not c.get("enabled"):
            lines.append("接话：关")
        else:
            idle = int(c.get("idle_minutes") or 0)
            if idle <= 0:
                idle_txt = "关"
            else:
                idle_txt = f"{idle} 分钟"
                qf = int(c.get("idle_quiet_from") or 0)
                qt = int(c.get("idle_quiet_to") or 0)
                if qf != qt:      # 起止相同表示不设免打扰，不占版面
                    idle_txt += f"（{qf}-{qt} 点不冒）"
            lines.append(
                f"接话：抽中 {float(c.get('chance') or 0):.0%}"
                f" / 每群每小时 ≤ {c.get('max_per_hour')} 次"
                f" / 间隔 ≥ {c.get('min_gap_min')} 分钟"
                f" / 判断{'开' if c.get('judge') else '关'}"
                f" / 冒泡 {idle_txt}"
            )
        lo = self.cfg.listen_only()
        if lo:
            # 标出主群：私聊时画像按群列，不标一眼看不出哪行是 482 人的那份
            main = main_g
            lo_txt = "、".join(f"{g} ★主群" if str(g) == main else str(g) for g in lo)
            lines.insert(2, f"只听群：{lo_txt}（只记录，不发言）")
        # 白饭/情绪是按群存的：群里发只报这个群，私聊发就把每个应答群各列一行。
        # 管理命令绝大多数是在私聊发的，原来这里 gid 为空就整段跳过，
        # 帮助里写着「看肥鱼的白饭和心情」却永远看不到——文档承诺了就得给。
        if self.persona:
            if gid:
                try:
                    lines.append(f"肥鱼：{self.persona(gid)}")
                except Exception as e:
                    print(f"  [admin] 取角色状态失败: {e}")
            else:
                for g in gs:
                    try:
                        txt = self.persona(g)
                    except Exception as e:
                        # 一个群取失败不该把整条状态拖没，其余群照常显示
                        print(f"  [admin] 取角色状态失败 {g}: {e}")
                        continue
                    if not txt:
                        continue
                    # 只有一个群时不带群号，省得看着像需要额外理解的东西
                    lines.append(f"肥鱼：{txt}" if len(gs) == 1
                                 else f"肥鱼（{g}）：{txt}")
        # 画像统计按群存，私聊没有「哪个群」，所以只在这里加一行数量概览；
        # 明细用 #画像 / #人物 / #说法 看
        p = self._pf()
        if p:
            if gid:
                lines.append(p.stats(gid))
            else:
                # 私聊没有当前群，就每个在看的群各报一行。原来这里只遍历
                # groups（会说话的群），主群若是只听群就永远不出现——
                # 而历史画像恰恰全在主群名下，看着像回填没生效。
                main = self._main_group()
                for g in self._all_groups():
                    tag = "（主群）" if g == main else ""
                    lines.append(f"画像 {g}{tag}：{p.stats(g).replace('画像：', '')}")
        # 表达紧挨着画像：两者都是「本地攒出来的印象」，放一起看着像一类东西
        try:
            e = self._exprs() if self._exprs else None
        except Exception:
            e = None
        if e and getattr(e, "enabled", False):
            if gid:
                lines.append(e.stats(gid))
            else:
                main = self._main_group()
                for g in self._all_groups():
                    tag = "（主群）" if g == main else ""
                    lines.append(f"表达 {g}{tag}：{e.stats(g).replace('表达：', '')}")
        lm = self.cfg.llm()
        src = lm.get("source") or {}
        # key 只显示前后几位。#状态 常在群里发，整条打出来等于自己泄密。
        lines.append(f"模型：{lm['model']}（{src.get('model', '?')}）")
        key_src = src.get("api_key", "?")
        lines.append(f"Key：{mask_key(lm['api_key'])}（{key_src}）"
                     f"｜接口 {lm['base_url']}（{src.get('base_url', '?')}）")
        # 向量检索分两种状态：配了模型但库里没向量等于没开，必须说清楚，
        # 否则用户改完配置看不到效果，只会怀疑「是不是坏了」。
        em = (lm.get("embed_model") or "").strip()
        if em:
            lines.append(f"向量：{em}（库里有向量才生效，没有就还是纯词法）")
        # 自定义图只报个数：词表可能有几十个，全列出来会把 #状态 挤成一屏
        # 看不完。明细用 #图 看。
        ci = {}
        if self.custom_info:
            try:
                ci = self.custom_info() or {}
            except Exception as e:
                print(f"  [admin] 取自定义图状态失败：{e}")
        if ci:
            lines.append(f"自定义图：{ci.get('count', 0)} 个词"
                         f"（{'开' if ci.get('enabled') else '关'}，"
                         f"同词冷却 {ci.get('cooldown_s')}s；#图 看明细）")
        mem = s.get("mem")
        if mem is not None:
            lines.append(f"库：{mem:,} 条记忆 · {s.get('members') or 0} 成员")
        if s.get("live") is not None:
            lines.append(f"回写：{s['live']} 条 · {s.get('live_seg') or 0} 段"
                         f"（{'记录中' if s.get('live_on') else '已停'}）")
        if s.get("tz") is not None:
            lines.append(f"配置：{self.path}（UTC{s['tz']:+.0f}）")
        else:
            lines.append(f"配置：{self.path}")
        # 状态只列十来个「一眼要看」的值，改法一个都没写；这里给指路，
        # 不用让人在帮助那 79 行里翻。
        lines.append("改哪项：#可调 看分组，#可调 组名 看当前值和改法")
        return "\n".join(lines)

    # ── 群 ───────────────────────────────────────────────
    # 两类群：
    #   groups       应答群（说话 + 记录）
    #   listen_only  只听群（只记录，一个字都不说：不回复、不接话、不认命令）
    SUB_SILENT = {"听", "只听", "仅听", "监听", "只读", "只看",
                  "silent", "listen", "readonly"}

    # #表达 的子命令。学是唯一花钱的：必须私聊 + 管理号，两道锁缺一不可。
    SUB_LEARN = {"学", "学习", "训练", "learn"}
    SUB_PRUNE = {"清", "清理", "精简", "prune"}

    def _group(self, args: list[str]) -> str:
        if args and args[0].lower() in self.SUB_SILENT:
            return self._group_edit(args[1:], "listen_only")
        if not args or args[0].lower() in SUB_LIST:
            gs = self.cfg.groups()
            lo = self.cfg.listen_only()
            if gs:
                head = "生效的群（会说话）：\n" + "\n".join(f"  {g}" for g in gs)
            else:
                head = ("现在没有生效的群，机器人不会在任何群说话。\n"
                        "用「#群 加 群号」加一个。")
            if lo:
                head += "\n只听群（消息记进库，但绝不发言）：\n" + \
                        "\n".join(f"  {g}" for g in lo)
            return head
        return self._group_edit(args, "groups")

    def _group_edit(self, args: list[str], key: str) -> str:
        """改某一类群。key 是配置里的键名，两类的规则完全一样。"""
        silent = key == "listen_only"
        label = "只听群" if silent else "生效的群"
        usage = ("#群 听 加 群号  /  #群 听 删 群号  /  #群 听（看列表）"
                 if silent else
                 "#群 加 群号  /  #群 删 群号  /  #群（看列表）")

        def cur() -> list[str]:
            return self.cfg.listen_only() if silent else self.cfg.groups()

        if not args or args[0].lower() in SUB_LIST:
            c = cur()
            if not c:
                return f"现在没有{label}。" + (
                    "\n用「#群 听 加 群号」加一个：消息照记进库里，但它不会在"
                    "那个群说任何话。" if silent else
                    "\n用「#群 加 群号」加一个。")
            return f"{label}：\n" + "\n".join(f"  {g}" for g in c)

        sub = args[0].lower()
        gid = self._pick_num(args[1:])

        if sub in SUB_ADD:
            if not gid:
                eg = "#群 听 加 966348161" if silent else "#群 加 966348161"
                return f"格式：{eg}"
            if gid in cur():
                return f"{gid} 已经在{label}里了。"

            def fn():
                c = cur()
                c.append(gid)
                self.cfg.put(key, c)
                moved = ""
                # 另一个列表要取 key 的「对面」，别取反了——取反会把只听列表
                # 整个写进 groups，两边的语义当场串台。
                other = "groups" if silent else "listen_only"
                oc = (self.cfg.groups() if silent else self.cfg.listen_only())
                if gid in oc:
                    # 同一个群不能两处都写：listen_only 里的会被 groups 盖掉，
                    # 说不清到底哪条生效。加进来就顺手从另一类移走。
                    oc = [x for x in oc if x != gid]
                    self.cfg.put(other, oc)
                    moved = ("\n（它原来在" +
                             ("生效群" if silent else "只听群") +
                             "里，已经移过来，不会两处都留着）")
                return f"{gid} 已加进{label}。现在：{'、'.join(c)}{moved}"

            return self._apply(fn)

        if sub in SUB_DEL:
            if not gid:
                eg = "#群 听 删 966348161" if silent else "#群 删 966348161"
                return f"格式：{eg}"
            if gid not in cur():
                return f"{gid} 本来就不在{label}里。"

            def fn():
                c = cur()
                c.remove(gid)
                self.cfg.put(key, c)
                left = "、".join(c) if c else "（空）"
                tail = ""
                if not silent and not c:
                    tail = "\n注意：现在一个应答群都不剩了，机器人会完全静默。"
                return f"{gid} 已移出{label}。剩下：{left}{tail}"

            return self._apply(fn)

        return f"用法：{usage}"

    @staticmethod
    def _pick_num(args: list[str]) -> str:
        """从剩余参数里抽一个 5-12 位数字（群号 / QQ 号共用）。

        允许直接粘「群号966348161」这种带字的，省得手动删。
        """
        m = re.search(r"\d{5,12}", " ".join(args))
        return m.group(0) if m else ""

    # ── 记录开关 ─────────────────────────────────────────
    def _record(self, args: list[str]) -> str:
        if not args:
            return (f"记录现在是{'开' if self.cfg.get('record.enabled') else '关'}"
                    f"（{'全部消息' if self.cfg.get('record.all') else '仅 @ 我的'}）")

        w = args[0].lower()
        if w in ON or w in OFF:
            on = w in ON

            def fn():
                self.cfg.put("record.enabled", on)
                return ("记录已开启，之后群里的聊天会写进记忆库。"
                        if on else
                        "记录已关闭，之后只读历史，新聊天不入库。")

            return self._apply(fn, after=lambda: self._sync_record(on))

        if w in REC_ALL or w in REC_AT:
            allmsg = w in REC_ALL

            def fn():
                self.cfg.put("record.all", allmsg)
                return ("改成记录全部群聊。" if allmsg else
                        "改成只记录 @ 我的消息，其他聊天不入库。")

            return self._apply(fn)

        return "用法：#记录 开 / 关 / 全部 / 仅at"

    def _sync_record(self, on: bool):
        if self.on_record:
            try:
                self.on_record(on)
            except Exception as e:
                print(f"  [admin] 同步回写开关失败: {e}")

    def _sync_llm(self):
        if self.on_llm:
            try:
                self.on_llm()
            except Exception as e:
                print(f"  [admin] 同步接口参数失败: {e}")

    # ── 表情包 ───────────────────────────────────────────
    def _meme(self, args: list[str], qq: str = "") -> str:
        """#表情包 —— 看状态；#表情包 开/关；#表情包 概率 0.2。

        单独一条命令的理由跟 #性格 一样：这是个「想调就顺手调」的东西，
        让人记「#设置 meme.chance 0.2」不现实。
        """
        info = {}
        if self.meme_info:
            try:
                info = self.meme_info() or {}
            except Exception as e:
                print(f"  [admin] 取表情包状态失败：{e}")
        on = bool(self.cfg.get("meme.enabled", True))

        def show() -> str:
            i2 = {}
            if self.meme_info:
                try:
                    i2 = self.meme_info() or {}
                except Exception:
                    i2 = {}
            pc = lambda k, d: int(float(i2.get(k, d) or 0) * 100)
            lines = [f"表情包：{'开' if self.cfg.get('meme.enabled', True) else '关'}"
                     f"（平时 {pc('chance', 0.18)}% ／ 冒泡 {pc('chance_idle', 0.5)}%"
                     f" ／ 偷吃 {pc('chance_sneak', 0.5)}%）"]
            pool = i2.get("pool") or "curated"
            lines.append(f"池子：{'精选（逐张看过）' if pool == 'curated' else '全量（只看标题）'}"
                         f" {i2.get('pool_size', 0)} 张"
                         f"（目录共 {i2.get('catalog', 0)} 张）")
            lines.append(f"触发：回复/接话/冒泡/偷吃 ≤{int(self.cfg.get('meme.max_chars', 24) or 0)} 字"
                         f" · 同群 {int(self.cfg.get('meme.cooldown_s', 240) or 0)}s 一次")
            lines.append(f"上限/时：平时 {i2.get('max_per_hour', 3)} 张"
                         f" · 冒泡 {i2.get('max_idle_per_hour', 2)} 张"
                         f" · 偷吃 {i2.get('max_sneak_per_hour', 2)} 张（各自分开）")
            if i2:
                sc = "、".join(f"{k}{v}" for k, v in (i2.get("scenes") or {}).items())
                lines.append(f"可用的图：{i2.get('total', 0)} 张（{sc}）")
                lines.append(f"缓存：{i2.get('cached', 0)} 张在 {i2.get('dir', '')}")
                if i2.get("refreshing"):
                    lines.append("正在从站上拉新目录…")
                elif i2.get("extra"):
                    lines.append(f"线上补充：{i2['extra']} 张（#表情包 更新 可再拉一次）")
                if i2.get("blocked"):
                    lines.append(f"已屏蔽 {i2['blocked']} 张（引用那张图回「屏蔽」可加，"
                                 f"回「解除屏蔽」可撤回）")
                lines.append(f"这次启动以来发过 {i2.get('sent', 0)} 张")
            lines.append("换档：#表情包 关 / #表情包 概率 0.3 / #表情包 冷却 90")
            return "\n".join(lines)

        if not args:
            return show()
        key = args[0].strip().lower()
        val = args[1].strip() if len(args) > 1 else ""

        if key in ON | OFF:
            want = key in ON
            old = on

            def fn_on():
                self.cfg.put("meme.enabled", want)
                return f"表情包：{'开' if old else '关'} → {'开' if want else '关'}"
            return self._apply(fn_on)

        if key in ("更新", "刷新", "refresh", "update"):
            if not self.meme_refresh:
                return "这个版本接不上线上目录（没有回调）。"
            return self.meme_refresh(qq)

        if key in ("全量", "all", "全部"):
            def fn_all():
                self.cfg.put("meme.pool", "all")
                return "池子：改成全量（1000 多张，画面没逐张看过，不合适就改回 精选）"
            return self._apply(fn_all)
        if key in ("精选", "curated"):
            def fn_cur():
                self.cfg.put("meme.pool", "curated")
                return "池子：改回精选（36 张，逐张看过画面的那套）"
            return self._apply(fn_cur)

        NUM = {"概率": "meme.chance", "chance": "meme.chance",
               # 三种场合分开调。这里是在 #表情包 命令内部，词只跟本命令的
               # 子命令表比，不会撞 #设置。但短名「偷吃/冒泡」跟 #设置 的
               # 同名项意思完全不同（那边是嘟囔开关/冒泡分钟），所以只留
               # 带「概率」的名字，短名不收——免得记混。
               "冒泡概率": "meme.chance_idle",
               "idle概率": "meme.chance_idle", "idle": "meme.chance_idle",
               "偷吃概率": "meme.chance_sneak",
               "sneak概率": "meme.chance_sneak", "sneak": "meme.chance_sneak",
               "字数": "meme.max_chars", "上限": "meme.max_per_hour",
               "冷却": "meme.cooldown_s"}
        path = NUM.get(key)
        if not path:
            return ("#表情包            看现状\n"
                    "#表情包 关 / 开     开关\n"
                    "#表情包 概率 0.3    被叫/接话时换图的比例（默认 0.18）\n"
                    "#表情包 冒泡概率 0.5  自己冒泡时换图的比例（默认 0.5）\n"
                    "#表情包 偷吃概率 0.5  偷吃时换图的比例（默认 0.5）\n"
                    "#设置 偷吃概率 0.3    ← 是另一项：嘟囔出声概率，别混\n"
                    "#设置 冒泡图概率 0.5 / 偷吃图概率 0.5  也能从 #设置 改出图概率\n"
                    "#表情包 上限 3      每群每小时最多几张\n"
                    "#表情包 冷却 240    同群两张图至少隔几秒\n"
                    "#表情包 全量 / 精选  换挑图用的池子（全量靠标题，精选逐张看过）\n"
                    "#表情包 更新      从站上拉一次新图（后台跑，抓完私聊告诉你）")
        return self._set([path, val], private=True)

    # ── 群消息 webhook ────────────────────────────────────
    def _webhook_url(self, token: str) -> str:
        """拼出可直接复制的调用 URL。

        配了 webhook.base_url（如 https://hook.example.com）就给完整地址；
        没配就给相对路径 /webhook/<token>——本机脚本、docker 内网、ssh 隧道
        这些用法不需要域名，硬塞一个反而误导。
        """
        base = str(self.cfg.get("webhook.base_url") or "").strip().rstrip("/")
        return f"{base}/webhook/{token}" if base else f"/webhook/{token}"

    def _webhook_format_text(self) -> str:
        """webhook 发送格式说明（不含 token 明文，群里私聊都能给）。

        独立成方法是为了让「#webhook 格式」和生成成功后的提示用同一份口径：
        曾经生成提示里写「base64:...」，但投递端只认 data:image/...;base64,，
        照着提示填的图片会被静默丢弃，排查半天。格式只讲代码真正支持的那一种。
        """
        return "\n".join([
            "webhook 发送格式：POST 下面的地址，body 是 JSON。",
            f"地址：{self._webhook_url('<token>')}",
            "  （token 私聊 #webhook 生成 群号 拿；#webhook 列表 看脱敏列表）",
            "",
            "body 字段：",
            "  content    正文（兼容旧名 text）；与 images 至少一个，可同时给",
            "  title      标题可选，≤200 字，有正文时标题与正文之间空一行",
            "  images     图片数组可选，一次 ≤5 张，每项三种写法：",
            "    · 图片地址  \"https://example.com/a.png\"",
            "    · base64 图片（唯一认的写法）：\"data:image/png;base64,iVBOR...\"",
            "      —— 必须是 data:image/...;base64, 开头；裸 \"base64:...\" 不认。",
            "      jpg 写 \"data:image/jpeg;base64,...\"，其余图片类型同理。",
            "    · 站内表情包 \"[#3114]\"（编号即表情包编号，可和图片混排）",
            "  targetTime 可选，定时到秒 YYYYMMDDHHMMSS 本地时间；写错或已过=立即发",
            "",
            "正文里 [@qq号] 会 @ 那个人（不在群里就整段去掉、不占位）。",
            "正文 ≤2000 字、标题 ≤200 字、一次 ≤5 张图。",
            "机器人掉线时发不出去的消息会缓存，恢复后按先后逐条补发；",
            "每条请求记来源 IP/时间/内容到日志。#webhook 待发 看缓存、清缓存 清空。",
            "",
            "例子：",
            '  {"content":"主线更新了 [@123456] 快看",',
            '   "images":["data:image/png;base64,iVBOR...","[#3114]"]}',
            '  {"title":"日报","content":"今天的瓜",',
            '   "targetTime":"20261219090000"}',
        ])

    def _webhook(self, args: list[str], gid: str = "", private: bool = False) -> str:
        """#webhook —— 管理每群的发消息 token（明文只在私聊里给）。

        子命令：格式 / 列表 / 生成 [群号] / 删除 [群号] / 开 / 关。
        群号省略时：群里发就用当前群，私聊里用主群（_qgid 的口径）。
        """
        sub = (args[0].lower() if args else "列表")
        # 掉线缓存：发不出去的 webhook 排队，恢复后补发。查看/清空都只给
        # 管理号（run 入口已校验），群里发也不泄露内容——只报条数。
        if sub in ("待发", "队列", "缓存", "pending", "queue"):
            if not self.on_webhook_queue:
                return "缓存通道还没接上，等重启。"
            st = self.on_webhook_queue()
            n = int(st.get("count") or 0)
            if not n:
                return "掉线缓存是空的，没有待发的 webhook。"
            oldest = float(st.get("oldest") or 0)
            import datetime as _dt
            age = (_dt.datetime.now().timestamp() - oldest) if oldest else 0
            lines = [f"掉线缓存 {n} 条待发（开关 {'开' if st.get('enabled') else '关'}）：",
                     f"  最早一条已等 {int(age)} 秒，最多重试过 {st.get('max_tries', 0)} 次",
                     "  机器人重新上线后会按先后逐条补发。"]
            lines.append("  清空：#webhook 清缓存")
            return "\n".join(lines)
        if sub in ("清缓存", "清空", "清队列", "clear"):
            if not self.on_webhook_clear:
                return "缓存通道还没接上，等重启。"
            n = self.on_webhook_clear()
            return f"已清空 {n} 条待发的 webhook 缓存。"
        # 格式说明不含 token 明文，群里私聊都能看，放在私聊校验之前。
        if sub in ("格式", "说明", "用法", "format", "help", "?"):
            return self._webhook_format_text()
        if sub in ("生成", "新建", "重置", "new", "gen") and not private:
            return "生成 token 只接受私聊：群里发出来所有人都能看见，等于把钥匙当众公布。\n私聊我发「#webhook 生成 群号」就行。"
        tokens = self.cfg.webhook_tokens()
        enabled = bool(self.cfg.get("webhook.enabled", False))

        # 目标群：显式给群号优先；否则当前群；再否则主群
        target = ""
        if len(args) >= 2 and re.match(r"^\d{5,12}$", args[1].strip()):
            target = args[1].strip()
        elif gid and re.match(r"^\d{5,12}$", str(gid).strip()):
            target = str(gid).strip()
        else:
            fallback = self._qgid(gid)
            target = fallback if re.match(r"^\d{5,12}$", str(fallback).strip()) else ""

        if sub in ("生成", "新建", "重置", "new", "gen"):
            if not target:
                return "没指定群号。私聊里写：#webhook 生成 群号（如 #webhook 生成 966348161）"
            tok = secrets.token_urlsafe(18)

            def fn():
                t = self.cfg.webhook_tokens()      # 取副本，别改到旧引用
                t[target] = tok
                self.cfg.put("webhook.tokens", t)
                return (f"群 {target} 的 webhook token：{tok}\n"
                        f"URL：{self._webhook_url(tok)}\n"
                        f"POST 上面这个 URL，JSON body。发送格式（字段/图片/@人/定时/例子）"
                        f"发「#webhook 格式」看完整说明。\n"
                        f"最短一例：{{\"content\":\"正文\"}}；带图用 "
                        f"{{\"content\":\"正文\",\"images\":[\"data:image/png;base64,...\"]}}\n"
                        f"（token 只在这条里给，#webhook 列表不显示明文；"
                        f"改地址发 #设置 webhook地址 https://你的域名）")

            return self._apply(fn)

        if sub in ("删", "删除", "移除", "del", "rm", "remove"):
            if not target:
                return "没指定群号：#webhook 删除 群号"
            if target not in tokens:
                return f"群 {target} 还没有 token，没什么可删的"

            def fn():
                t = self.cfg.webhook_tokens()
                t.pop(target, None)
                self.cfg.put("webhook.tokens", t)
                return f"已删除群 {target} 的 webhook token"

            return self._apply(fn)

        if sub in ON or sub in ("开", "开启"):
            return self._apply(lambda: self._wh_switch(True))
        if sub in OFF or sub in ("关", "关闭"):
            return self._apply(lambda: self._wh_switch(False))

        # 默认：列表
        items = self.cfg.webhook_tokens()
        lines = [f"群消息 webhook：{'开' if enabled else '关'}（#webhook 开 / 关）"]
        if not items:
            lines.append("还没有任何群的 token。私聊发 #webhook 生成 群号 来建一个。")
        else:
            for g, t in sorted(items.items()):
                lines.append(f"  群 {g}：{mask_key(t)}")
            lines.append("（明文只在我生成时给一次；忘了就 #webhook 重置 群号 换一把）")
        lines.append(f"用法：POST {self._webhook_url('<token>')}，JSON body：{{\"content\":\"正文\"}}")
        lines.append('  完整发送格式（图片 base64 / @人 / 表情包 / 定时 / 例子）发「#webhook 格式」')
        base = str(self.cfg.get("webhook.base_url") or "").strip()
        lines.append(f"公网地址：{base or '未设置（只给相对路径）'}"
                     "（#设置 webhook地址 https://你的域名）")
        return "\n".join(lines)

    def _wh_switch(self, on: bool) -> str:
        self.cfg.put("webhook.enabled", bool(on))
        return f"群消息 webhook 已{'开启' if on else '关闭'}"

    # ── 自定义图 ─────────────────────────────────────────
    def _custom(self, args: list[str], qq: str, private: bool,
                mid: str = "") -> str:
        """#图 —— 自己挂「说这几个字就出这张」。

        用法（都只在私聊）：
          #图 加 关键词    引用一张图再发这句；同一个词再加 = 攒进随机池
          #图 撤 关键词     撤掉最后加的那张（加错了不用整个词重来）
          #图 删 关键词     整个词摘掉
          #图             看有哪些词、每个词几张

        「加」必须引用图：让命令自己去猜「消息里那张图是哪张」会连着把
        管理员随手发的表情也存进去。引用是唯一明确的指定方式。

        同一个词重复加是**追加**不是覆盖——这是用户明确要的：一个指令绑多张，
        调用时随机出一张。

        必须要私聊：这是改数据的操作，而且加图之后群里 @ 就会有反应——
        在群里演示一遍等于教所有人怎么玩。
        """
        if not self.custom_info:
            return "这个版本没接上自定义图。"

        def show() -> str:
            i = self.custom_info() or {}
            if not i.get("enabled"):
                return ("自定义图：关\n"
                        "开：#设置 图库 开（或配置文件 custom.enabled=true）")
            keys = i.get("keys") or []
            shots = i.get("shots") or {}
            total = i.get("total", sum(shots.values()))
            head = (f"自定义图：{len(keys)} 个词 / {total} 张图" if total
                    else f"自定义图：{len(keys)} 个词")
            if not keys:
                return (head + "\n还没有。加一个：引用一张图，然后发「#图 加 关键词」\n"
                        "之后群里 @ 我、只发那个词，就把这张发出来")
            lines = [head]
            # 词表可能几十个，一次最多列 30 个：QQ 里再长的消息会被折叠，
            # 折叠之后连「有几个」都看不见了。
            for k in keys[:30]:
                n = int(shots.get(k, 0) or 0)
                lines.append(f"  {k}" + (f"（{n} 张）" if n > 1 else ""))
            if len(keys) > 30:
                lines.append(f"  ……还有 {len(keys) - 30} 个")
            lines.append("触发：群里 @ 我，并且整条消息只有这个词（多一个字都不认）；"
                         "私聊只有管理号")
            cd = int(i.get("cooldown_s") or 0)
            lines.append(f"      " + (f"同群同一个词 {cd}s 内只发一次"
                                      if cd else "不限次数（同一句再点一次就再给一张）"))
            lines.append("加：#图 加 关键词（引用那张图；同一个词再加就是攒多张，随机出）")
            lines.append("撤：#图 撤 关键词（撤掉最后加的）｜删：#图 删 关键词（整个词）")
            return "\n".join(lines)

        if not args:
            return show()
        sub = args[0].strip().lower()
        key = " ".join(args[1:]).strip() if len(args) > 1 else ""

        if sub in SUB_LIST:
            return show()

        if sub in SUB_ADD | {"换"}:
            if not key:
                return ("要加哪个词？写法是「引用一张图，然后发 #图 加 关键词」。\n"
                        "关键词最多 12 个字，不能带空格和 # @ /。")
            if not mid:
                return ("没看到要存哪张图。先引用那张图，再发「#图 加 关键词」"
                        "——光发命令我不知道你要哪张。")
            # 先看引用的那条，没有再看命令这条自己带的图（「图 + #图 加 词」
            # 一起发也认，比强迫人先引用一遍顺手）。两条都没有才放弃。
            data = (self.msg_image(mid) if self.msg_image else b"")
            if not data:
                return ("那张图没取回来。可能是引用错了（引用的得是图片消息），"
                        "或者 NapCat 那边读不了历史消息。")
            ok, msg = self.custom_add(key, data, by=qq)
            if not ok:
                return f"没加成：{msg}"
            return (f"{msg}\n"
                    f"以后群里 @ 我、只发「{key}」这几个字，就随机出一张"
                    f"（前后多一个字都不认，比如「{key}1」不算）")

        if sub in SUB_UNDO:
            if not key:
                return "要撤哪个词最后加的那张？#图 撤 关键词"
            ok, msg = self.custom_undo(key) if self.custom_undo else (False, "这个版本接不上撤回")
            return msg if ok else f"{msg}（发 #图 看现在有哪些词）"

        if sub in SUB_DEL:
            if not key:
                return "要删哪个词？#图 删 关键词"
            ok, msg = self.custom_del(key)
            return msg if ok else f"{msg}（发 #图 看现在有哪些词）"

        return show()

    # ── 最近发言 ─────────────────────────────────────────
    def _speak(self, args: list[str], gid: str = "") -> str:
        """#发言 <QQ/昵称> [天数] —— 最近每天说了几句、哪天断了。

        和 #人物 的分工：#人物 是累计画像（一共说了多少、作息、口头禅），
        答「这人是什么人」；这里是「最近还在不在」——换班、潜水、突然活跃
        这类变化，累计数字看不出来。
        """
        if not args:
            return ("#发言 张三        看这个人最近 7 天每天说了几句\n"
                    "#发言 1592375385 14   按 QQ 号看最近 14 天")
        key = ""
        days = 7
        for x in args:
            if str(x).isdigit() and len(str(x)) <= 2:
                days = max(1, min(60, int(x)))
            elif not key:
                key = str(x).strip()
        if not key:
            return "还要给个人：昵称或 QQ 号。"
        if not self.speak_stats or not self.resolver:
            return "这个版本接不上发言统计。"
        hit = self.resolver(key) if not key.isdigit() else {"qq": key}
        if not hit:
            return f"没找到「{key}」。换 QQ 号试试，或者用他现在的昵称。"
        qq = str(hit.get("qq") or "")
        d = self.speak_stats(self._qgid(gid), qq, days) or {}
        if not d.get("uid"):
            return (f"没有 {qq} 的记录。让他先说句话，或者先跑一遍回填。\n"
                    f"（{d.get('err') or '成员索引里查不到这个号'}）")

        from datetime import datetime as _dt, timedelta as _td
        dp = lambda ts: _dt.fromtimestamp(float(ts), TZ)

        head = f"发言：{d.get('nick') or qq}（{qq}）｜最近 {days} 天"
        if not d.get("total"):
            return (head + "\n这几天一条都没有。\n"
                    f"（这只是这个时间段内没有；累计数据用 #人物 看）")

        avg = d["chars"] // max(1, d["total"])
        lines = [head,
                 f"共 {d['total']} 条 · 平均 {avg} 字 · 最长 {d['chars_max']} 字",
                 f"最后一次：{dp(d['last_ts']):%Y-%m-%d %H:%M}"]

        # 逐日：有说话的按日期列，没有的并成一段「哪几天没说话」
        today = _dt.now(TZ).date()
        have = {x[0]: x for x in d["daily"]}
        def label(d):
            if d == today:
                return "今天"
            if (today - d).days == 1:
                return "昨天"
            return d.strftime("%m-%d")

        body = []
        span = [today - _td(days=days - 1 - i) for i in range(days)]
        for i in range(days):
            day = span[i].strftime("%Y-%m-%d")
            if day in have:
                _day, n, last_ts = have[day]
                body.append(f"{label(span[i])}  {n} 条（最晚 {dp(last_ts):%H:%M}）")
        silent = [d.strftime("%Y-%m-%d") for d in span
                  if d.strftime("%Y-%m-%d") not in have]
        lines += body
        if silent:
            # 连续的合并成区间，别列成一长串日期
            segs = []
            start = prev = silent[0]
            for x in silent[1:] + [""]:
                if x and (_dt.strptime(x, "%Y-%m-%d")
                          - _dt.strptime(prev, "%Y-%m-%d")).days == 1:
                    prev = x
                    continue
                segs.append(label(_dt.strptime(start, "%Y-%m-%d").date())
                            if start == prev
                            else label(_dt.strptime(start, "%Y-%m-%d").date())
                            + "~" + label(_dt.strptime(prev, "%Y-%m-%d").date()))
                if x:
                    start = prev = x
            lines.append("没说话：" + "、".join(segs))

        hrs = [(h, n) for h, n in enumerate(d["hours"]) if n]
        if hrs:
            hrs.sort(key=lambda x: -x[1])
            lines.append("常在：" + "、".join(f"{h} 点" for h, _n in hrs[:5]))

        bits = []
        if d.get("at_bot"):
            bits.append(f"喊过你 {d['at_bot']} 次")
        if d.get("got"):
            bits.append(f"你回过他 {d['got']} 次")
        if d.get("feed"):
            bits.append(f"喂过 {d['feed']} 碗饭")
        if bits:
            lines.append("累计往来：" + "，".join(bits) + "（累计，不限这几天）")
        return "\n".join(lines)

    # ── 梗文案 ───────────────────────────────────────────
    def _story(self, args: list[str]) -> str:
        """#梗 <编号 / 关键词> —— 这张图是什么梗。

        文案是站上「大肥鱼说」那段（摘录）。本来只用来挑图，后来发现群里
        最常见的追问就是「这什么梗」——图自带解释，不接上就白瞎了。
        """
        try:
            import meme_pack as MP
        except Exception as e:
            return f"没接上表情包目录：{e}"
        story = getattr(MP, "STORY", {}) or {}
        if not args:
            nums = "、".join(list(story)[:12])
            return (f"#梗 1171        按编号查\n"
                    f"#梗 白饭        按关键词查（标题/说明/出处都翻）\n"
                    f"现收录 {len(story)} 张，编号如：{nums} …")

        key = " ".join(args).strip().lstrip("#")
        # 编号：本地文案没有也能去站上抓（目录里没收录的图一样查得到）
        if key.isdigit():
            out = self._story_text(key, story.get(key))
            if out:
                return out
            return (f"没找到 #{key} 这张图（本地目录没有，站上也没抓到文案）。\n"
                    f"编号是 3 位数字，比如 #梗 001 / #梗 1902。")

        catalog = getattr(MP, "CATALOG", {}) or {}
        hits = [(stem, title) for stem, (_sc, title) in catalog.items()
                if key in (title or "")]
        for stem, item in story.items():          # 文案里命中，比标题更细
            if key in (item[1] or "") or key in (item[2] or ""):
                if stem not in {x[0] for x in hits}:
                    hits.append((stem, item[0]))
        if not hits:
            return f"没找到跟「{key}」相关的图。试试 #梗 1171 这样按编号查。"
        if len(hits) == 1:
            return self._story_text(hits[0][0], None)
        lines = [f"找到 {len(hits)} 张，说「#梗 编号」看详细："]
        for stem, title in hits[:8]:
            lines.append(f"#{stem} {title}")
        return "\n".join(lines)

    def _story_text(self, stem: str, item=None) -> str:
        title = say = origin = ""
        if self.meme_story:                     # 联网优先、本地兜底
            try:
                title, say, origin = self.meme_story(stem)
            except Exception as e:
                print(f"  [admin] 取文案失败：{e}")
        if not say and item:
            title = title or item[0]
            say = item[1]
            origin = origin or (item[2] if len(item) > 2 else "")
        if not (title or say or origin):
            return ""                      # 什么都没有，交给调用方说「没找到」
        lines = [f"#{stem} {title or '（没有标题）'}", say or "（这张还没有文案）"]
        if origin:
            lines.append(f"出处：{origin}")
        return "\n".join(lines)

    # ── 曾用名 ───────────────────────────────────────────
    def _nicks(self, args: list[str], gid: str = "") -> str:
        """#曾用名 <QQ 或昵称> —— 这个人换过哪些名字。

        数据不是谁手填的：每收到一条消息就往 nick_history 里记一次昵称，
        换过几次名是真实累积的。实测 66.9% 的号换过名，最多的换过 69 个，
        所以「他以前叫什么」是常问的问题，而不是边角料。
        """
        if not args:
            return ("#曾用名 张三       按昵称查（现在的名字、旧名字都认）\n"
                    "#曾用名 1592375385  直接按 QQ 号查")
        key = " ".join(args).strip()
        qq = key if key.isdigit() else ""
        if not qq:
            if not self.resolver:
                return "没接上导入库，只能按 QQ 号查。"
            hit = self.resolver(key)
            if not hit:
                return (f"没找到「{key}」。\n"
                        f"换 QQ 号试试，或者用他现在的昵称。")
            qq = str(hit.get("qq") or "")
        if not self.nicks:
            return "没接上导入库（昵称历史），查不到曾用名。"
        d = self.nicks(qq) or {}
        rows = d.get("rows") or []
        if not rows:
            return (f"{qq} 没有昵称记录。\n"
                    f"可能是这个人只在没跑过回填的新库里出现过，或者昵称一直没变。")

        def day(ts: float) -> str:
            try:
                return datetime.fromtimestamp(float(ts), TZ).strftime("%Y-%m-%d")
            except Exception:
                return "?"

        cur = d.get("current") or ""
        head = [f"曾用名：{cur or qq}（{qq}）"]
        if cur:
            head.append(f"现在叫：{cur}")
        first = d.get("first") or 0
        last = d.get("last") or 0
        span = [f"共 {len(rows)} 个名字"]
        if first:
            span.append(f"最早 {day(first)}")
        if last:
            span.append(f"最近 {day(last)}")
        head.append(" / ".join(span))

        lines = list(head)
        for i, (nick, cnt, seen) in enumerate(rows[:40], 1):
            mark = "  ← 现在" if nick == cur else ""
            lines.append(f"{i}. {nick}  {cnt} 次  最近 {day(seen)}{mark}")
        if len(rows) > 40:
            lines.append(f"（还有 {len(rows) - 40} 个没列，按最近用的排）")

        # 另附人工登记的称呼：那不是曾用名（是别人怎么叫他），但查到这里的人
        # 通常两样都想看，分开写清楚免得混成一张表。
        pf = self._pf()
        if pf:
            try:
                al = pf.alias_rows(self._qgid(gid), qq)
            except Exception:
                al = []
            if al:
                lines.append("群里对他的称呼：" + "、".join(
                    f"{a['alias']}" + ("（人工）" if a.get("source") == "manual" else "")
                    for a in al[:8]))
        return "\n".join(lines)

    # ── 性格档 ───────────────────────────────────────────
    def _style_table(self) -> dict:
        """取 qq_chat 里那张档位表。

        延迟导入是为了避开循环引用（qq_chat 在模块级就 import 了本文件）。
        取不到就退回只有默认档的表：命令还能回话，不至于抛异常。
        """
        try:
            from qq_chat import DEFAULT_STYLE, STYLES
            return {"default": DEFAULT_STYLE, "styles": STYLES}
        except Exception as e:
            print(f"  [admin] 取性格档失败：{e}")
            return {"default": "cute", "styles": {}}

    def _style_label(self) -> str:
        cur = str(self.cfg.get("persona.style") or "cute").strip().lower()
        st = self._style_table()["styles"].get(cur) or {}
        return st.get("label", cur)

    def _persona(self, args: list[str]) -> str:
        """#性格 —— 看现在什么脾气；#性格 傲娇 / 乖巧 —— 换。

        为什么单独给一条命令而不是让人记「#设置 性格 x」：性格是群里天天被
        感受到的东西，也是最常改的一项；一个词能看能改，比记「设置 + 字段名」
        顺手得多。
        """
        tb = self._style_table()
        styles = tb["styles"]
        cur = str(self.cfg.get("persona.style") or tb["default"]).strip().lower()
        cur_label = (styles.get(cur) or {}).get("label", cur)

        if not args:
            lines = [f"性格：{cur_label}（{cur}）"]
            body = (styles.get(cur) or {}).get("rules", "")
            if body:
                lines += [x.strip("- ").strip() for x in body.splitlines()]
            others = [(k, v) for k, v in styles.items() if k != cur]
            if others:
                lines.append("可以换成：" + "、".join(f"{v['label']}（{k}）"
                                                for k, v in others))
                # 例子用中文档名：发英文也能改，但没人愿意去记 cute/tsundere
                lines.append(f"例：#性格 {others[0][1]['label']}")
            return "\n".join(lines)

        alias = {"乖巧": "cute", "可爱": "cute", "软萌": "cute", "乖": "cute",
                 "黏人": "cute", "傲娇": "tsundere", "嘴硬": "tsundere"}
        want = alias.get(args[0].strip(), args[0].strip().lower())
        if want not in styles:
            return ("性格只有两档：乖巧（cute）/ 傲娇（tsundere）。\n"
                    f"现在是「{cur_label}」。")

        old_label = cur_label
        new_label = styles[want]["label"]

        def fn():
            self.cfg.put("persona.style", want)
            return (f"性格：{old_label} → {new_label}\n"
                    f"下一句话就按新的来（外形、记忆、话长规则都没变）。\n"
                    f"已经聊过的旧话还在记忆里，头两天可能偶尔冒出一点旧腔调。")

        return self._apply(fn)

    # ── 参数 ─────────────────────────────────────────────
    def _set(self, args: list[str], private: bool = False) -> str:
        if len(args) < 2:
            num = "、".join(path.split(".")[-1] for path in NUM_RULES)
            return (f"可改（数值）：{num}\n"
                    f"可改（开/关）：主动（插话总开关）、判断（要不要问模型）\n"
                    f"可改（文本）：key、url、模型\n"
                    f"接话限流有中文名：频率/上限（每小时几次）、间隔（几分钟）、冒泡（静默几分钟）\n"
                    f"复读（+1）：复读（连刷几次）、复读开关、复读间隔（分钟）、复读长度\n"
                    f"免打扰：静音起 / 静音止（钟点 0-23，默认 0 到 9 不冒）\n"
                    f"认人：引用算@（引用回复我算不算在叫我，默认开）、收信日志（每条群消息打一行，默认关）\n"
                    f"说话节奏：合并等待（等几秒再一起看）、合并（开关）、连回上限（一轮最多连回几条）、空档（主人物几秒不说话就散场）、插话（有窗口时别人能不能被判定进来）、判关联（连回几条之后 @ 才判一次）\n"
                    f"引用方式：引用（自动 / 总是 / 从不）\n"
                    f"例：#设置 字数 150 / #设置 主动 关 / #设置 概率 0.03 / #设置 频率 4")

        key = args[0].lower()
        path = SET_KEYS.get(key)
        if not path:
            # 兜底：直接写全路径或字段名也能改（#设置 portrait.half_life_days 45、
            # #设置 recent_window_days 30）。中文别名是给人用的快捷方式，
            # 但字段一多就列不全，而「命令说没有这一项」比「懒得加别名」更烦人。
            for cand in list(NUM_RULES) + list(BOOL_PATHS) + list(STR_KEYS):
                if cand.lower() == key or cand.split(".")[-1].lower() == key:
                    path = cand
                    break
        if not path:
            num = "、".join(path.split(".")[-1] for path in NUM_RULES)
            return f"没有「{key}」这一项。\n可改（数值）：{num}\n可改（文本）：key、url、模型"

        raw = args[1]

        if path in STR_KEYS:
            # 用剩余全部参数而不是 args[1]：多打一个词时，取第一个词会把后半截
            # 静默吞掉（#设置 模型 doubao seed 变成 doubao）。拼起来再校验才对。
            return self._set_str(path, " ".join(args[1:]), private)

        if path in BOOL_PATHS:
            v = raw.strip().lower()
            if v in ON:
                val_b = True
            elif v in OFF:
                val_b = False
            else:
                return f"{path} 要填 开 或 关，你给的是「{raw}」"
            old_b = bool(self.cfg.get(path))

            def fn_b():
                self.cfg.put(path, val_b)
                # 走 #设置 改 record.* 也要让回写器跟上，否则配置说关了、
                # 实际还在往库里写——两边不一致最难查。正常入口是 #记录。
                if path.startswith("record."):
                    self._sync_record(bool(self.cfg.get("record.enabled")))
                return f"{path}：{'开' if old_b else '关'} → {'开' if val_b else '关'}"

            return self._apply(fn_b)

        if path == "prefix":
            if len(raw) != 1:
                return "前缀只能是单个字符，例如 # 或 !"

            def fn_p():
                self.cfg.put("prefix", raw)
                return f"命令前缀改成「{raw}」，之后发 {raw}帮助 试试。"

            return self._apply(fn_p)

        rule = NUM_RULES.get(path)
        if not rule:
            return f"{key} 暂时不支持在线修改。"
        kind, lo, hi, label = rule
        try:
            val = int(float(raw)) if kind is int else float(raw)
        except (TypeError, ValueError):
            return f"{label}要填数字，你给的是「{raw}」"
        if not (lo <= val <= hi):
            return f"{label}要在 {lo}~{hi} 之间，你给的是 {val}"

        old = self.cfg.get(path)

        def fn_s():
            self.cfg.put(path, val)
            msg = f"{label}：{old} → {val}"
            # 字数和生成上限是一对：中文 1 字≈1 token，字数 ×1.2 超过 max_tokens
            # 就会被模型截在半句话上。不偷偷替用户改另一项（那更让人意外），
            # 但必须当场说清，因为表现是「回复突然莫名断掉」，极难自查。
            if path == "reply.max_chars":
                mt = int(self.cfg.get("reply.max_tokens") or 0)
                if int(val * 1.2) > mt:
                    msg += (f"\n注意：写满 {val} 字约需 {int(val * 1.2)} token，"
                            f"现在生成上限是 {mt}，会被截断。"
                            f"建议同时发 #设置 max_tokens {int(val * 1.2)}")
            elif path == "reply.max_tokens":
                mc = int(self.cfg.get("reply.max_chars") or 0)
                if int(mc * 1.2) > val:
                    msg += (f"\n注意：字数上限 {mc} 字约需 {int(mc * 1.2)} token，"
                            f"这个上限可能不够，回复会被截断。")
            return msg

        return self._apply(fn_s)

    def _set_str(self, path: str, raw: str, private: bool) -> str:
        """接口地址 / 模型名 / key 这三项。

        key 只许私聊设：群里发的消息所有成员都看得见，等于当众公布密钥，
        而且那条消息已经发出去了，撤回也未必来得及。
        """
        label, secret = STR_KEYS[path]
        val = (raw or "").strip()

        if secret and not private:
            return ("模型 key 只接受私聊设置：群里发的消息所有成员都能看见，"
                    "等于把密钥当众发出来。\n私聊我发「#设置 key sk-xxx」就行。")

        if val.lower() in CLEAR_WORDS:
            val = ""
        elif path == "reply.quote":
            # 中文说法直接收，别让人去记三个英文单词
            alias = {"自动": "auto", "看情况": "auto",
                     "总是": "always", "一直": "always", "每条": "always",
                     "从不": "never", "不引用": "never", "关": "never"}
            val = alias.get(val.lower(), val.lower())
            if val not in ("auto", "always", "never"):
                return ("引用方式只有三种：自动 / 总是 / 从不。\n"
                        "自动 = 短句和插话不引用，像回答具体问题时才引用。")
        elif path == "persona.style":
            # 中文说法直接收，别让人去记英文档名
            alias = {"乖巧": "cute", "可爱": "cute", "软萌": "cute", "乖": "cute",
                     "黏人": "cute", "傲娇": "tsundere", "嘴硬": "tsundere"}
            val = alias.get(val, val.lower())
            if val not in ("cute", "tsundere"):
                return ("性格只有两档：乖巧（cute）/ 傲娇（tsundere）。\n"
                        "乖巧 = 软软的、被夸就认、被说先反省；傲娇 = 嘴硬、别扭。")
        elif path in ("llm.base_url", "webhook.base_url") and val and not re.match(r"^https?://", val):
            what = "接口地址" if path == "llm.base_url" else "webhook 公网地址"
            return f"{what}要以 http:// 或 https:// 开头，你给的是「{val}」"
        elif path == "webhook.base_url" and val:
            val = val.rstrip("/")
        elif path == "llm.model" and any(c.isspace() for c in val):
            return f"模型名里不能有空格，你给的是「{val}」"
        elif path == "llm.api_key" and any(c.isspace() for c in val):
            # key 里有空白多半是复制时带了换行，发出去只会得到 401
            return "key 里不能有空白字符，检查一下是不是复制时带了换行"

        old = str(self.cfg.get(path) or "").strip()

        def show(v: str) -> str:
            if not v:
                return "（空，跟随环境变量）"
            return mask_key(v) if secret else v

        def fn():
            self.cfg.put(path, val)
            msg = f"{label}：{show(old)} → {show(val)}"
            if not val:
                msg += ("\n已清空，现在回落到环境变量；环境变量也没设就用内置默认。")
            elif secret:
                msg += "\n下一条提问就用新 key，不用重启。"
            return msg

        # after 里重算 llm_args：写盘成功才同步，写失败已经回滚了
        return self._apply(fn, after=self._sync_llm)

    # ── 管理号 ───────────────────────────────────────────
    # 形状跟 #群 完全一样：不带参数=列出，加/删=增删，另外「直接给号」= 整体替换。
    # 整体替换是老行为（换人，旧号立刻失效），保留它是因为换人比增删更常用。
    def _admin(self, qq: str, args: list[str]) -> str:
        cur = self.cfg.admins()

        if not args or args[0].lower() in SUB_LIST:
            if not cur:
                return "现在没有管理号，所有设置命令都是静默的。\n用「#管理 加 QQ号」设一个。"
            # 一行放完：QQ 里多一行就多占一屏，几个管理号没必要竖着排
            n = f"（{len(cur)} 个）" if len(cur) > 1 else ""
            return f"管理号{n}：{'、'.join(cur)}"

        sub = args[0].lower()

        if sub in SUB_ADD:
            qid = self._pick_num(args[1:])
            if not qid:
                return "格式：#管理 加 QQ号"
            if self._is_self(qid):
                return self._self_warn(qid)
            if qid in cur:
                return f"{qid} 已经是管理号了。"
            after = cur + [qid]

            def fn_add():
                # 必须 put 回去：admins() 返回副本，只 append 副本的话 save()
                # 会把旧列表写回文件——跟 groups 踩过的是同一个坑
                self.cfg.put("admins", after)
                return f"加上 {qid}。现在管理号：{'、'.join(after)}"

            return self._apply(fn_add)

        if sub in SUB_DEL:
            qid = self._pick_num(args[1:])
            if not qid:
                return "格式：#管理 删 QQ号"
            if qid not in cur:
                return f"{qid} 本来就不是管理号。"
            left = [q for q in cur if q != qid]
            if not left:
                # 删到一个不剩就再没人能发命令，只能上服务器改文件，必须先讲清
                return (f"不删：{qid} 是最后一个管理号，删掉之后谁也改不了设置，"
                        f"只能去服务器改 {self.path}。\n"
                        f"要换人请用「#管理 新QQ号」（整体替换）。")

            def fn_del():
                self.cfg.put("admins", left)
                tail = ("\n你现在也失去权限了，这条是最后一次回复。"
                        if qid == str(qq).strip() else "")
                return f"移掉 {qid}。剩下：{'、'.join(left)}{tail}"

            return self._apply(fn_del)

        # 不带子命令、直接给号 = 整体替换，旧号立刻失效
        qid = self._pick_num(args)
        if not qid:
            return "格式：#管理 QQ号（整体替换）/ #管理 加 QQ号 / #管理 删 QQ号"
        if self._is_self(qid):
            return self._self_warn(qid)
        if cur == [qid]:
            return f"现在只有 {qid} 一个管理号，没变。"
        old = "、".join(cur) if cur else "（空）"

        def fn_set():
            self.cfg.put("admins", [qid])
            tail = "" if qid == str(qq).strip() else "\n你自己也立刻失去权限了。"
            return (f"管理号 {old} → {qid}，旧号立刻失效。{tail}"
                    f"\n改错了就去服务器改 {self.path}，机器人会自动读到，不用重启。")

        return self._apply(fn_set)

    def _is_self(self, qid: str) -> bool:
        return bool(self.self_id) and str(qid).strip() == self.self_id

    @staticmethod
    def _self_warn(qid: str) -> str:
        return (f"{qid} 是机器人自己的号，它发的消息在入口就被当成机器人"
                f"过滤掉了，设成管理号会永远收不到命令。换一个号。")

    # ── 重载 ─────────────────────────────────────────────
    def _reload(self) -> str:
        """手动重读。平时不用发——文件被改过机器人自己会发现（热更新），
        这里留着是为了「想立刻生效、不想等下一条消息」和排查用。"""
        if self.dry_run:
            return "（dry-run，没有真读文件）"
        try:
            fresh = Config.load(self.path)
        except ConfigError as e:
            return f"配置文件读不进来，保持当前设置：{e}"
        old_rec = self.cfg.get("record.enabled")
        self.cfg.adopt(fresh)          # 连带 stamp 一起接管，避免热更新再触发一次
        if old_rec != fresh.get("record.enabled"):
            self._sync_record(bool(fresh.get("record.enabled")))
        self._sync_llm()               # 接口三项可能被手改过
        return f"配置已重新读取。\n{fresh.summary()}"

    # ── 落盘（失败回滚）──────────────────────────────────
    def _apply(self, fn, after=None) -> str:
        """改内存 → 校验 → 写盘 → 跑 after。

        写盘失败就整体回滚：内存里改了而文件没改，是最难发现的一类问题
        （QQ 里显示改好了，重启后全变回去，且没有任何报错痕迹）。
        """
        old = copy.deepcopy(self.cfg.data)
        try:
            msg = fn()
            if self.dry_run:
                self.cfg.validate()          # 校验但不落盘
                return msg + "（dry-run，未写入文件）"
            self.cfg.save()
            if after:
                after()
            return msg
        except ConfigError as e:
            self.cfg.data = old
            return f"没改成：{e}"
        except Exception as e:
            self.cfg.data = old
            return f"没改成：{type(e).__name__}: {e}"

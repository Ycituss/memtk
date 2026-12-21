# -*- coding: utf-8 -*-
"""#可调 / HELP 重排自测（不进更新包：pack.py 只收根目录的 *.py）

跑法：python tests/test_tunable.py

覆盖：
  · 分组清单完整（所有可改项一个不能漏，新加配置项会落「其他」）
  · 当前值真取自配置、改完跟着变
  · 调整示例合法且能直接照抄（int 项不给小数、不超范围）
  · 别名没重复、没英文残留
  · HELP / 状态 / 可调 三处互相指路
"""
import ast
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QQ_TZ_OFFSET", "8")

import bot_admin as BA
import bot_config as B

fails = []


def ok(cond, name, extra=""):
    if cond:
        print(f"  [ok] {name}")
    else:
        print(f"  [FAIL] {name} {extra}")
        fails.append(name)


d = tempfile.mkdtemp()
cfg = B.Config.load(os.path.join(d, "c.json"))
cfg.put("admins", ["100000001"])
cfg.put("groups", ["966348161"])
a = BA.Admin(cfg, cfg.path, dry_run=True)


def cmd(s):
    return a.run("100000001", s, private=True) or ""


print("1. 分组总览")
top = cmd("可调")
ok("可调" in top and "组名" in top, "#可调 给指路说明", top[:60])
allp = set(B.NUM_RULES) | set(B.BOOL_PATHS) | set(BA.STR_KEYS)
ok(f"{len(allp)} 项" in top, f"总览报出全部 {len(allp)} 项", top[-120:])
for name, _pf, _desc in BA.TUNABLE_GROUPS:
    ok(f"{name}" in top, f"总览含分组「{name}」")

print("\n2. 分组详情")
for name, _pf, _desc in BA.TUNABLE_GROUPS:
    out = cmd(f"可调 {name}")
    ok(out.startswith(f"可调 · {name}"), f"#可调 {name} 返回该组", out[:40])
    ok("改完立刻生效" in out, f"#可调 {name} 有收尾说明")

# 口语别名必须一一对应到各自的组。曾用「两个集合交叉」写，
# 结果白饭组排在前面把表情包/画像与表达全截胡了。
for alias, expect in (("表情包", "表情"), ("画像与表达", "画像"),
                      ("白饭与精力", "白饭")):
    out = cmd(f"可调 {alias}")
    ok(out.startswith(f"可调 · {expect}（"),
       f"#可调 {alias} 归到「{expect}」组", out[:40])

print("\n3. 一个都不能漏")
seen = set()
for name, _pf, _desc in BA.TUNABLE_GROUPS:
    out = cmd(f"可调 {name}")
    for path in allp:
        alias = a._tunable_alias(path)
        if name == "白饭" and path in ("persona.bowl_max", "persona.night_decay_hours"):
            pass
        # 用别名在输出里出现来判断这一项被列了（同名别名只算一次也无妨）
        if f"  {alias:<10s}" in out:
            seen.add(path)
missing = sorted(allp - seen)
ok(not missing, f"{len(allp)} 项全部出现在某个分组里", f"漏了 {missing[:10]}")

print("\n4. 当前值真取自配置")
cfg.put("reply.max_chars", 123)
out = cmd("可调 回复")
ok("123" in out, "改配置后 #可调 立刻显示新值", [l for l in out.splitlines() if "字数" in l])
cfg.put("reply.max_chars", 50)

cfg.put("meme.enabled", False)
out = cmd("可调 表情")
ok("表情开关" in out and "关" in out, "布尔项显示成开/关", [l for l in out.splitlines() if "表情开关" in l])
cfg.put("meme.enabled", True)

print("\n5. 调整示例合法")
import re
for name, _pf, _desc in BA.TUNABLE_GROUPS:
    out = cmd(f"可调 {name}")
    for line in out.splitlines():
        m = re.search(r"#设置 (\S+) (\S+)", line)
        if not m:
            continue
        alias, val = m.group(1), m.group(2)
        if alias in ("key", "url", "引用", "<新值>", "sk-xxx", "https://..."):
            continue
        path = BA.SET_KEYS.get(alias)
        if not path or path not in B.NUM_RULES:
            continue
        kind, lo, hi, _label = B.NUM_RULES[path]
        # 示例必须能过多档校验：能转数字、在范围内；int 项不能给小数
        try:
            num = float(val)
        except ValueError:
            ok(False, f"示例值不是数字：{alias} {val}")
            continue
        if not (lo <= num <= hi):
            ok(False, f"示例超出范围：{alias} {val} 不在 {lo}~{hi}")
        if kind is int and "." in val:
            ok(False, f"int 项给了小数：{alias} {val}")
ok(True, "所有数值示例都能直接照抄（不在范围内的已单独报 FAIL）")

print("\n6. 别名表健康")
# 每项都要有说明，否则 #可调 里只有「开/关」和一串数字，看不出管什么
allp = set(B.NUM_RULES) | set(B.BOOL_PATHS) | set(BA.STR_KEYS)
no_desc = sorted(p for p in allp
                 if not (B.NUM_RULES.get(p, ("", "", "", ""))[3]
                         or BA.TUNABLE_DESC.get(p, "")))
ok(not no_desc, f"全部 {len(allp)} 项都有说明", f"没说明的：{no_desc}")

# 分组之间不能重复归属，也不能漏项
from collections import Counter
cnt = Counter()
for name, prefs, _desc in BA.TUNABLE_GROUPS:
    for p in allp:
        if p.startswith(prefs):
            cnt[p] += 1
multi = [p for p, c in cnt.items() if c > 1]
ok(not multi, "没有项被分到两个组", str(multi))
orphan = sorted(allp - set(cnt))
ok(not orphan, "没有项漏出所有分组（其他组兜底也算）", str(orphan))

# 任意一组的输出里，每个项目下面都得跟着一行说明
for name, _prefs, _desc in BA.TUNABLE_GROUPS[:3]:
    out = cmd(f"可调 {name}").splitlines()
    # 改法行以 #设置/#性格 开头，下一行必须是缩进说明
    bad = []
    for i, line in enumerate(out[:-1]):
        if "#设置 " in line or "#性格 " in line:
            if not (i + 1 < len(out) and out[i + 1].startswith("      ")):
                bad.append(line.strip())
    ok(not bad, f"「{name}」组的每项都有说明行", str(bad[:3]))

src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "bot_admin.py"), encoding="utf-8").read()
tree = ast.parse(src)
dups = []
for node in ast.walk(tree):
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id == "SET_KEYS":
                seen_keys = set()
                for k in node.value.keys:
                    if isinstance(k, ast.Constant) and isinstance(k.value, str):
                        if k.value in seen_keys:
                            dups.append(k.value)
                        seen_keys.add(k.value)
ok(not dups, "SET_KEYS 没有重复 key（不会静默覆盖）", str(dups))

# 每个可改项至少有一个中文别名，否则 #可调 里会露出英文
no_cn = [p for p in allp
         if not any(k for k, v in BA.SET_KEYS.items()
                    if v == p and any("\u4e00" <= c <= "\u9fff" for c in k))]
ok(not no_cn, "所有可改项都有中文别名", f"还差 {no_cn}")

print("\n7. 直接查单项 & 未知组")
one = cmd("可调 字数")
ok("字数" in one and "50" in one, "#可调 字数 能直查单项", one)
ok("没有" in cmd("可调 不存在"), "未知组给提示不抛异常")

print("\n8. 三处互相指路")
ok("#可调" in BA.HELP, "HELP 指向 #可调")
ok(len(BA.HELP.splitlines()) < 60, f"HELP 压到 {len(BA.HELP.splitlines())} 行（原 79）")
ok("#可调" in cmd("状态"), "状态指向 #可调")
ok("#状态" in top, "#可调 指回状态")
ok("#帮助" in top, "#可调 指回帮助")

print()
if fails:
    print(f"{len(fails)} 项失败：")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("全部通过")

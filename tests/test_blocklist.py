#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""表情包全量屏蔽名单测试：规范化结果与进包/部署写入约定。全程不打网络。"""
import importlib.util
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
fails = []


def ok(cond, name, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        fails.append(name)


raw = (ROOT / "meme_blocklist.txt").read_text(encoding="utf-8").splitlines()
nums = [x.strip() for x in raw if x.strip()]

print("1. 名单规范化")
ok(len(nums) == 706, "名单 706 项", f"实际 {len(nums)}")
ok(all(x.isdigit() for x in nums), "全是纯数字 stem（无前导零/非数字）")
ok(nums == sorted(nums, key=int), "按数值升序")
ok(len(set(nums)) == len(nums), "无重复")
ok(all(int(x) > 0 for x in nums), "编号为正整数")
# 前导零已归一：026 → 26，且 26 在名单里
ok("26" in nums and "026" not in nums, "前导零已归一（026 → 26）")
ok("28" in nums and "32" in nums and "43" in nums, "其余带零项同样归一")

print("\n2. 名单与目录一致、保留原有屏蔽")
data = json.loads((ROOT.parent / "meme-label" / "data.json").read_text(encoding="utf-8"))
valid = {int(r["id"]) for r in data["rows"] if str(r["id"]).isdigit()}
blocked = {int(x) for x in nums}
ok(not (blocked - valid), "名单编号全在表情目录内", f"越界 {sorted(blocked-valid)[:5]}")
existing = {int(x) for x in data["blocked_existing"]}
ok(existing <= blocked, "服务器原有 8 项屏蔽都保留", f"缺 {sorted(existing-blocked)}")

print("\n3. 进包与部署写入约定")
spec = importlib.util.spec_from_file_location("memtk_pack", ROOT / "deploy" / "pack.py")
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)
files = [p.name for p in P.collect()]
ok("meme_blocklist.txt" in files, "名单随包发布")

upd = (ROOT / "deploy" / "update.sh").read_text(encoding="utf-8")
ok("meme_blocklist.txt" in upd, "update.sh 引用名单文件")
ok("blocked.txt" in upd, "update.sh 写入 blocked.txt")
ok("_meme_data/memes/blocked.txt.part" in upd and "mv -f" in upd,
   "先写 .part 再 mv（原子替换）")
ok("_mount_data" in upd, "数据目录按容器实际挂载探测")
# 写入必须发生在重建容器之前，否则重启读不到新名单
w = upd.index("blocked.txt.part")
r = upd.index("recreate >/dev/null || die")  # 主流程重建；rollback_to 里那处不带 die
ok(w < r, "名单写入在主流程重建容器之前")

rel = json.loads((ROOT / "release_notes.json").read_text(encoding="utf-8"))
ok(rel["versions"][0]["v"] == "1.24.0", "release_notes 首条为 1.24.0")
ok((ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.24.0", "VERSION 对齐")

print()
if fails:
    print(f"{len(fails)} 项失败：{fails}")
    sys.exit(1)
print("全部通过")

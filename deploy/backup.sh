#!/usr/bin/env bash
# memtk 数据备份 —— 备份记忆库、配置和角色状态，不碰代码
#
#   bash /opt/qqbot/backup.sh            # 备份一次
#   bash /opt/qqbot/backup.sh --keep 30  # 备份并改保留份数（默认 14）
#
# 建议挂到 1Panel「计划任务」里每天凌晨跑一次：
#   任务类型 脚本任务 → 执行周期 每天 03:00 → 脚本内容 bash /opt/qqbot/backup.sh
#
# 为什么不在宿主机直接 cp 那个 .db：
# SQLite 默认 journal 模式下，进程正在写的时候文件尾部可能是半个事务。
# 这里用 sqlite3 的在线备份 API（.backup），在容器里读、写到一个临时文件，
# 写完才打包，保证拿到的是一个能直接打开的完整库。
set -euo pipefail

ROOT="${QQBOT_ROOT:-/opt/qqbot}"
DATA="$ROOT/data"
DEST="$ROOT/backups"
CT="qq-chat"
KEEP="${KEEP:-14}"

if [ "${1:-}" = "--keep" ] && [ -n "${2:-}" ]; then KEEP="$2"; fi

TS=$(date +%Y%m%d-%H%M%S)
say() { printf '\033[36m[backup]\033[0m %s\n' "$*"; }
die() { printf '\033[31m[fail]\033[0m %s\n' "$*" >&2; exit 1; }

[ -d "$DATA" ] || die "没有 $DATA，这台机器上还没部署"
mkdir -p "$DEST"
TMP="$DATA/.bk-$TS"
mkdir -p "$TMP"

# ── 1. 记忆库（在线一致性备份）─────────────────────────────
if [ "$(docker inspect -f '{{.State.Running}}' "$CT" 2>/dev/null)" = "true" ]; then
    say "在线备份记忆库（容器内执行 .backup）"
    docker exec -i "$CT" python - "$TS" <<'PY'
import os, sqlite3, sys
ts = sys.argv[1]
out = f"/data/.bk-{ts}"
os.makedirs(out, exist_ok=True)
for name in ("qq_memory.db", "qq_memory.db.members.db", "profiles.db"):
    src = os.path.join("/data", name)
    if not os.path.exists(src):
        print(f"  -  {name} 不存在，跳过"); continue
    dst_path = os.path.join(out, name)
    s = sqlite3.connect(src)
    d = sqlite3.connect(dst_path)
    with d:
        s.backup(d)
    d.close(); s.close()
    print(f"  ok {name}  {os.path.getsize(dst_path)/1048576:.0f} MB")
PY
else
    # 容器没跑也能备份，只是这时 cp 拿到的可能是「上次正常关闭时」的状态
    say "容器未运行，直接从磁盘复制（注意：可能不是最新的事务状态）"
    for f in qq_memory.db qq_memory.db.members.db profiles.db; do
        [ -f "$DATA/$f" ] && cp -a "$DATA/$f" "$TMP/$f" && say "  ok $f"
    done
fi

# ── 2. 配置与角色状态 + 版本信息 ───────────────────────────
say "打包配置与角色状态"
[ -f "$DATA/bot_config.json" ]    && cp -a "$DATA/bot_config.json"    "$TMP/"
[ -f "$DATA/persona_state.json" ] && cp -a "$DATA/persona_state.json" "$TMP/"
mkdir -p "$TMP/_meta"
if [ -f "$ROOT/app/VERSION" ]; then cp -a "$ROOT/app/VERSION" "$TMP/_meta/VERSION"; fi
{
    echo "time    $TS"
    echo "host    $(hostname)"
    echo "version $(head -n1 "$ROOT/app/VERSION" 2>/dev/null || echo unknown)"
    echo "note    恢复方法见 deploy/DEPLOY.md 第七节"
} > "$TMP/_meta/README.txt"

OUT="$DEST/data-$TS.tar.gz"
tar czf "$OUT" -C "$DATA" "$(basename "$TMP")"
rm -rf "$TMP"
say "完成 $(du -h "$OUT" | cut -f1) → $OUT"

# ── 3. 保留最近 KEEP 份 ───────────────────────────────────
ls -1t "$DEST"/data-*.tar.gz 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r f; do
    rm -f "$f"; say "清理旧备份 $(basename "$f")"
done

say "现有备份 $(( $(ls -1 "$DEST"/data-*.tar.gz 2>/dev/null | wc -l) )) 份，保留上限 $KEEP"

#!/usr/bin/env bash
# 大文件分块上传（本机上行只有 ~120KB/s，500MB 必须能断点续传）
#
#   ./tools/upload_parts.sh <本地文件> <远程目录> <远程文件名> [块大小MB]
#
# 行为：
#   1. 本地切块到 build_cache/up/<文件名>/，块大小默认 16MB
#   2. 逐块 scp 到 <远程目录>/.<文件名>.parts/，已存在且大小一致就跳过
#   3. 每块最多重试 3 次，失败即退出（保留已传块，重跑从断点继续）
#   4. 全部到齐后远程 cat 合并、md5 比对，一致才算成功
set -u

SRC=${1:?用法: upload_parts.sh 本地文件 远程目录 远程文件名 [块MB]}
RDIR=${2:?}
RNAME=${3:?}
CHUNK_MB=${4:-16}

KEY=~/.ssh/lic_vps_key
HOST=root@103.117.136.167
SSHOPT="-i $KEY -o StrictHostKeyChecking=no -o ServerAliveInterval=15"

[ -f "$SRC" ] || { echo "本地文件不存在: $SRC"; exit 1; }

BASE=$(basename "$SRC")
WORK="build_cache/up/$BASE"
PARTDIR=".$RNAME.parts"
rm -rf "$WORK"; mkdir -p "$WORK"
split -b "${CHUNK_MB}m" -d -a 3 "$SRC" "$WORK/p"

TOTAL=$(ls "$WORK" | wc -l)
SIZE=$(stat -c %s "$SRC")
LOCAL_MD5=$(md5sum "$SRC" | cut -d' ' -f1)
echo "== 分块: $TOTAL 块 x ${CHUNK_MB}MB, 总计 $((SIZE/1024/1024))MB, md5=$LOCAL_MD5"

ssh $SSHOPT "$HOST" "mkdir -p '$RDIR/$PARTDIR'" || exit 1

i=0
for f in "$WORK"/p*; do
    i=$((i+1))
    name=$(basename "$f")
    lsize=$(stat -c %s "$f")
    rsize=$(ssh $SSHOPT "$HOST" "stat -c %s '$RDIR/$PARTDIR/$name' 2>/dev/null || echo 0")
    if [ "$rsize" = "$lsize" ]; then
        echo "[$i/$TOTAL] $name 已存在，跳过"
        continue
    fi
    ok=0
    for try in 1 2 3; do
        echo "[$i/$TOTAL] $name 上传中… (第 $try 次, $((lsize/1024))KB)"
        if scp $SSHOPT -q "$f" "$HOST:$RDIR/$PARTDIR/$name"; then
            rsize=$(ssh $SSHOPT "$HOST" "stat -c %s '$RDIR/$PARTDIR/$name' 2>/dev/null || echo 0")
            if [ "$rsize" = "$lsize" ]; then ok=1; break; fi
            echo "   大小不符 ($rsize != $lsize)，重传"
        else
            echo "   传输中断，重试"
        fi
        sleep 2
    done
    [ "$ok" = "1" ] || { echo "!! $name 三次失败，已传块保留，重跑本脚本可续传"; exit 2; }
done

echo "== 合并到 $RDIR/$RNAME"
ssh $SSHOPT "$HOST" "cd '$RDIR' && cat $PARTDIR/p* > '$RNAME.part' && mv '$RNAME.part' '$RNAME' && rm -rf $PARTDIR && md5sum '$RNAME' && ls -l '$RNAME'"

RMD5=$(ssh $SSHOPT "$HOST" "md5sum '$RDIR/$RNAME' | cut -d' ' -f1")
echo "本地 $LOCAL_MD5"
echo "远程 $RMD5"
if [ "$LOCAL_MD5" = "$RMD5" ]; then
    echo "== 校验一致，上传完成"
    rm -rf "$WORK"
    exit 0
fi
echo "!! md5 不一致，请重传"
exit 3

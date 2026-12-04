#!/usr/bin/env bash
# 大文件分块上传的自动重试外壳：外层循环调用 upload_parts.sh，
# 单块失败（exit 2/3）不退出，重跑即可从断点续传（已存在且大小一致就跳过）。
#
#   ./tools/upload_retry.sh <本地文件> <远程目录> <远程文件名> [块MB] [最大轮数]
set -u

SRC=${1:?用法: upload_retry.sh 本地文件 远程目录 远程文件名 [块MB] [轮数]}
RDIR=${2:?}
RNAME=${3:?}
CHUNK_MB=${4:-32}
MAX=${5:-60}

for i in $(seq 1 "$MAX"); do
    echo "===== 第 $i 轮 $(date '+%F %T') ====="
    if bash tools/upload_parts.sh "$SRC" "$RDIR" "$RNAME" "$CHUNK_MB"; then
        echo "===== 上传完成 $(date '+%F %T') ====="
        exit 0
    fi
    echo "---- 第 $i 轮中断，10 秒后续传（已完成块会跳过）----"
    sleep 10
done
echo "!! 达到最大轮数仍未完成"
exit 1

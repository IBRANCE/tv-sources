#!/usr/bin/env bash
#
# release.sh —— 产物发布 GitHub Release（日期 tag，TV 端用 latest 地址固定引用）。
#
# 产物：
#   dist/iptv.m3u         直播聚合播放列表
#   dist/config.all.json  点播公开聚合包（已经 scan-vod.py 过安全扫描）
#   report/latest.html    探测报告（人工看）
#   report/latest.json    探测报告（机器读，客户端回填健康分）
#
# TV 端固定引用地址（latest 永远指向最近一次发布）：
#   https://github.com/IBRANCE/tv-sources/releases/latest/download/iptv.m3u
#   https://github.com/IBRANCE/tv-sources/releases/latest/download/config.all.json
#
# 防空发布：当日 tag 已存在且产物哈希与已上传资产一致 → 跳过；有变化 → clobber 覆盖上传。
# 用法：bash scripts/release.sh [--dry-run] [--force]   # --force 无视哈希一致直接覆盖
#
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/.." && pwd)
TAG="v$(date +%Y.%m.%d)"
TITLE="Daily Sources $(date +%Y-%m-%d)"
ARTIFACTS=(dist/iptv.m3u dist/config.all.json dist/config.pool.json report/latest.html report/latest.json)
FORCE=0
DRY_RUN=0

while (($#)); do
  case "$1" in
    --force) FORCE=1 ;;
    --dry-run) DRY_RUN=1 ;;
    *) printf '未知参数：%s\n' "$1" >&2; exit 2 ;;
  esac
  shift
done

cd "$REPO" || exit 2

# 产物齐不齐：iptv.m3u 是底线，缺了直接退出；config.all.json 可以还没有（直播-only 轮次）
MISSING=0
for f in "${ARTIFACTS[@]}"; do
  [[ -f $f ]] || { echo "[release] ⚠ 缺产物 $f"; MISSING=$((MISSING + 1)); }
done
[[ -f dist/iptv.m3u ]] || { echo '[release] ✗ dist/iptv.m3u 不存在，不发布'; exit 1; }

exists=$(gh release view "$TAG" --json name -q .name 2>/dev/null || true)

same_assets() {
  # 当日 release 已存在时，逐个产物比对远端资产哈希；全一致返回 0
  gh release view "$TAG" --json assets -q '.assets[].name' 2>/dev/null >/dev/null || return 1
  for f in "${ARTIFACTS[@]}"; do
    [[ -f $f ]] || continue
    base=$(basename "$f")
    remote=$(gh release download "$TAG" -p "$base" -O - 2>/dev/null | sha256sum | cut -d' ' -f1)
    local_hash=$(sha256sum "$f" | cut -d' ' -f1)
    [[ $remote == "$local_hash" ]] || return 1
  done
  return 0
}

if [[ -n $exists ]] && ((FORCE == 0)) && same_assets; then
  echo "[release] $TAG 已存在且产物无变化，跳过"
  exit 0
fi

NOTES="每日聚合与探活产物。

- iptv.m3u：直播聚合播放列表（上游 $(node -e "try{const s=require('./dist/fetch-summary.json');console.log(s.merged.channels+' 台 / '+s.merged.urls+' 线路')}catch{console.log('n/a')}")）
- config.all.json：点播公开聚合包（安全扫描过滤后）
- config.pool.json：本机池（可播站 + jarOnly 的 csp_ 站，自带 spider/parses 表）
- latest.html / latest.json：探活报告

TV 端导入：设置页「直播源」填 https://github.com/IBRANCE/tv-sources/releases/latest/download/iptv.m3u ，「配置地址」填 https://github.com/IBRANCE/tv-sources/releases/latest/download/config.all.json 。"

if ((DRY_RUN)); then
  echo "[release] [dry-run] tag=$TAG artifacts=${ARTIFACTS[*]}"
  exit 0
fi

if [[ -n $exists ]]; then
  echo "[release] $TAG 已存在，覆盖上传资产"
  gh release upload "$TAG" "${ARTIFACTS[@]}" --clobber || exit 1
else
  echo "[release] 创建 $TAG"
  gh release create "$TAG" "${ARTIFACTS[@]}" --title "$TITLE" --notes "$NOTES" || exit 1
fi
echo "[release] ✓ 已发布 $TAG"

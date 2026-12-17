#!/usr/bin/env bash
#
# daily.sh —— 每日一轮：fetch → fetch-vod → scan-vod → probe-vod-public → filter-vod → probe-live（全量）→ probe-vod → pack-vod → drift → report → publish → release
#
# 为什么是 `set -uo pipefail` 而不是 `set -euo pipefail`：
#   要求「某一步失败不中断后续」——-e 会在第一步就退出，vdo probe 挂掉时报告也不会生成，
#   而报告恰恰是失败时最该有的东西。所以这里显式记账每个步骤的 exit code，最后汇总。
#
# 日志：cache/daily-logs/<YYYY-MM-DD>.log（cache/ 已 gitignore）
# 用法：bash scripts/daily.sh [--only fetch,drift] [--skip probe-vod] [--dry-run] [--help]
#
# --only / --skip 按步骤名过滤，步骤名：fetch fetch-vod scan-vod probe-vod-public filter-vod probe-live probe-vod pack-vod drift report publish release
#   --only 常用于本地联调（只跑前几步）；--no-push 让 publish 只 commit 不 push。
#
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/.." && pwd)
STEPS=(fetch fetch-vod scan-vod probe-vod-public filter-vod probe-live probe-vod pack-vod drift report publish release)
NODE=${NODE:-node}
PY=${PYTHON:-python3}

usage() {
  sed -n '3,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  printf '\n可选参数：\n  --only a,b   只跑这些步骤\n  --skip a,b   跳过这些步骤\n  --dry-run    只打印将要执行的命令\n'
}

ONLY=""
SKIP=""
DRY_RUN=0
NO_PUSH=0
while (($#)); do
  case "$1" in
    --only) ONLY="${2:-}"; shift 2 || shift ;;
    --skip) SKIP="${2:-}"; shift 2 || shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --no-push) NO_PUSH=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf '未知参数：%s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

in_list() { # in_list needle csv
  [[ -z "$2" ]] && return 1
  local IFS=','
  local item
  for item in $2; do
    [[ "${item// /}" == "$1" ]] && return 0
  done
  return 1
}

step_enabled() {
  local name="$1"
  if [[ -n "$ONLY" ]] && ! in_list "$name" "$ONLY"; then return 1; fi
  if in_list "$name" "$SKIP"; then return 1; fi
  return 0
}

DATE=$(date +%Y-%m-%d)
LOG_DIR="$REPO/cache/daily-logs"
LOG="$LOG_DIR/$DATE.log"
mkdir -p "$LOG_DIR" "$REPO/cache"

if ((DRY_RUN)); then
  printf 'repo=%s\nlog=%s\n' "$REPO" "$LOG"
else
  # 全部输出同时进日志：cron 里没人看 stdout，出事只能靠这个文件复盘
  exec > >(tee -a "$LOG") 2>&1
fi

say() { printf '%s\n' "$*"; }

say "════════════════════════════════════════════════════════"
say " tv-sources daily · $(date '+%F %T %Z')"
say " repo=$REPO"
say " node=$("$NODE" -v 2>/dev/null || echo '缺失') python=$("$PY" --version 2>&1 || echo '缺失')"
say " 步骤=${STEPS[*]}${ONLY:+ only=$ONLY}${SKIP:+ skip=$SKIP}"
say "════════════════════════════════════════════════════════"

declare -A RC=()
declare -a RAN=()
FAILED=0
SKIPPED=0

# run_step <step-name> <script-relpath> <command...>
run_step() {
  local name="$1" script="$2"
  shift 2
  if ! step_enabled "$name"; then
    say ""
    say "──── [$name] 已按参数排除"
    return 0
  fi
  RAN+=("$name")
  say ""
  say "──── [$name] $(date '+%T')"

  if [[ ! -f "$REPO/$script" ]]; then
    say "[$name] ⚠ 跳过：$script 不存在（这一步由别的脚本负责产出，等它落地后重跑即可）"
    RC[$name]=127
    FAILED=$((FAILED + 1))
    return 0
  fi

  if ((DRY_RUN)); then
    say "[$name] \$ $*"
    RC[$name]=0
    return 0
  fi

  say "[$name] \$ $*"
  "$@"
  local rc=$?
  RC[$name]=$rc
  if ((rc == 0)); then
    say "[$name] ✓ 完成 $(date '+%T')"
  else
    say "[$name] ✗ 失败 exit=$rc —— 继续后续步骤"
    FAILED=$((FAILED + 1))
  fi
  return 0
}

cd "$REPO" || { say "进不去 $REPO"; exit 2; }

run_step fetch      scripts/fetch.mjs      "$NODE" scripts/fetch.mjs
run_step fetch-vod  scripts/fetch-vod.mjs  "$NODE" scripts/fetch-vod.mjs
# scan-vod 退出码 4 = 上游疑似整体投毒（过半站点被拦）：照样走完 report/release，但汇总里记失败
run_step scan-vod   scripts/scan-vod.py    "$PY" scripts/scan-vod.py
# 公开包三级真探测（headless apiserver 探 dist/config.all.json）：千余站 × 并发约 40-60 分钟，
# 本地 cron 扛得住；CI 无 Java 宿主跑不了，所以 CI 侧不产出 config.all.json（见 workflow）。
run_step probe-vod-public scripts/probe-vod.py "$PY" scripts/probe-vod.py --config dist/config.all.json --out report/vod-probe-public.json --workers 6
# 只发「今天三级全通」的站。filter-vod 退出码 5 = 保护闸（覆盖率/全通率过低，网络劣化）——
# 此时保留全量包继续走 publish/release，宁可发全量不发空包，但汇总里记失败。
run_step filter-vod scripts/filter-vod.py  "$PY" scripts/filter-vod.py
# 全量探测必须显式 --limit 0：probe-live.py 的 --limit 默认 60（实测踩过：注释写"不传即全量"但默认抽样，存活率偏乐观）
run_step probe-live scripts/probe-live.py  "$PY" scripts/probe-live.py --limit 0
run_step probe-vod  scripts/probe-vod.py   "$PY" scripts/probe-vod.py
run_step pack-vod   scripts/pack-vod.py    "$PY" scripts/pack-vod.py
run_step drift      scripts/drift.py       "$PY" scripts/drift.py
run_step report     scripts/report.mjs     "$NODE" scripts/report.mjs

# publish：提交直播链产物、点播公开聚合包（scan-vod 过滤后）与脱敏报告。
# 本机私有源包（cache/vod/config.all.json）与完整站点配置依然绝不入库——红线只放宽了
# 「公开上游聚合包」，本机 TV 数据目录里的真实配置照旧不出仓。
publish() {
  local paths="dist/iptv.m3u dist/fetch-summary.json dist/config.all.json report/latest.json report/latest.html report/live-probe.json report/vod-probe.json report/vod-security.json report/drift.json"
  git add $paths || return 0
  if git diff --cached --quiet; then
    say "[publish] 产物无变化，不提交"
    return 0
  fi
  git commit -q -m "chore(daily): 更新聚合与探测产物 $(date '+%F')"
  if ((NO_PUSH)); then
    say "[publish] 已 commit（--no-push，留在本地）"
  elif git push -q; then
    say "[publish] 已提交并推送"
  else
    say "[publish] push 失败（网络/凭证），commit 留在本地"
    return 1
  fi
}

# release：产物有变化才发日期 tag；TV 端用 releases/latest/download 固定地址引用。
run_step release    scripts/release.sh     bash scripts/release.sh

# publish 不走 run_step：run_step 只会执行外部命令，包一层让它同样吃 --only/--skip/--dry-run
if step_enabled publish; then
  RAN+=("publish")
  say ""
  say "──── [publish] $(date '+%T')"
  if ((DRY_RUN)); then
    say "[publish] $ git add <直播链产物> && commit && push"
    RC[publish]=0
  else
    publish
    rc=$?
    RC[publish]=$rc
    if ((rc == 0)); then
      say "[publish] ✓ 完成 $(date '+%T')"
    else
      say "[publish] ✗ 失败 exit=$rc"
      FAILED=$((FAILED + 1))
    fi
  fi
fi

say ""
say "════════════════════════════════════════════════════════"
say " 汇总 $(date '+%F %T')"
for name in "${STEPS[@]}"; do
  if [[ -n "${RC[$name]:-}" ]]; then
    case "${RC[$name]}" in
      0)   say "  ✓ $name" ;;
      127) say "  ⚠ $name（脚本缺失）" ;;
      *)   say "  ✗ $name exit=${RC[$name]}" ;;
    esac
  else
    say "  · $name（未执行）"
  fi
done
say " 失败 $FAILED 步 · 日志 cache/daily-logs/$DATE.log"
say "════════════════════════════════════════════════════════"

if ((FAILED > 0)); then
  say "有步骤失败：报告可能不完整（report.mjs 会把缺失输入写进 missing 数组）。"
  exit 1
fi
exit 0

#!/usr/bin/env python3
"""filter-vod.py —— 发布前按三级探测结果过滤点播聚合包（只发「今天探测可播」的站）。

输入：dist/config.all.json          scan-vod.py 的安全过滤产物（站点带稳定 key）
      report/vod-probe-public.json  probe-vod.py --config dist/config.all.json 的三级探测结果
输出：dist/config.all.json          就地改写：只留三级全通（search→detail→play）的站点，
                                    _pack.probe 记录过滤统计

口径：探测没覆盖到的站 = 后端引擎不支持的站（同样播不了）→ 一并剔除。
发布包最终 = 引擎支持 ∧ 当天三级全通。

保护闸（异常时不断链，保持全量包并退出码 5，daily.sh 记账）：
  1. 样本量闸：探测记录 < --min-probed（默认 50）——多半是 --limit 调试跑或实例崩了，不发过滤版；
  2. 全通率闸：已探测站里三级全通率 < 5% —— 只有网络整体坍塌才会这么低（公开社区包常态 5-30%，2026-12-17 CI 首测 7% 属正常），
     此时连好站也会被误杀，宁可发全量包也不发空包/残包。

用法：python3 scripts/filter-vod.py [--pack dist/config.all.json]
           [--probe report/vod-probe-public.json] [--min-probed 50]
"""

import argparse
import json
import sys
from pathlib import Path

TV_SOURCES = Path(__file__).resolve().parent.parent
MIN_PASS_RATE = 0.05  # 已探测站里三级全通率闸（低于它才视为探测整体失效；公开社区包常态 5-30%）


def read_json(path: Path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    import os
    os.replace(tmp, path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="按三级探测结果过滤点播发布包")
    ap.add_argument("--pack", default=str(TV_SOURCES / "dist/config.all.json"))
    ap.add_argument("--probe", default=str(TV_SOURCES / "report/vod-probe-public.json"))
    ap.add_argument("--min-probed", type=int, default=50,
                    help="探测记录数低于它视为调试跑/实例异常，触发保护闸")
    args = ap.parse_args(argv)

    try:
        pack = read_json(Path(args.pack))
    except (OSError, json.JSONDecodeError) as e:
        print(f"[filter-vod] 读不到发布包：{e}", file=sys.stderr)
        return 2
    sites = pack.get("sites") or []
    if not sites:
        print("[filter-vod] 发布包没有站点，不动", file=sys.stderr)
        return 3

    try:
        probe = read_json(Path(args.probe))
    except (OSError, json.JSONDecodeError) as e:
        print(f"[filter-vod] 读不到探测报告：{e}（先跑 probe-vod --config dist/config.all.json）", file=sys.stderr)
        return 2
    records = probe.get("sites") or probe.get("results") or []
    # 三级全通：search/detail/play 都 ok（probe-vod 的 diagnosisKind=ok 同口径）
    ok_keys = {
        str(r.get("key"))
        for r in records
        if r.get("search", {}).get("ok") and r.get("detail", {}).get("ok") and r.get("play", {}).get("ok")
    }

    # 保护闸 1：样本量
    if len(records) < args.min_probed:
        print(f"[filter-vod] ⚠ 探测记录 {len(records)} < {args.min_probed}——调试跑或实例异常，不发过滤版", file=sys.stderr)
        return 5
    # 保护闸 2：已探测站里的全通率
    pass_rate = len(ok_keys) / max(1, len(records))
    #
    # 分母只算「引擎能跑的站」：csp_/park_/hgx_ 这类要 jar 的站，CI 里没有 jar 运行时，
    # 必然全红。本机池（sources/local-jar-pool.json）接入后这类站有 168 条，会把全通率
    # 从 9.7% 压到 7.6%，再掉一点就误触 5% 保护闸、把全量包当发布包发出去。
    # 口径与 filter 的取舍一致：这些站本来就进不了公共包（探不了 = 不放给别人）。
    unpoppable = [r for r in records if str(r.get("key", "")).startswith(("csp_", "park_", "hgx_"))]
    rate_denom = max(1, len(records) - len(unpoppable))
    pass_rate = len(ok_keys) / rate_denom
    if pass_rate < MIN_PASS_RATE:
        print(f"[filter-vod] ⚠ 三级全通率 {pass_rate:.0%} < {MIN_PASS_RATE:.0%}——探测整体失效（网络坍塌），保留全量包不发过滤版", file=sys.stderr)
        return 5

    kept = [s for s in sites if str(s.get("key")) in ok_keys]
    dropped = len(sites) - len(kept)
    pack["sites"] = kept
    prev = pack.get("_pack") or {}
    pack["_pack"] = {**prev,
        "siteCount": len(kept),
        "probe": {
            "probed": len(records),
            "unpoppable": len(unpoppable),
            "passed": len(ok_keys),
            "dropped": dropped,
            "passRate": round(pass_rate, 3),
            "report": "report/vod-probe-public.json",
        }}
    write_json(Path(args.pack), pack)
    print(f"[filter-vod] —— 已探测 {len(records)} 站 · 三级全通 {len(ok_keys)}（{pass_rate:.0%}）→ 发布包保留 {len(kept)} 站，剔除 {dropped} 站（含引擎不支持与探测未过）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

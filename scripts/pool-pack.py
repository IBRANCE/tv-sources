#!/usr/bin/env python3
"""pool-pack.py —— 生成本机池的发布产物 dist/config.pool.json（只给本机用）。

输入：
  dist/config.all.json            scan-vod.py 之后、filter-vod.py 之前的全量扫描包
  report/vod-probe-public.json    probe-vod.py 的三级探测结果
  sources/local-pool.json         直连 / drpy / pyrt 池（本机 913 条里的公开子集）
  sources/local-jar-pool.json     需要 jar 的 csp_ 池 + 顶层表（spider/parses/rules/hosts/doh…）

输出：
  dist/config.pool.json   只含本机池的站：
    - 非 csp_ 站：只留今天三级全通（与 filter-vod 同口径）；
    - csp_ 站：CI 里没有 jar 支撑、探不了，按 scan 已通过（jar 可达 + md5 对上）保留，
      在 _pack.jarOnly 里记数量——这部分的「维护」是 jar 完整性，不是可播验证。

为什么要单独一个产物：公共聚合包 dist/config.all.json 是给所有人用的，不能塞本机池的
csp_ 站（探不了就等于放未验证的源给别人）；本机池要自己的文件，TV 端配置地址指它即可。

用法：python3 scripts/pool-pack.py [--pack ...] [--probe ...] [--out ...] [--min-probed 50]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

TV_SOURCES = Path(__file__).resolve().parent.parent
POOL = TV_SOURCES / "sources/local-pool.json"
JAR_POOL = TV_SOURCES / "sources/local-jar-pool.json"


def read_json(path: Path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def is_csp(site: dict) -> bool:
    return str(site.get("api") or "").startswith("csp_")


def ok_keys(records: list) -> set:
    return {
        str(r.get("key"))
        for r in records
        if r.get("search", {}).get("ok")
        and r.get("detail", {}).get("ok")
        and r.get("play", {}).get("ok")
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="生成本机池发布产物")
    ap.add_argument("--pack", default=str(TV_SOURCES / "dist/config.all.json"))
    ap.add_argument("--probe", default=str(TV_SOURCES / "report/vod-probe-public.json"))
    ap.add_argument("--out", default=str(TV_SOURCES / "dist/config.pool.json"))
    ap.add_argument("--min-probed", type=int, default=50, help="探测记录数低于它视为调试跑/实例异常，不覆盖旧产物")
    args = ap.parse_args(argv)

    try:
        pack = read_json(Path(args.pack))
        pool = read_json(POOL)
        jar_pool = read_json(JAR_POOL)
    except (OSError, json.JSONDecodeError) as e:
        print(f"[pool-pack] 读不到输入：{e}", file=sys.stderr)
        return 2
    try:
        probe = read_json(Path(args.probe))
        records = probe.get("sites") or probe.get("results") or []
    except (OSError, json.JSONDecodeError) as e:
        print(f"[pool-pack] 读不到探测报告：{e}", file=sys.stderr)
        return 2

    # 保护闸：探测没跑起来时不要用空报告把池子洗成 0 条
    if len(records) < args.min_probed:
        print(f"[pool-pack] ⚠ 探测记录 {len(records)} < {args.min_probed}——不发池产物", file=sys.stderr)
        return 5

    pool_apis = set()
    for src in (pool, jar_pool):
        for s in src.get("sites") or []:
            api = str(s.get("api") or "").strip()
            if api:
                pool_apis.add(api)

    sites = [s for s in (pack.get("sites") or []) if str(s.get("api") or "").strip() in pool_apis]
    if not sites:
        print("[pool-pack] 扫描包里没有池子的站（upstreams 里 local-pool / local-jar-pool 关了？）", file=sys.stderr)
        return 3

    passed = ok_keys(records)
    alive = [s for s in sites if not is_csp(s) and str(s.get("key")) in passed]
    jar_only = [s for s in sites if is_csp(s)]
    dropped = len(sites) - len(alive) - len(jar_only)

    # 顶层表：只从 jar 池那份拿，spider 是 csp 站挂载的兜底（站级 jar 优先）
    out = {}
    for key in ("spider", "spiderJvm", "parses", "rules", "hosts", "doh", "headers", "ads", "lives"):
        v = jar_pool.get(key)
        if v:
            out[key] = v
    out["sites"] = alive + jar_only
    out["_pack"] = {
        "kind": "local-pool",
        "siteCount": len(out["sites"]),
        "probe": {
            "probed": len(records),
            "passed": len(passed),
            "alive": len(alive),
            "jarOnly": len(jar_only),
            "dropped": dropped,
            "report": "report/vod-probe-public.json",
        },
        "note": "csp_ 站未做可播探测（CI 无 jar 支撑），只靠 scan-vod 的 jar md5/可达性把关",
    }
    write_json(Path(args.out), out)
    print(
        f"[pool-pack] —— 池子 {len(sites)} 站 → 可播 {len(alive)} + jarOnly {len(jar_only)}，"
        f"剔除未通过 {dropped} → {args.out}",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
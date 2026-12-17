#!/usr/bin/env python3
"""
pack-vod.py —— 把本机 TV 的点播配置打包成可直接导入的 config.all.json。

为什么产物进 cache/vod/ 而不是 dist/：
  里面是真实站点表与 jar 地址，本仓是公开仓——真实源配置绝不入库（红线，见 README）。
  TV 端导入用本地/局域网途径：设置页「配置地址」填局域网 http 地址，或桌面端选本地文件。

用法：
  python3 scripts/pack-vod.py [--config PATH] [--out PATH]

退出码：0 成功 / 2 找不到源配置 / 3 源配置校验失败。
"""
import argparse
import json
import shutil
import sys
import time
from pathlib import Path

TV_SOURCES = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = Path.home() / ".local/share/com.meow.tv/data/config.sites.json"

# 这些表整体带进源包；TV 导入时只认自己认识的字段，多余的忽略
COPY_TABLES = ("sites", "parses", "rules", "lives", "ads", "hosts", "doh", "headers", "flags", "proxy")
# 顶层字段里只搬源相关三样；version 等本机运行时字段不搬
COPY_SCALARS = ("spider", "spiderJvm", "parkSources")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="生成本机点播源包 config.all.json（只进 cache/，不入库）")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="本机 config.sites.json")
    ap.add_argument("--out", default=str(TV_SOURCES / "cache/vod/config.all.json"))
    args = ap.parse_args(argv)

    src = Path(args.config).expanduser()
    if not src.is_file():
        print(f"[pack-vod] 找不到本机配置：{src}（TV 装过源包才有）", file=sys.stderr)
        return 2
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"[pack-vod] 源配置读不了/不是合法 JSON：{e}", file=sys.stderr)
        return 3
    if not isinstance(raw, dict) or not raw.get("sites"):
        print("[pack-vod] 源配置没有 sites 表，不打包", file=sys.stderr)
        return 3

    pack: dict = {}
    for key in COPY_SCALARS:
        if raw.get(key):
            pack[key] = raw[key]
    for key in COPY_TABLES:
        if raw.get(key):
            pack[key] = raw[key]
    site_count = len(pack.get("sites") or [])
    pack["_pack"] = {
        "name": "tv-sources 本机点播包",
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "siteCount": site_count,
    }

    out = Path(args.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    shutil.move(tmp, out)
    print(f"[pack-vod] 已写出 {out}（{site_count} 站）")
    print("[pack-vod] TV 导入：设置页「配置地址」填本文件的 http(s) 地址（局域网静态服务/NAS），绝不把这个文件提交到公开仓")
    return 0


if __name__ == "__main__":
    sys.exit(main())

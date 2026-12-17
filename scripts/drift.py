#!/usr/bin/env python3
"""drift.py —— 上游漂移监控（只依赖标准库）。

盯两件事：

1. upstreams.json 里每条 live 上游的 URL（含 mirrors）还通不通（HEAD，15s 超时，
   405/403 时退回 GET Range 探测；主 URL 断了但 mirror 通 = 还能用）。
2. 本机 TV 数据目录配置里的顶层 `spider` jar 地址还能不能下、内容有没有变。
   下载算 md5，和 cache/drift-state.json 上次记的比：
     - md5 变了 → `changed`（上游换了源包，要人工确认能不能用）
     - 下不动   → `broken`（客户端会退回「该源在当前构建不可用」）
   顺带把 URL 里声明的 `;md5;xxx` 和实际值比一下，不一致标 `md5Mismatch`。

产物：
  report/drift.json       入库（只写域名级信息与 md5，不写完整站点配置）
  cache/drift-state.json  不入库（基线，含完整 spider URL）
  cache/drift-jar/        不入库（下载来的 jar 不留，只留 md5）

config.sites.json 不存在时优雅跳过：报告里 spider.configExists=false 并写明原因，
退出码仍是 0——没装客户端不是运维错误。

用法：
  python3 scripts/drift.py [--root DIR] [--timeout 15] [--concurrency 4]
                           [--config PATH] [--out FILE] [--state FILE]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

UA = "tv-sources-drift/1.0 (local cron; HEAD probe)"
DEFAULT_TIMEOUT = 15
DEFAULT_CONCURRENCY = 4
MAX_JAR_BYTES = 128 * 1024 * 1024
STATE_VERSION = 1
MD5_RE = re.compile(r";md5;([0-9a-fA-F]{32})")


# ---------------------------------------------------------------- 工具

def log(*args: object) -> None:
    print("[drift]", *args, flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def rel(root: str, path: str) -> str:
    try:
        return os.path.relpath(path, root)
    except ValueError:
        return path


def pretty_path(path: str) -> str:
    home = os.path.expanduser("~")
    if home and path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def host_of(url: str) -> str:
    m = re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://([^/?#]+)", url or "")
    return m.group(1) if m else ""


def read_json(path: str):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: str, data: object) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def classify_error(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, socket.timeout):
            return "超时"
        if isinstance(reason, ssl.SSLError):
            return f"TLS 错误: {reason}"
        return f"连接失败: {reason}"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "超时"
    if isinstance(exc, ssl.SSLError):
        return f"TLS 错误: {exc}"
    return f"{type(exc).__name__}: {exc}"


def _request(url: str, method: str, timeout: float, extra_headers: dict | None = None):
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, method=method, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


# ---------------------------------------------------------------- 可达性

def check_url(url: str, timeout: float) -> dict:
    """HEAD 探活。HEAD 被拒（403/405/501）或 4xx 时退回 GET Range: bytes=0-0。"""
    result = {
        "url": url,
        "host": host_of(url),
        "ok": False,
        "method": "HEAD",
        "httpStatus": None,
        "latencyMs": None,
        "error": None,
        "contentType": None,
        "contentLength": None,
    }
    started = time.monotonic()
    try:
        with _request(url, "HEAD", timeout) as resp:
            result["httpStatus"] = resp.status
            result["contentType"] = resp.headers.get("content-type")
            length = resp.headers.get("content-length")
            result["contentLength"] = int(length) if length and length.isdigit() else None
            result["ok"] = 200 <= resp.status < 400
            result["latencyMs"] = round((time.monotonic() - started) * 1000, 1)
            return result
    except urllib.error.HTTPError as exc:
        result["httpStatus"] = exc.code
        result["error"] = classify_error(exc)
        # 有的 CDN 直接拒 HEAD，但 GET 是好的；405/501 是明确的「不支持此方法」
        if exc.code in (400, 403, 405, 501):
            try:
                started = time.monotonic()
                with _request(url, "GET", timeout, {"Range": "bytes=0-0"}) as resp:
                    resp.read(1)
                    result["method"] = "GET+Range"
                    result["httpStatus"] = resp.status
                    result["contentType"] = resp.headers.get("content-type")
                    result["ok"] = resp.status in (200, 206)
                    result["error"] = None if result["ok"] else f"HTTP {resp.status}"
                    result["latencyMs"] = round((time.monotonic() - started) * 1000, 1)
            except Exception as exc2:  # noqa: BLE001 —— 探测脚本，任何异常都只记原因
                result["error"] = classify_error(exc2)
                result["latencyMs"] = round((time.monotonic() - started) * 1000, 1)
        else:
            result["latencyMs"] = round((time.monotonic() - started) * 1000, 1)
        return result
    except Exception as exc:  # noqa: BLE001
        result["error"] = classify_error(exc)
        result["latencyMs"] = round((time.monotonic() - started) * 1000, 1)
        return result


def check_all(jobs: list[tuple[str, str, str]], timeout: float, concurrency: int) -> dict:
    """jobs: [(group, role, url)] → {(group, role, url): result}"""
    out: dict = {}
    if not jobs:
        return out
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futures = {pool.submit(check_url, url, timeout): (g, r, url) for g, r, url in jobs}
        for fut, key in futures.items():
            try:
                out[key] = fut.result()
            except Exception as exc:  # noqa: BLE001
                g, r, url = key
                out[key] = {
                    "url": url,
                    "host": host_of(url),
                    "ok": False,
                    "method": "HEAD",
                    "httpStatus": None,
                    "latencyMs": None,
                    "error": classify_error(exc),
                }
    return out


# ---------------------------------------------------------------- 上游

def signature(entry: dict) -> str:
    """上游「形状」签名：url + mirrors 一起变才叫漂移（顺序也计入）。"""
    urls = [str(entry.get("url") or "")] + [str(m) for m in (entry.get("mirrors") or [])]
    return hashlib.sha256("\n".join(urls).encode("utf-8")).hexdigest()


def check_upstreams(root: str, upstreams: dict, prev_state: dict, timeout: float, concurrency: int) -> tuple[list, dict]:
    live = [u for u in (upstreams.get("live") or []) if isinstance(u, dict)]
    prev_up = (prev_state.get("upstreams") or {}) if isinstance(prev_state, dict) else {}

    jobs: list[tuple[str, str, str]] = []
    for entry in live:
        name = str(entry.get("name") or "未命名")
        if entry.get("url"):
            jobs.append((name, "main", str(entry["url"])))
        for idx, m in enumerate(entry.get("mirrors") or []):
            if m:
                jobs.append((name, f"mirror{idx + 1}", str(m)))

    results = check_all(jobs, timeout, concurrency)

    rows = []
    state_upstreams = {}
    for entry in live:
        name = str(entry.get("name") or "未命名")
        main_url = str(entry.get("url") or "")
        main = results.get((name, "main", main_url))
        mirrors = []
        for idx, m in enumerate(entry.get("mirrors") or []):
            if not m:
                continue
            res = results.get((name, f"mirror{idx + 1}", str(m))) or {}
            mirrors.append(
                {
                    "url": str(m),
                    "host": host_of(str(m)),
                    "ok": bool(res.get("ok")),
                    "httpStatus": res.get("httpStatus"),
                    "latencyMs": res.get("latencyMs"),
                    "method": res.get("method"),
                    "error": res.get("error"),
                }
            )

        main_ok = bool(main and main.get("ok"))
        mirror_ok = any(m["ok"] for m in mirrors)
        if main_ok:
            status = "ok"
        elif mirror_ok:
            status = "mirror-only"
        else:
            status = "broken"

        prev_entry = prev_up.get(name) or {}
        changed = bool(prev_entry) and prev_entry.get("signature") != signature(entry)
        prev_url = prev_entry.get("url")

        rows.append(
            {
                "name": name,
                "desc": entry.get("desc"),
                "enabled": entry.get("enabled") is not False,
                "url": main_url,
                "host": host_of(main_url),
                "ok": main_ok,
                "status": status,
                "httpStatus": (main or {}).get("httpStatus"),
                "latencyMs": (main or {}).get("latencyMs"),
                "method": (main or {}).get("method"),
                "error": (main or {}).get("error"),
                "changed": changed,
                "previousUrl": prev_url if changed else None,
                "mirrors": mirrors,
            }
        )
        state_upstreams[name] = {
            "url": main_url,
            "mirrors": [str(m) for m in (entry.get("mirrors") or []) if m],
            "signature": signature(entry),
        }

    rows.sort(key=lambda r: (0 if r["status"] == "broken" else 1 if r["status"] == "mirror-only" else 2, r["name"]))
    return rows, state_upstreams


# ---------------------------------------------------------------- spider

def parse_spider(value: object) -> tuple[str | None, str | None]:
    """config 顶层 spider 形如 http://host/xxx.jpg;md5;0820e2...，返回 (url, 声明 md5)。"""
    raw = str(value or "").strip()
    if not raw:
        return None, None
    line = raw
    if "\n" in raw or "\r" in raw:
        candidates = [p.strip() for p in re.split(r"[\r\n]+", raw) if p.strip()]
        line = next((c for c in candidates if c.startswith(("http://", "https://"))), candidates[0])
    declared = None
    m = MD5_RE.search(line)
    if m:
        declared = m.group(1).lower()
    url = re.split(r";md5;", line, maxsplit=1)[0] if ";md5;" in line else line
    return url.strip(), declared


def find_config(root: str, upstreams: dict, override: str | None) -> tuple[str | None, str]:
    """返回 (绝对路径, 说明)。override 给了就只认它。"""
    if override:
        path = os.path.abspath(os.path.expanduser(override))
        return (path if os.path.isfile(path) else None), "显式 --config"
    candidates = []
    default = "~/.local/share/com.meow.tv/data/config.sites.json"
    candidates.append(default)
    for c in ((upstreams.get("vod") or {}).get("configCandidates") or []):
        if c and c not in candidates:
            candidates.append(c)
    for c in candidates:
        path = os.path.abspath(os.path.expanduser(c))
        if not os.path.isabs(os.path.expanduser(c)):
            path = os.path.join(root, os.path.expanduser(c))
        if os.path.isfile(path):
            return path, "自动选择"
    return None, f"未找到（已试 {len(candidates)} 个候选路径）"


def download_md5(url: str, timeout: float) -> tuple[str, int]:
    h = hashlib.md5()
    size = 0
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout) as resp:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_JAR_BYTES:
                raise RuntimeError(f"文件超过上限 {MAX_JAR_BYTES} 字节，可能不是 jar")
            h.update(chunk)
    return h.hexdigest(), size


def check_spider(root: str, upstreams: dict, prev_state: dict, timeout: float, override: str | None) -> tuple[dict, dict]:
    config_path, how = find_config(root, upstreams, override)
    prev_spider = (prev_state.get("spider") or {}) if isinstance(prev_state, dict) else {}
    checked_at = now_iso()

    base = {
        "configPath": pretty_path(config_path) if config_path else how,
        "configExists": bool(config_path),
        "urlHost": None,
        "fileName": None,
        "declaredMd5": None,
        "md5": None,
        "previousMd5": prev_spider.get("md5"),
        "sizeBytes": None,
        "changed": False,
        "broken": False,
        "md5Mismatch": False,
        "consecutiveBroken": prev_spider.get("consecutiveBroken") or 0,
        "checkedAt": checked_at,
        "note": None,
    }

    if not config_path:
        base["note"] = f"config.sites.json {how}；跳过 jar 漂移检查（本机未装客户端或未导入源包）"
        return base, {}

    try:
        config = read_json(config_path)
    except Exception as exc:  # noqa: BLE001
        base["broken"] = True
        base["note"] = f"配置读取失败：{classify_error(exc)}"
        return base, {}

    url, declared = parse_spider(config.get("spider"))
    base["declaredMd5"] = declared
    if not url:
        base["note"] = "配置里没有顶层 spider 字段（纯直播配置），跳过 jar 漂移检查"
        return base, {}

    base["urlHost"] = host_of(url)
    base["fileName"] = os.path.basename(url.split(";")[0].split("?")[0]) or None

    if not url.startswith(("http://", "https://")):
        base["note"] = "顶层 spider 不是 http(s) 地址（本地路径或 jar 名），跳过下载校验"
        return base, {}

    try:
        md5, size = download_md5(url, max(timeout, 30))
    except Exception as exc:  # noqa: BLE001
        base["broken"] = True
        base["consecutiveBroken"] = int(base["consecutiveBroken"] or 0) + 1
        base["note"] = f"jar 下载失败：{classify_error(exc)}（md5 保留上次值，避免误报变化）"
        # 保留上次 md5，断网不等于换了包
        base["md5"] = prev_spider.get("md5")
        return base, prev_spider

    base["md5"] = md5
    base["sizeBytes"] = size
    base["consecutiveBroken"] = 0
    base["md5Mismatch"] = bool(declared) and declared != md5
    prev_md5 = prev_spider.get("md5")
    if prev_md5:
        base["changed"] = prev_md5 != md5
        base["note"] = "md5 与上次一致" if not base["changed"] else "md5 已变化：上游换了源包，请人工确认能导入"
    else:
        base["note"] = "首次运行：已记录 md5 基线"
    if base["md5Mismatch"]:
        base["note"] = (base["note"] or "") + "；URL 声明的 md5 与实际不符（可能被二次压缩或替换）"

    new_state = {
        "url": url,
        "md5": md5,
        "sizeBytes": size,
        "declaredMd5": declared,
        "fetchedAt": checked_at,
        "consecutiveBroken": 0,
    }
    return base, new_state


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description="上游漂移监控（URL 可达性 + spider jar md5）")
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--root", default=os.path.dirname(here), help="仓库根（默认脚本上一级）")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help=f"单个 URL 超时秒数（默认 {DEFAULT_TIMEOUT}）")
    ap.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY, help=f"并发数（默认 {DEFAULT_CONCURRENCY}）")
    ap.add_argument("--config", default=None, help="覆盖 config.sites.json 路径")
    ap.add_argument("--out", default=None, help="报告输出（默认 report/drift.json）")
    ap.add_argument("--state", default=None, help="状态文件（默认 cache/drift-state.json）")
    ap.add_argument("--quiet", action="store_true", help="只输出汇总行")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    out_path = os.path.abspath(args.out) if args.out else os.path.join(root, "report", "drift.json")
    state_path = os.path.abspath(args.state) if args.state else os.path.join(root, "cache", "drift-state.json")

    upstreams_path = os.path.join(root, "upstreams.json")
    if not os.path.isfile(upstreams_path):
        log(f"找不到 {upstreams_path}")
        return 2

    upstreams = read_json(upstreams_path)
    try:
        prev_state = read_json(state_path) if os.path.isfile(state_path) else {}
    except Exception as exc:  # noqa: BLE001
        log(f"状态文件损坏，按首次运行处理：{classify_error(exc)}")
        prev_state = {}

    started = time.monotonic()
    rows, state_upstreams = check_upstreams(root, upstreams, prev_state, args.timeout, args.concurrency)

    # spider 下载较慢，和可达性并行就够；单线程跑省事
    spider, spider_state = check_spider(root, upstreams, prev_state, args.timeout, args.config)
    elapsed = round(time.monotonic() - started, 1)

    urls_total = sum(1 for _ in rows) + sum(len(r["mirrors"]) for r in rows)
    urls_ok = sum(1 for r in rows if r["ok"]) + sum(1 for r in rows for m in r["mirrors"] if m["ok"])
    broken_up = [r["name"] for r in rows if r["status"] == "broken"]
    changed_up = [r["name"] for r in rows if r["changed"]]

    report = {
        "generatedAt": now_iso(),
        "timeoutSeconds": args.timeout,
        "concurrency": args.concurrency,
        "elapsedSeconds": elapsed,
        "upstreamsFile": rel(root, upstreams_path),
        "upstreams": rows,
        "summary": {
            "upstreams": len(rows),
            "enabledUpstreams": sum(1 for r in rows if r["enabled"]),
            "urls": urls_total,
            "ok": urls_ok,
            "broken": urls_total - urls_ok,
            "upstreamsBroken": len(broken_up),
            "brokenUpstreams": broken_up,
            "changed": len(changed_up) + (1 if spider.get("changed") else 0),
            "changedUpstreams": changed_up,
            "spiderChanged": bool(spider.get("changed")),
            "spiderBroken": bool(spider.get("broken")),
        },
        "spider": spider,
    }

    write_json(out_path, report)

    new_state = {
        "version": STATE_VERSION,
        "updatedAt": now_iso(),
        "upstreams": state_upstreams,
        "spider": spider_state or (prev_state.get("spider") or {}),
    }
    write_json(state_path, new_state)

    if not args.quiet:
        for r in rows:
            mark = {"ok": "✓", "mirror-only": "△", "broken": "✗"}[r["status"]]
            extra = f" ({r['httpStatus']})" if r["httpStatus"] else ""
            if r["error"] and r["status"] != "ok":
                extra += f" {r['error']}"
            mirrors = ""
            for m in r["mirrors"]:
                mirrors += f"\n            mirror {'✓' if m['ok'] else '✗'} {m['host']}{' ' + str(m['httpStatus']) if m['httpStatus'] else ''}{' ' + str(m['error']) if m['error'] else ''}"
            log(f"{mark} {r['name']}{' (已停用)' if not r['enabled'] else ''} {r['host']}{extra}{mirrors}")
        sp = report["spider"]
        if not sp["configExists"]:
            log(f"spider: 跳过 —— {sp['note']}")
        elif sp["broken"]:
            log(f"spider: ✗ 不可达 {sp['note']}")
        else:
            log(f"spider: md5={sp['md5']} changed={sp['changed']} {sp['note'] or ''}")

    log(
        f"汇总：URL {urls_ok}/{urls_total} 可达 · 上游全红 {len(broken_up)} 条"
        f"{'（' + ','.join(broken_up) + '）' if broken_up else ''}"
        f" · 变化 {report['summary']['changed']} · 耗时 {elapsed}s"
    )
    log(f"已写出 {rel(root, out_path)} 与 {rel(root, state_path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

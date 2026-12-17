#!/usr/bin/env python3
"""直播源存活性探测：按分类分层抽样 → ffprobe 并发探活 → report/live-probe.json。

用法：
    python3 scripts/probe-live.py                      # 探 cache/live/ 下全部上游原始文件（空则先拉）
    python3 scripts/probe-live.py --m3u a.m3u --m3u b.txt
    python3 scripts/probe-live.py --limit 30 --concurrency 24

约定（改之前先看）：
- 报告只写 URL 的 host，完整 URL 与 ffprobe 原始输出落 cache/live-probe/（.gitignore 已覆盖 cache/）。
- cache/live/ 里已存在的文件一律复用不重写：tv-fetch 会往同目录产出，不能被探测脚本覆盖。
- 判活口径：拿到至少一条 video/audio stream。8s 墙钟超时即判死——ffprobe 的 `-timeout` 只管协议层，
  实测有服务器接受连接后不再吐数据，单靠它会把整轮拖成几十分钟。
- 抽样分层用「分类」（央视/卫视/港澳台/地方/电影/体育…），每类保底 1 条，避免大类吃满名额。
"""

from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIVE_DIR = ROOT / "cache" / "live"
PROBE_DIR = ROOT / "cache" / "live-probe"
REPORT_PATH = ROOT / "report" / "live-probe.json"
UPSTREAMS_PATH = ROOT / "upstreams.json"

FFPROBE = "/usr/bin/ffprobe"
USER_AGENT = "Mozilla/5.0"
DEFAULT_LIMIT = 60
DEFAULT_CONCURRENCY = 24
DEFAULT_TIMEOUT_S = 8
DEFAULT_SEED = 20261217
DEFAULT_RETRIES = 1
FETCH_TIMEOUT_S = 30

# 这四个分类是抽样必须覆盖的（源头没有就跳过，不硬凑）
COVERAGE_CATS = ("央视", "卫视", "港澳台", "地方")
FALLBACK_CAT = "其他"

PROVINCES = (
    "北京 上海 天津 重庆 河北 山西 内蒙古 辽宁 吉林 黑龙江 江苏 浙江 安徽 福建 江西 山东 "
    "河南 湖北 湖南 广东 广西 海南 四川 贵州 云南 西藏 陕西 甘肃 青海 宁夏 新疆"
).split()

GENRE_SUFFIXES = ("频道", "剧场", "专栏")

# upstreams.json 的 groupZh 是主映射；这里只补它没写全的英文复数/近义写法
EXTRA_GROUP_ZH = {
    "movies": "电影", "sports": "体育", "news": "新闻", "kids": "少儿",
    "series": "剧集", "undefined": "未分组", "culture": "文化",
    "documentary": "纪实", "general": "综合", "religious": "宗教",
    "education": "教育", "educational": "教育", "entertainment": "综艺",
    "animation": "动画", "cartoon": "动画", "game": "游戏", "games": "游戏",
    "shop": "购物", "shopping": "购物", "weather": "气象", "legislative": "政务",
}

# iptv-org 的 zho 包里省级台常只写英文（Anhui TV / Beijing TV），不认出来「地方」层就空
EN_PROVINCES = (
    "beijing shanghai tianjin chongqing hebei shanxi liaoning jilin heilongjiang "
    "jiangsu zhejiang anhui fujian jiangxi shandong henan hubei hunan guangdong "
    "guangxi hainan sichuan guizhou yunnan tibet shaanxi gansu qinghai ningxia xinjiang "
    "shenzhen sichuan"
).split()
EN_GAT = ("hongkong", "hong kong", "macau", "macao", "taiwan")

_NON_WORD = re.compile(r"[^\w\s\u4e00-\u9fff]+")
_SPACES = re.compile(r"\s+")


@dataclass
class Entry:
    name: str
    url: str
    raw_group: str
    group: str = FALLBACK_CAT


@dataclass
class Upstream:
    name: str
    path: Path | None = None
    entries: list[Entry] = field(default_factory=list)


# ---------------------------------------------------------------- 分类归一


def load_group_zh() -> dict[str, str]:
    mapping = dict(EXTRA_GROUP_ZH)
    try:
        data = json.loads(UPSTREAMS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    mapping.update({k.lower(): v for k, v in (data.get("groupZh") or {}).items()})
    return mapping


GROUP_ZH = load_group_zh()


def clean_group(raw: str) -> str:
    """去掉 emoji / 装饰符号，只留 CJK、字母数字与空格。

    空格必须留：英文台名（Anhui TV / Hong Kong）靠词边界认省份，
    删掉空格拼成 "AnhuiTV" 就漏判成「未分组」（实测过）。
    """
    return _SPACES.sub(" ", _NON_WORD.sub(" ", raw or "")).strip()


def lookup_zh(text: str) -> str | None:
    low = text.strip().lower()
    if not low:
        return None
    if low in GROUP_ZH:
        return GROUP_ZH[low]
    if low.endswith("s") and low[:-1] in GROUP_ZH:
        return GROUP_ZH[low[:-1]]
    return None


def fixed_category(text: str) -> str | None:
    """四类主干分类（央视/卫视/港澳台/地方）识别。"""
    if not text:
        return None
    low = text.lower()
    # 中文关键词比对去空白的版本：上游分组有「🌊港·澳·台」这种带分隔符写法
    joined = _SPACES.sub("", text)
    if "cctv" in low or "央视" in joined or "中央电视" in joined:
        return "央视"
    if any(k in joined for k in ("港澳台", "港台", "香港", "澳门", "台湾", "凤凰")):
        return "港澳台"
    if any(k in low for k in EN_GAT):
        return "港澳台"
    if re.search(r"(?<![a-z])tvb(?![a-z])|(?<![a-z])hk(?![a-z])|(?<![a-z])tw(?![a-z])", low):
        return "港澳台"
    if "卫视" in joined:
        return "卫视"
    if any(p in joined for p in PROVINCES) or any(
            k in joined for k in ("地方", "城市", "都市", "省内", "本地", "区县")):
        return "地方"
    if any(re.search(rf"(?<![a-z]){p}(?![a-z])", low) for p in EN_PROVINCES):
        return "地方"
    return None


def genre_category(cleaned: str) -> str:
    text = _SPACES.sub("", cleaned.split(";")[0])
    for suffix in GENRE_SUFFIXES:
        while text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)]
    # 实测：有的上游把「更新时间」当分组名塞时间戳，那不是分类，别占抽样名额的独立层
    if "更新时间" in text:
        return FALLBACK_CAT
    zh = lookup_zh(text)
    if zh:
        return zh
    return text or FALLBACK_CAT


def categorize(raw_group: str, name: str) -> str:
    """分组名优先；分组名是英文类型/空值时用频道名兜底识别主干分类。

    实测：iptv-org 的 zho 语言包按类型分组（General / News），央视、香港台混在里面，
    不看频道名的话抽样会整层落在「综合」上。
    """
    # 多类型写成 "Culture;Documentary;Travel"，只取第一段当分类，否则会出现拼接怪名
    cleaned = clean_group((raw_group or "").split(";")[0])
    cat = fixed_category(cleaned) or fixed_category(clean_group(name))
    if cat:
        return cat
    return genre_category(cleaned)


# ---------------------------------------------------------------- 输入：上游清单


def load_upstreams() -> list[dict]:
    if not UPSTREAMS_PATH.exists():
        return []
    try:
        data = json.loads(UPSTREAMS_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"[warn] upstreams.json 解析失败: {exc}", file=sys.stderr)
        return []
    return [u for u in data.get("live", []) if u.get("enabled")]


def http_get(url: str, timeout: int = FETCH_TIMEOUT_S) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def ensure_live_sources() -> list[Path]:
    """cache/live/ 为空时自己拉一份。已存在的文件不碰（可能是 tv-fetch 的产物）。"""
    LIVE_DIR.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for up in load_upstreams():
        ext = "txt" if up.get("format") == "txt" else "m3u"
        target = LIVE_DIR / f"{up['name']}.{ext}"
        if target.exists():
            written.append(target)
            continue
        sources = [c for c in [up.get("url")] + list(up.get("mirrors") or []) if c]
        saved = False
        for src in sources:
            try:
                body = http_get(src)
            except Exception as exc:  # 网络/TLS/HTTP 错误都只说明该地址不可达，换下一个
                print(f"[fetch] {up['name']} {src} 失败: {exc}", file=sys.stderr)
                continue
            if not body.strip():
                print(f"[fetch] {up['name']} {src} 空响应", file=sys.stderr)
                continue
            target.write_bytes(body)
            print(f"[fetch] {up['name']} ← {src} ({len(body)}B)")
            written.append(target)
            saved = True
            break
        if not saved:
            print(f"[fetch] {up['name']} 全部地址不可达，跳过", file=sys.stderr)
    return written


# ---------------------------------------------------------------- 解析：m3u + txt


def split_extinf(line: str) -> tuple[str, str]:
    """#EXTINF:-1 group-title="央视频道", CCTV3 → (CCTV3, 央视频道)。"""
    body = line.split(":", 1)[1] if ":" in line else line
    group = ""
    if 'group-title="' in body:
        group = body.split('group-title="', 1)[1].split('"', 1)[0]
    name = body.rsplit(",", 1)[-1].strip() if "," in body else ""
    return name, group


def parse_m3u(text: str) -> list[Entry]:
    entries: list[Entry] = []
    pending: tuple[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            pending = split_extinf(line)
        elif line.startswith("#"):
            continue
        elif pending is not None:
            name, group = pending
            entries.append(Entry(name or host_of(line), line, group))
            pending = None
        elif "://" in line:
            entries.append(Entry(host_of(line), line, ""))
    return entries


def parse_txt(text: str) -> list[Entry]:
    """txt 双格式：分组行 `分组名,#genre#`，频道行 `名称,url`。"""
    entries: list[Entry] = []
    group = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if "#genre#" in line:
            group = line.split(",", 1)[0].strip()
            continue
        parts = [p.strip() for p in line.split(",")]
        url = next((p for p in parts if "://" in p), "")
        if not url:
            continue
        name = parts[0] if parts[0] and parts[0] != url else host_of(url)
        entries.append(Entry(name, url, group))
    return entries


def host_of(url: str) -> str:
    try:
        return urllib.parse.urlparse(url).hostname or url[:40]
    except ValueError:
        return url[:40]


def parse_playlist(path: Path) -> list[Entry]:
    text = path.read_text(encoding="utf-8", errors="replace")
    head = text.lstrip()[:2048]
    entries = parse_m3u(text) if ("#EXTM3U" in head or "#EXTINF" in head) else parse_txt(text)
    seen: set[str] = set()
    unique: list[Entry] = []
    for entry in entries:
        if entry.url in seen:  # 同一条 URL 重复出现（同名台多分组写法），只探一次
            continue
        seen.add(entry.url)
        entry.group = categorize(entry.raw_group, entry.name)
        unique.append(entry)
    return unique


# ---------------------------------------------------------------- 抽样


def ordered_categories(entries: list[Entry]) -> list[str]:
    """主干四类优先，其余按规模降序，「其他」垫底。"""
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry.group] = counts.get(entry.group, 0) + 1
    head = [c for c in COVERAGE_CATS if c in counts]
    rest = sorted((c for c in counts if c not in head and c != FALLBACK_CAT),
                  key=lambda c: (-counts[c], c))
    if FALLBACK_CAT in counts:
        rest.append(FALLBACK_CAT)
    return head + rest


def stratified_sample(entries: list[Entry], limit: int, rng: random.Random) -> list[Entry]:
    """分层配额抽样：每类保底 1 条，剩余名额按类规模用 D'Hondt 法分配。"""
    if limit <= 0 or limit >= len(entries):
        return list(entries)
    strata: dict[str, list[Entry]] = {}
    for entry in entries:
        strata.setdefault(entry.group, []).append(entry)
    order = ordered_categories(entries)
    if not order:
        return list(entries)

    alloc = {cat: 0 for cat in order}
    for cat in order:
        if sum(alloc.values()) >= limit:
            break
        alloc[cat] = 1
    while sum(alloc.values()) < limit:
        candidates = [c for c in order if alloc[c] < len(strata[c])]
        if not candidates:
            break
        pick = max(candidates, key=lambda c: len(strata[c]) / (alloc[c] + 1))
        alloc[pick] += 1

    picked: list[Entry] = []
    for cat in order:
        picked.extend(rng.sample(strata[cat], alloc[cat]))
    index = {id(e): i for i, e in enumerate(entries)}
    picked.sort(key=lambda e: index[id(e)])
    return picked


# ---------------------------------------------------------------- 探测


def classify_error(stderr: str) -> str:
    """ffprobe stderr 归类，让报告能看出死因分布。"""
    low = (stderr or "").lower()
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if "403" in low or "forbidden" in low:
        return "http_403"
    if "404" in low or "not found" in low:
        return "http_404"
    if "401" in low or "unauthorized" in low:
        return "http_401"
    if "connection refused" in low:
        return "refused"
    if "no route to host" in low or "network is unreachable" in low:
        return "unreachable"
    if "invalid data" in low:
        return "invalid_data"
    if "input/output error" in low:  # 实测 streamlock/italkbb 这类：握手过了但不吐数据
        return "io_error"
    if "server returned 5" in low:
        return "http_5xx"
    if "protocol not found" in low or "unsupported protocol" in low:
        return "bad_scheme"
    if not low.strip():
        return "no_output"
    return "other"


def estimate_hls_bitrate(url: str, timeout_s: int) -> int | None:
    """HLS 直播流 ffprobe 拿不到 bit_rate（无 duration，format.size 也未知）。

    实测 42 条存活里只有 6 条带 bit_rate。对 m3u8 再读一次播放列表，
    从 #EXT-X-STREAM-INF 的 BANDWIDTH 取最高码率当参考值。
    """
    if ".m3u8" not in url.lower():
        return None
    try:
        body = http_get(url, timeout=max(3, min(timeout_s, 6))).decode("utf-8", "replace")
    except Exception:
        return None
    bands = [int(m) for m in re.findall(r"(?:AVERAGE-)?BANDWIDTH=(\d+)", body)]
    return max(bands) if bands else None


def probe(entry: Entry, timeout_s: int) -> dict:
    cmd = [
        FFPROBE,
        "-v", "error",
        "-timeout", "8000000",
        "-user_agent", USER_AGENT,
        "-rw_timeout", str(timeout_s * 1000 * 1000),
        "-i", entry.url,
        "-show_streams",
        "-show_format",
        "-of", "json",
        "-hide_banner",
    ]
    started = time.monotonic()
    result = {"alive": False, "resolution": None, "codec": None, "bitrate": None,
              "error": None, "stderr": "", "stdout": "", "elapsedMs": 0}
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s, text=True, errors="replace")
    except subprocess.TimeoutExpired:
        result["error"] = "timeout"
        result["elapsedMs"] = int((time.monotonic() - started) * 1000)
        return result
    except FileNotFoundError:
        result["error"] = "ffprobe_missing"
        return result

    result["elapsedMs"] = int((time.monotonic() - started) * 1000)
    result["stderr"] = (proc.stderr or "").strip()[:2000]
    result["stdout"] = (proc.stdout or "")[:20000]
    if proc.returncode != 0:
        result["error"] = classify_error(proc.stderr)
        return result
    try:
        info = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        result["error"] = "bad_json"
        return result

    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video and not audio:
        result["error"] = "no_stream"
        return result

    result["alive"] = True
    if video:
        width, height = video.get("width"), video.get("height")
        if width and height:
            result["resolution"] = f"{width}x{height}"
        result["codec"] = video.get("codec_name")
        result["bitrate"] = to_int(video.get("bit_rate"))
    else:
        result["codec"] = audio.get("codec_name")
    if result["bitrate"] is None:
        result["bitrate"] = to_int((info.get("format") or {}).get("bit_rate"))
    if result["bitrate"] is None:
        result["bitrate"] = estimate_hls_bitrate(entry.url, timeout_s)
    return result


def to_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def probe_with_retry(entry: Entry, timeout_s: int, retries: int) -> dict:
    """判死前重试：实测同一批抽样连跑两轮有 17/94 条从死翻活（首字节慢的源），
    单次 8s 就下结论会让报告存活率抖 ±18pp。只对失败的条目重试。"""
    result = probe(entry, timeout_s)
    attempts = 1
    while not result["alive"] and attempts <= retries:
        result = probe(entry, timeout_s)
        attempts += 1
    result["attempts"] = attempts
    return result


# ---------------------------------------------------------------- 主流程


def main() -> int:
    parser = argparse.ArgumentParser(description="直播源存活性探测（ffprobe 并发）")
    parser.add_argument("--m3u", action="append", default=None,
                        help="指定播放列表文件（m3u 或 txt），可多次；缺省探 cache/live/ 下全部上游文件")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="每个上游抽样条数（默认 60）")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY, help="并发度（默认 24）")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S, help="单条判死秒数（默认 8）")
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES,
                        help="判死后重试次数，只对失败条目生效（默认 1；0 = 严格单次）")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="抽样随机种子（默认固定，保证可复现）")
    parser.add_argument("--out", default=str(REPORT_PATH), help="报告输出路径")
    args = parser.parse_args()

    started = time.monotonic()
    rng = random.Random(args.seed)
    if not Path(FFPROBE).exists():
        print(f"[error] 找不到 {FFPROBE}", file=sys.stderr)
        return 3

    if args.m3u:
        files = [Path(p).expanduser().resolve() for p in args.m3u]
        missing = [str(p) for p in files if not p.exists()]
        if missing:
            print(f"[error] 文件不存在: {', '.join(missing)}", file=sys.stderr)
            return 2
    else:
        if not LIVE_DIR.exists() or not any(LIVE_DIR.iterdir()):
            print("[info] cache/live/ 为空，先按 upstreams.json 拉一份上游原始文件")
        files = sorted(ensure_live_sources())
        if not files:
            print("[error] cache/live/ 无可用上游文件，且自动拉取全部失败", file=sys.stderr)
            return 3

    upstreams: list[Upstream] = []
    for path in files:
        entries = parse_playlist(path)
        upstreams.append(Upstream(name=path.stem, entries=entries, path=path))
        cats = ordered_categories(entries)
        print(f"[parse] {path.stem}: {len(entries)} 条 / {len(cats)} 类 ({path.name})")

    known = {u["name"]: i for i, u in enumerate(load_upstreams())}
    upstreams.sort(key=lambda u: (known.get(u.name, 999), u.name))

    tasks: list[tuple[Upstream, Entry]] = []
    sampled: dict[str, list[Entry]] = {}
    for up in upstreams:
        picked = stratified_sample(up.entries, args.limit, rng)
        sampled[up.name] = picked
        tasks.extend((up, e) for e in picked)
        dist = {}
        for entry in picked:
            dist[entry.group] = dist.get(entry.group, 0) + 1
        print(f"[sample] {up.name}: {len(picked)}/{len(up.entries)}  " +
              " ".join(f"{k}{v}" for k, v in dist.items()))

    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    detail_path = PROBE_DIR / f"{stamp}.jsonl"
    print(f"[probe] {len(tasks)} 条，并发 {args.concurrency}，单条超时 {args.timeout}s，失败重试 {args.retries}")

    results: list[tuple[Upstream, Entry, dict]] = []
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        futures = {pool.submit(probe_with_retry, entry, args.timeout, args.retries): (up, entry)
                   for up, entry in tasks}
        for future, (up, entry) in futures.items():
            try:
                res = future.result()
            except Exception as exc:  # 单条异常不能拖垮整轮
                res = {"alive": False, "resolution": None, "codec": None, "bitrate": None,
                       "error": f"exception:{type(exc).__name__}", "stderr": str(exc)[:500],
                       "stdout": "", "elapsedMs": 0, "attempts": 1}
            results.append((up, entry, res))
            done += 1
            if done % 20 == 0 or done == len(tasks):
                print(f"[probe] {done}/{len(tasks)}")

    with detail_path.open("w", encoding="utf-8") as fp:
        for up, entry, res in results:
            fp.write(json.dumps({
                "upstream": up.name, "name": entry.name, "group": entry.group,
                "rawGroup": entry.raw_group, "url": entry.url, "alive": res["alive"],
                "resolution": res["resolution"], "codec": res["codec"], "bitrate": res["bitrate"],
                "error": res["error"], "elapsedMs": res["elapsedMs"],
                "attempts": res.get("attempts", 1),
                "stderr": res["stderr"], "stdout": res["stdout"],
            }, ensure_ascii=False) + "\n")

    channels = [{
        "name": entry.name,
        "upstream": up.name,
        "group": entry.group,
        "host": host_of(entry.url),
        "alive": res["alive"],
        "resolution": res["resolution"],
        "codec": res["codec"],
        "bitrate": res["bitrate"],
    } for up, entry, res in results]

    report_upstreams = []
    for up in upstreams:
        mine = [(e, r) for u, e, r in results if u.name == up.name]
        probed, alive = len(mine), sum(1 for _, r in mine if r["alive"])
        by_group: dict[str, dict] = {}
        for cat in ordered_categories([e for e, _ in mine]):
            rows = [(e, r) for e, r in mine if e.group == cat]
            by_group[cat] = {"probed": len(rows), "alive": sum(1 for _, r in rows if r["alive"])}
        report_upstreams.append({
            "name": up.name,
            "parsed": len(up.entries),
            "probed": probed,
            "alive": alive,
            "aliveRate": round(alive / probed, 3) if probed else 0,
            "byGroup": by_group,
        })

    report = {
        "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "upstreams": report_upstreams,
        "channels": channels,
    }
    out_path = Path(args.out).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    elapsed = time.monotonic() - started
    error_kinds: dict[str, int] = {}
    for _, _, res in results:
        if not res["alive"]:
            key = res["error"] or "unknown"
            error_kinds[key] = error_kinds.get(key, 0) + 1

    print("\n=== 汇总 ===")
    for row in report_upstreams:
        groups = " ".join(f"{g}{v['alive']}/{v['probed']}" for g, v in row["byGroup"].items())
        print(f"{row['name']:<16} 解析 {row['parsed']:>4}  抽样 {row['probed']:>3}  "
              f"存活 {row['alive']:>3}  存活率 {row['aliveRate'] * 100:5.1f}%")
        print(f"{'':<16} 分类 {groups}")
    total_probed = sum(r["probed"] for r in report_upstreams)
    total_alive = sum(r["alive"] for r in report_upstreams)
    if total_probed:
        print(f"{'合计':<16} 抽样 {total_probed:>3}  存活 {total_alive:>3}  "
              f"存活率 {total_alive / total_probed * 100:5.1f}%")
    if error_kinds:
        print("死因: " + " ".join(f"{k}×{v}" for k, v in sorted(error_kinds.items(), key=lambda kv: -kv[1])))
    print(f"报告: {out_path}")
    print(f"明细: {detail_path}")
    print(f"耗时: {elapsed:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""scan-vod.py —— 点播聚合包安全扫描（防投毒），只依赖标准库。

输入：cache/vod/merged-sites.json   ← scripts/fetch-vod.mjs（公开上游聚合，含 attribution）
输出：dist/config.all.json          只含通过扫描的站点，可公开发 release
      report/vod-security.json      域名级扫描报告（入库：站点名 + 域名 + 结论，不写完整配置）
      cache/vod-jar-state.json      jar md5 基线（不入库）

四级检查，每个站点给 verdict：pass / suspect / blocked。
  1. scheme 白名单：api/ext/jar 只允许 http(s)——clan://、assets:// 这类本地协议在
     release 消费端根本没有对应文件，且是常见的「引导下载」入口，直接 blocked；
  2. 域名黑名单：upstreams.json vod.security.domainBlocklist（公开维护，命中即 blocked）；
  3. jar 完整性：下载（上限 128MB，超时 20s）算 md5——
       URL 自带 ;md5;xxx 与实际不符        → blocked（声明即契约）
       内容是 HTML/大小为 0/超过上限       → blocked（CDN 投毒页或垃圾）
       md5 与上次基线不同（非首次）        → suspect（jar 被上游偷换，保留但在报告标红）
       首次见到                            → 记基线，pass；
  4. 佐证检查：api/jar 主机是裸 IP、site.type 不在 0-4 → suspect（人工看报告）。

blocked 的站点不进 dist/config.all.json；suspect 保留（可能是上游正常更新），
但 report/vod-security.json 与 _pack.suspects 里都能看到。

用法：python3 scripts/scan-vod.py [--in merged-sites.json] [--out config.all.json]
           [--report FILE] [--state FILE] [--skip-jar]   # --skip-jar 只做静态检查
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import ipaddress
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TV_SOURCES = Path(__file__).resolve().parent.parent
UA = 'tv-sources-scan/1.0 (vod security scan)'
MAX_JAR_BYTES = 128 * 1024 * 1024
JAR_TIMEOUT = 20
MD5_RE = re.compile(r';md5;([0-9a-fA-F]{32})')
ALLOWED_TYPES = {0, 1, 2, 3, 4}


def log(*args: object) -> None:
    print('[scan-vod]', *args, flush=True)


def now_iso() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def host_of(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).hostname or ''
    except ValueError:
        return ''


def scheme_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).scheme or '').lower()
    except ValueError:
        return ''


def is_ip_literal(host: str) -> bool:
    if not host:
        return False
    try:
        ipaddress.ip_address(host.strip('[]'))
        return True
    except ValueError:
        return False


def read_json(path: Path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write('\n')
    os.replace(tmp, path)


def fetch_jar(url: str) -> dict:
    """下载 jar 并算 md5。返回 {md5, size, contentType, error}；不落盘（drift 同规矩）。"""
    out = {'md5': None, 'size': None, 'contentType': None, 'error': None}
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': '*/*'})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=JAR_TIMEOUT) as resp:
            out['contentType'] = resp.headers.get('content-type')
            h = hashlib.md5()
            size = 0
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_JAR_BYTES:
                    out['error'] = f'超过 {MAX_JAR_BYTES // 1024 // 1024}MB 上限'
                    return out
                h.update(chunk)
            out['size'] = size
            out['md5'] = h.hexdigest()
            out['elapsedMs'] = round((time.monotonic() - started) * 1000)
    except Exception as exc:  # noqa: BLE001 —— 扫描脚本，任何异常只记原因
        out['error'] = f'{type(exc).__name__}: {exc}'[:200]
    return out


def jar_urls_of(site: dict) -> list[str]:
    urls = []
    for field in ('jar',):
        v = site.get(field)
        if isinstance(v, str) and v.strip():
        # jar 字段形如 "https://x/y.jar;md5;hash;k;j"——取分号前第一段当 URL
            urls.append(v.split(';')[0].strip())
    return urls


def url_field_of(site: dict) -> list[str]:
    """需要做 scheme/域名检查的 URL 型字段（ext 可能是内联对象，跳过）。"""
    out = []
    for field in ('api', 'ext'):
        v = site.get(field)
        if isinstance(v, str) and '://' in v:
            out.append(v.split(';')[0].strip())
    return out


def scan_site(site: dict, cfg: dict, jar_state: dict, skip_jar: bool, jar_results: dict) -> dict:
    """返回 {name, apiHost, jarHost, verdict, reasons}。顺序：scheme → 黑名单 → jar → 佐证。"""
    reasons: list[str] = []
    verdict = 'pass'

    def block(reason: str) -> None:
        reasons.append(reason)
        nonlocal verdict
        if verdict != 'blocked':
            verdict = 'blocked'

    def suspect(reason: str) -> None:
        reasons.append(reason)
        nonlocal verdict
        if verdict == 'pass':
            verdict = 'suspect'

    # 1. scheme 白名单（url 型字段）
    sec = cfg.get('security') or cfg
    allowed_schemes = {s.lower() for s in (sec.get('allowedSchemes') or ['http', 'https'])}
    for u in url_field_of(site):
        sch = scheme_of(u)
        if sch and sch not in allowed_schemes:
            block(f'api/ext 用了不允许的协议 {sch}://')
    for u in jar_urls_of(site):
        sch = scheme_of(u)
        if sch and sch not in allowed_schemes:
            block(f'jar 用了不允许的协议 {sch}://')

    # 2. 域名黑名单
    blocklist = {d.lower() for d in (sec.get('domainBlocklist') or [])}
    for u in url_field_of(site) + jar_urls_of(site):
        host = host_of(u)
        if host and any(host == d or host.endswith('.' + d) for d in blocklist):
            block(f'域名 {host} 在黑名单')

    # 3. jar 完整性
    for ju in jar_urls_of(site):
        declared = MD5_RE.search(site.get('jar') or '')
        res = jar_results.get(ju)
        if skip_jar:
            suspect('jar 未下载检查（--skip-jar）')
            continue
        if not res or res.get('error'):
            err = (res or {}).get('error') or '未知错误'
            block(f'jar 下不动：{err}')
            continue
        md5, size = res.get('md5'), res.get('size') or 0
        ctype = (res.get('contentType') or '').lower()
        if size == 0:
            block('jar 下载为 0 字节')
            continue
        if 'text/html' in ctype:
            block('jar 实际是 HTML 页（CDN 投毒/失效页）')
            continue
        if declared and declared.group(1).lower() != md5:
            block('jar URL 自带 md5 与实际不符')
            continue
        prev = jar_state.get('jars', {}).get(ju, {}).get('md5')
        if prev and prev != md5:
            suspect(f'jar md5 与基线不同（{prev[:8]}…→{md5[:8]}…，上游换了包）')
    # 4. 佐证
    api = str(site.get('api') or '')
    if '://' in api and is_ip_literal(host_of(api.split(';')[0])):
        suspect('api 主机是裸 IP')
    try:
        t = int(site.get('type'))
    except (TypeError, ValueError):
        t = None
    if t is None or t not in ALLOWED_TYPES:
        suspect(f"site.type={site.get('type')} 不在 0-4")
    return {
        'name': site.get('name'),
        'apiHost': host_of(api.split(';')[0]) if '://' in api else '',
        'jarHost': host_of(jar_urls_of(site)[0]) if jar_urls_of(site) else '',
        'verdict': verdict,
        'reasons': reasons,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='点播聚合包安全扫描（防投毒）')
    ap.add_argument('--in', dest='inp', default=str(TV_SOURCES / 'cache/vod/merged-sites.json'))
    ap.add_argument('--out', default=str(TV_SOURCES / 'dist/config.all.json'))
    ap.add_argument('--report', default=str(TV_SOURCES / 'report/vod-security.json'))
    ap.add_argument('--state', default=str(TV_SOURCES / 'cache/vod-jar-state.json'))
    ap.add_argument('--upstreams', default=str(TV_SOURCES / 'upstreams.json'))
    ap.add_argument('--skip-jar', action='store_true', help='只做静态检查，不下载 jar')
    args = ap.parse_args(argv)

    try:
        merged = read_json(Path(args.inp))
    except (OSError, json.JSONDecodeError) as e:
        print(f'[scan-vod] 读不到聚合数据：{e}（先跑 scripts/fetch-vod.mjs）', file=sys.stderr)
        return 2
    sites = merged.get('sites') or []
    if not sites:
        print('[scan-vod] 聚合数据里没有站点，不产出', file=sys.stderr)
        return 3

    try:
        cfg = read_json(Path(args.upstreams)).get('vod') or {}
    except (OSError, json.JSONDecodeError):
        cfg = {}

    state_path = Path(args.state)
    try:
        state = read_json(state_path)
    except (OSError, json.JSONDecodeError):
        state = {'version': 1, 'jars': {}}

    # 去重后统一下载 jar（同 URL 只下一次），4 并发
    jar_urls = sorted({u for s in sites for u in jar_urls_of(s) if scheme_of(u) in ('http', 'https')})
    jar_results: dict = {}
    if not args.skip_jar and jar_urls:
        log(f'下载 {len(jar_urls)} 个 jar 做完整性检查…')
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for ju, res in zip(jar_urls, pool.map(fetch_jar, jar_urls)):
                jar_results[ju] = res
                if res.get('error'):
                    log(f'  ⚠ {host_of(ju)}: {res["error"]}')

    # 给每个站发稳定唯一 key：探测（probe-vod）与发布过滤（filter-vod）都按 key 对齐。
    # csp_/park_/hgx_ 类 api 直接当 key（后端同规则）；URL 型 api 用 名称+api 摘要，
    # 保证同一轮内唯一且跨轮稳定（同 api 的站 key 不变）。
    import hashlib

    used_keys = set()

    def site_key(raw_site: dict) -> str:
        api = str(raw_site.get('api') or '')
        base = api if re.match(r'^(csp_|park:|hgx:)', api) else (
            re.sub(r'[^\w一-鿿]+', '_', (raw_site.get('name') or ''))[:24]
            + '_' + hashlib.md5(api.encode('utf-8')).hexdigest()[:8])
        k = base or 'site'
        n = 2
        while k in used_keys:
            k = f'{base}#{n}'
            n += 1
        used_keys.add(k)
        return k

    rows = []
    kept = []
    for s in sites:
        s = dict(s)
        s['_scan_key'] = site_key(s)
        row = scan_site(s, cfg, state, args.skip_jar, jar_results)
        row['key'] = s['_scan_key']
        rows.append(row)
        if row['verdict'] != 'blocked':
            # sources 是 fetch-vod 的归因标注，只留在 cache 工作数据里，不进发布包
            # sources 是归因标注不进发布包；key 补进发布包（探测与过滤按它对齐）
            kept.append({**{k: v for k, v in s.items() if k not in ('sources', '_scan_key')}, 'key': s.get('_scan_key')})

    # 更新 jar md5 基线（无论 verdict，成功算出 md5 就记）
    for ju, res in jar_results.items():
        if res.get('md5'):
            state.setdefault('jars', {}).setdefault(ju, {})['md5'] = res['md5']
            state['jars'][ju]['seenAt'] = now_iso()
    state['updatedAt'] = now_iso()
    write_json(state_path, state)

    pack = {
        'sites': kept,
        '_pack': {
            'name': 'tv-sources 公开聚合包',
            'generatedAt': now_iso(),
            'siteCount': len(kept),
            'scan': {
                'total': len(sites),
                'pass': sum(1 for r in rows if r['verdict'] == 'pass'),
                'suspect': sum(1 for r in rows if r['verdict'] == 'suspect'),
                'blocked': sum(1 for r in rows if r['verdict'] == 'blocked'),
            },
        },
    }
    write_json(Path(args.out), pack)

    report = {
        'generatedAt': now_iso(),
        'summary': pack['_pack']['scan'],
        'sites': rows,
        'jars': [
            {
                'host': host_of(ju),
                'ok': not (res.get('error')),
                'md5': res.get('md5'),
                'size': res.get('size'),
                'contentType': res.get('contentType'),
                'error': res.get('error'),
            }
            for ju, res in sorted(jar_results.items())
        ],
    }
    write_json(Path(args.report), report)

    s = pack['_pack']['scan']
    log(f'—— 扫描完成：{s["total"]} 站 → pass {s["pass"]} / suspect {s["suspect"]} / blocked {s["blocked"]}')
    log(f'   产物 {args.out}（{len(kept)} 站）· 报告 report/vod-security.json')
    for r in rows:
        if r['verdict'] == 'blocked':
            log(f'   ⛔ {r["name"]}: {"; ".join(r["reasons"])}')
    # blocked 占比过半视为上游整体投毒，非零退出让 daily.sh 记账
    if s['total'] and s['blocked'] / s['total'] > 0.5:
        print('[scan-vod] 超过半数站点被拦截——上游疑似整体投毒，请人工确认', file=sys.stderr)
        return 4
    return 0


if __name__ == '__main__':
    sys.exit(main())
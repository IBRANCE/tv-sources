#!/usr/bin/env python3
"""点播源真探测：起一个一次性 headless apiserver，逐站跑 search → detail → play 三级。

为什么不能只看 HTTP 200：点播站的 jar spider 会"接口活着但内容空"
（搜索恒空、详情空骨架、playerContent 返回空 url）。只有三级都过才算能用。

用法：
    python3 scripts/probe-vod.py                    # 全量（326 站），4 并发
    python3 scripts/probe-vod.py --limit 5 --site 花卷
    python3 scripts/probe-vod.py --no-spawn --base http://127.0.0.1:9979   # 借用已有实例（只读探测）

约束（写死在代码里，别改）：
  * data-dir 里放的 config.sites.json 含真实 ext/token，**绝不进 git**（tmp/ 已 ignore）；
  * 只杀自己起的进程组（start_new_session + killpg），不认领别人的端口；
  * 报告只写 URL 主机名，完整地址进 tmp/vod-probe/。
"""

import argparse
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TV_SOURCES = Path(__file__).resolve().parent.parent
DEFAULT_MEOW = Path.home() / "WorkSpace/github/meow"   # 与本仓同级的 meow checkout，不写死用户目录
DEFAULT_CONFIG = Path.home() / ".local/share/com.meow.tv/data/config.sites.json"
TOOL_SITES = {"Config"}          # 工具站：照常探测，但汇总里单列
DEFAULT_WORDS = ["狂飙", "三体", "庆余年"]
PORT_CANDIDATES = range(19837, 19899)   # 19800-19899 是 dev-serve 的自动分配带，避开 9979/9981


# ----------------------------------------------------------------- utils

def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def port_free(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_port(preferred):
    if preferred and port_free(preferred):
        return preferred
    for p in PORT_CANDIDATES:
        if port_free(p):
            return p
    raise SystemExit("19837-19898 没有空闲端口，换 --port")


def http_json(base, path, payload=None, timeout=10.0):
    """一次 HTTP 调用；返回 dict(status/ms/text/error)。不抛异常，交给分类器判。"""
    url = base + path
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            return {"status": resp.status, "text": body,
                    "ms": int((time.monotonic() - t0) * 1000), "error": ""}
    except urllib.error.HTTPError as e:
        # 4xx/5xx 的正文有价值（后端会带 msg），保留
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        return {"status": e.code, "text": body,
                "ms": int((time.monotonic() - t0) * 1000), "error": f"http {e.code}"}
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        return {"status": 0, "text": "", "ms": int((time.monotonic() - t0) * 1000),
                "error": f"{type(e).__name__}: {reason}"}


def parse_json(text):
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def extract_list(obj):
    """从各种外壳里掏列表：{"list":[...]} / {"data":{"list":[...]}} / 裸数组。"""
    if isinstance(obj, list):
        return obj
    if not isinstance(obj, dict):
        return []
    for key in ("list", "data", "result", "videos"):
        val = obj.get(key)
        if isinstance(val, list):
            return val
        if isinstance(val, dict):
            inner = extract_list(val)
            if inner:
                return inner
    return []


def short(text, n=90):
    s = re.sub(r"\s+", " ", (text or "")).strip()
    return s if len(s) <= n else s[:n] + "…"


def host_of(url):
    try:
        return urllib.parse.urlparse(url).hostname or ""
    except Exception:
        return ""


# ------------------------------------------------------- 诊断分类（对齐 SourceDiag）

def classify_error(err, status, text):
    """把一级失败的原始信号归成 diagnosis kind + 中文短语。"""
    e = (err or "").lower()
    if "timeout" in e or "timed out" in e:
        return "timeout", "请求超时（源慢或限速）"
    if status == 404 and "站点不存在" in (text or ""):
        return "unsupported", "站点未加载（配置里有、当前构建没实现）"
    if status >= 500:
        return "client-parse", f"HTTP {status}（后端调用异常）"
    if status >= 400:
        return "source-down", f"HTTP {status}"
    # 运行时缺失 / 需要用户动手：这些不是源站坏了，别混进"死亡名单"
    for kw, kind, msg in (
        (("jsruntime 未配置", "pyruntime", "pyrt 未", "运行时未配置", "缺少依赖类"),
         "need-config", None),
        (("cookie", "登录", "扫码", "please login", "not configured", "config not found",
          "init incomplete", "服务器地址"), "need-config", None),
    ):
        if any(k in e for k in kw):
            return kind, "需要运行时或登录配置（先补配置再判死）"
    for k in ("unknownhost", "name or service not known", "nodename nor servname",
              "connection refused", "connectionrefused", "no route to host",
              "network is unreachable"):
        if k in e:
            return "source-down", "连接失败（域名/连接层不可达）"
    if "ssl" in e or "certificate" in e or "handshake" in e:
        return "source-down", "TLS 握手失败"
    for k in ("script eval failed", "json", "nosuchmethod", "noclassdef", "classnotfound",
              "verifyerror", "arrayindex", "nullpointer", "illegalstate", "incompatibleclasschange",
              "nosuchfield", "exception"):
        if k in e:
            return "client-parse", f"解析异常（{short(err, 46)}）"
    if "connectionrefused" in e or "connection refused" in e:
        return "source-down", "连接被拒绝（源站/接口不可达）"
    if err:
        return "source-down", f"连接失败（{short(err, 40)}）"
    return "unknown", "未知错误"


def classify_payload(obj, text, stage):
    """接口通了但内容是错误/空：返回 (kind, 短语) 或 None。"""
    if obj is None:
        head = short(text, 40)
        if not head:
            return "unknown", f"{stage} 返回空响应"
        if head.lstrip().startswith("<"):
            return "source-down", f"{stage} 返回的是网页（{head[:20]}…）"
        return "client-parse", f"{stage} 返回非 JSON（{head}）"
    if isinstance(obj, dict):
        code = obj.get("code")
        msg = str(obj.get("msg") or "").strip()
        try:
            code_bad = code is not None and int(code) < 0
        except (TypeError, ValueError):
            code_bad = False
        if code_bad:
            kind, _ = classify_error(msg, 0, "")
            return kind, f"{stage} 返回错误：{short(msg, 60)}"
    return None


# --------------------------------------------------------------- 后端实例

class DevServer:
    """dev-serve.sh 的一层薄封装：读 stdout 的 ready 行，结束时回收整个进程组。"""

    def __init__(self, meow, data_dir, port, timeout_min, log_path):
        self.meow = Path(meow)
        self.data_dir = Path(data_dir)
        self.port = port
        self.timeout_min = timeout_min
        self.log_path = Path(log_path)
        self.proc = None
        self.java_pid = None
        self.base = ""

    def start(self):
        cmd = ["bash", "server/host/dev-serve.sh",
               "--data-dir", str(self.data_dir),
               "--port", str(self.port),
               "--timeout", str(self.timeout_min)]
        log(f"起实例：{' '.join(cmd)}")
        self.proc = subprocess.Popen(
            cmd, cwd=str(self.meow), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1,
            start_new_session=True)   # 独立进程组：收尾只 killpg 自己这一组
        lines = queue.Queue()

        def pump():
            for line in self.proc.stdout:
                lines.put(line.rstrip("\n"))
            lines.put(None)

        threading.Thread(target=pump, daemon=True).start()
        out = []
        deadline = time.monotonic() + 120       # dev-serve 自己等 45s，这里放宽到 120s
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=1.0)
            except queue.Empty:
                if self.proc.poll() is not None:
                    break
                continue
            if line is None:
                break
            out.append(line)
            log("  " + line)
            m = re.search(r"ready\s+PORT=(\d+)\s+PID=(\d+)", line)
            if m:
                self.port = int(m.group(1))
                self.java_pid = int(m.group(2))
                self.base = f"http://127.0.0.1:{self.port}"
                self.log_path.write_text("\n".join(out) + "\n", encoding="utf-8")
                return self.base
        tail = "\n".join(out[-20:])
        self.log_path.write_text(tail + "\n", encoding="utf-8")
        raise SystemExit(f"实例没起来（{self.proc.poll()}）：\n{tail}")

    def stop(self):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
            for _ in range(50):
                if self.proc.poll() is not None:
                    break
                time.sleep(0.1)
            if self.proc.poll() is None:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.proc.wait(timeout=10)
        # dev-serve 的 trap 会删自己的登记文件；万一没删（被 SIGKILL），这里补一刀
        reg = self.meow / "tmp/dev-instances" / f"{self.java_pid}.json"
        if self.java_pid and reg.exists():
            try:
                reg.unlink()
            except OSError:
                pass
        log(f"实例已回收（port={self.port} java={self.java_pid}）")


def prepare_instance(meow, tv_inst, config_path, seed_jars, copy_policy=True, pyrt_addr=""):
    """把 data-dir 准备好。

    ★ dev-serve.sh 有硬约束：--data-dir 必须在 meow 仓库 tmp/ 下（它要写登记表）。
      所以真目录放 meow/tmp/<日期>-vod-probe/inst，tv-sources/tmp/vod-probe/inst 做软链，
      两边看到的是同一份文件；配置/jar 缓存这类"绝不入库"的东西仍然落在 tv-sources/tmp 里。

    policy.json 也一并复制：drpy 脚本源要靠它拿到 jsRuntime（127.0.0.1:9330），
    不复制的话 113 个 type=1 脚本源会全部报"jsRuntime 未配置"，那探测结果就是假死。
    这份文件里只有运行时地址和出口代理，没有 cookie/token。
    """
    stamp = time.strftime("%Y-%m-%d")
    real = meow / "tmp" / f"{stamp}-vod-probe" / "inst"
    real.mkdir(parents=True, exist_ok=True)
    tv_inst.parent.mkdir(parents=True, exist_ok=True)
    if tv_inst.is_symlink():
        if Path(os.path.realpath(tv_inst)) != Path(os.path.realpath(real)):
            tv_inst.unlink()
            tv_inst.symlink_to(real)
    elif tv_inst.exists():
        raise SystemExit(f"{tv_inst} 是真实目录而不是软链；先移走它（dev-serve 只认 meow/tmp 下的路径）")
    else:
        tv_inst.symlink_to(real)

    cfg_dst = real / "config.sites.json"
    if not cfg_dst.exists() or cfg_dst.stat().st_mtime < config_path.stat().st_mtime:
        shutil.copy2(config_path, cfg_dst)
        log(f"配置已复制：{config_path} → {cfg_dst}")
    else:
        log(f"配置已是最新：{cfg_dst}")

    if seed_jars:
        src = config_path.parent / "jars"
        if src.is_dir():
            dst = real / "jars"
            dst.mkdir(parents=True, exist_ok=True)
            n = 0
            for jar in src.glob("*.jar"):
                target = dst / jar.name
                if not target.exists():
                    shutil.copy2(jar, target)
                    n += 1
            if n:
                log(f"预置 jar 缓存 {n} 个（省一次dex下载；转换缓存仍由后端自己生成）")

    if copy_policy:
        policy = config_path.parent / "policy.json"
        if policy.is_file():
            if pyrt_addr:
                # 指向本次自己起的 pyrt：原值 19331 上进程没跑，照抄就整片 py 源假死
                obj = parse_json(policy.read_text(encoding="utf-8")) or {}
                obj["pyRuntimeAddr"] = pyrt_addr
                (real / "policy.json").write_text(
                    json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
                log(f"policy.json 已复制并改写 pyRuntimeAddr={pyrt_addr}")
            else:
                shutil.copy2(policy, real / "policy.json")
                log("policy.json 已复制（jsRuntime/pyRuntimeAddr/出口代理）")
    return real


class PyRuntime:
    """自己起的 pyrt（.py 脚本运行时）。

    真实环境里 pyrt 是随应用自动启动的插件（manifest autostart=true），本机上它没在跑，
    照抄 policy 的 pyRuntimeAddr=19331 会让 150 多个 _py 源全部报"运行时未配置"——
    那是环境缺陷，不是源死了。所以这里单独起一个，探测结束连自己一起回收。
    """

    def __init__(self, plugin_dir, log_path, port=0):
        self.plugin_dir = Path(plugin_dir)
        self.log_path = Path(log_path)
        self.port = port
        self.proc = None
        self.base = ""

    def start(self):
        if not (self.plugin_dir / "pyrt.py").is_file():
            return ""
        self.port = 0
        for cand in (19332, 19333, 19334, 19335):
            if port_free(cand):
                self.port = cand
                break
        if not self.port:
            log("pyrt：19332-19335 全被占，跳过（_py 源会报运行时未配置）")
            return ""
        env = dict(os.environ)
        env["PYRT_PORT"] = str(self.port)
        env.setdefault("PYRT_SCRIPTS", str(self.plugin_dir.parent.parent / "py-scripts"))
        logf = self.log_path.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "pyrt.py"], cwd=str(self.plugin_dir), env=env,
            stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
        self.base = f"http://127.0.0.1:{self.port}"
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                log(f"pyrt 启动即退出，看 {self.log_path}")
                self.stop()
                return ""
            probe = http_json(self.base, "/health", timeout=3)
            if '"ok":true' in (probe["text"] or "").replace(" ", ""):
                log(f"pyrt 已就绪：{self.base}（pid={self.proc.pid}）")
                return self.base
            time.sleep(0.5)
        log("pyrt 25s 未就绪，跳过")
        self.stop()
        return ""

    def stop(self):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        log(f"pyrt 已回收（port={self.port}）")


# ------------------------------------------------------------------ 探测

def probe_site(base, site, name, args, detail_dir, warmup=False):
    """单站三级探测。返回报告条目（不含完整 URL）。"""
    budget = args.warmup_budget if warmup else args.budget
    deadline = time.monotonic() + budget
    rec = {
        "key": site,
        "name": name,
        "kind": "tool" if site in TOOL_SITES else "site",
        "search": {"ok": False, "ms": 0, "count": 0},
        "detail": {"ok": False, "ms": 0},
        "play": {"ok": False, "ms": 0, "urlHost": ""},
        "diagnosis": "",
        "diagnosisKind": "",
        "stage": "",
    }
    if warmup:
        rec["warmup"] = True
    raw = {"key": site, "name": name}

    def remaining():
        return deadline - time.monotonic()

    def do_call(action, payload):
        left = remaining()
        if left <= 0.4:
            return None
        return http_json(base, f"/api/{urllib.parse.quote(site, safe='')}/{action}",
                         payload, timeout=min(args.http_timeout, left))

    # ---------- ① 搜索
    items = []
    word_used = ""
    for wd in args.words:
        resp = do_call("search", {"wd": wd, "pg": "1"})
        if resp is None:
            rec["stage"] = "search"
            rec["diagnosisKind"], rec["diagnosis"] = "timeout", "搜索超时（超出单站预算）"
            return rec, raw
        rec["search"]["ms"] += resp["ms"]
        obj = parse_json(resp["text"])
        raw[f"search:{wd}"] = short(resp["text"], 400)
        bad = classify_payload(obj, resp["text"], "搜索")
        if resp["status"] != 200 or bad:
            kind, msg = bad if bad else classify_error(resp["error"], resp["status"], resp["text"])
            rec["stage"] = "search"
            rec["diagnosisKind"], rec["diagnosis"] = kind, msg
            return rec, raw
        items = extract_list(obj)
        if items:
            word_used = wd
            break
        if remaining() <= 0.4:
            break
    rec["search"]["count"] = len(items)
    if word_used:
        rec["search"]["word"] = word_used
    if not items:
        # 搜索无结果 ≠ 死站：垂直/小众站（儿童/音乐/听书）往往没有「狂飙/三体/庆余年」这类词，
        # 直接判死会误杀（2026-12-17 CI 实测 155 站被这样误杀，B站分区站全军覆没）。
        # 回退 home → 分类取列表，再走 detail/play——与 /api/source-probe 的列表路径同口径。
        resp = do_call("home", {})
        if resp is None:
            rec["stage"] = "search"
            rec["diagnosisKind"], rec["diagnosis"] = "timeout", "搜索+首页超时（超出单站预算）"
            return rec, raw
        rec["search"]["ms"] += resp["ms"]
        obj = parse_json(resp["text"])
        raw["home"] = short(resp["text"], 400)
        bad = classify_payload(obj, resp["text"], "首页")
        if resp["status"] != 200 or bad:
            kind, msg = bad if bad else classify_error(resp["error"], resp["status"], resp["text"])
            rec["stage"] = "search"
            rec["diagnosisKind"], rec["diagnosis"] = "empty", f"搜索无结果且首页异常（{msg}）"
            return rec, raw
        classes = (obj or {}).get("class") or []
        tid = ""
        if classes and isinstance(classes[0], dict):
            tid = str(classes[0].get("type_id") or classes[0].get("tid") or "")
        resp = do_call("category", {"tid": tid, "pg": "1"})
        if resp is not None:
            rec["search"]["ms"] += resp["ms"]
            obj = parse_json(resp["text"])
            raw["category"] = short(resp["text"], 400)
            if resp["status"] == 200 and not classify_payload(obj, resp["text"], "分类"):
                items = extract_list(obj)
        if not items:
            rec["stage"] = "search"
            rec["diagnosisKind"] = "empty"
            rec["diagnosis"] = "搜索无结果（接口可达，词全空；home/分类也无内容）"
            return rec, raw
        rec["search"]["count"] = len(items)
        rec["searchFallback"] = True
    rec["search"]["ok"] = True

    # ---------- ② 详情
    vod = items[0]
    vod_id = str(vod.get("vod_id") or vod.get("id") or "").strip()
    raw["vod"] = {k: short(str(vod.get(k))[:300], 300) for k in
                  ("vod_id", "vod_name", "vod_remarks") if vod.get(k) is not None}
    if not vod_id:
        rec["stage"] = "detail"
        rec["diagnosisKind"] = "client-parse"
        rec["diagnosis"] = "搜索结果缺少 vod_id"
        return rec, raw
    resp = do_call("detail", {"id": vod_id})
    if resp is None:
        rec["stage"] = "detail"
        rec["diagnosisKind"], rec["diagnosis"] = "timeout", "详情超时（超出单站预算）"
        return rec, raw
    rec["detail"]["ms"] = resp["ms"]
    obj = parse_json(resp["text"])
    raw["detail"] = short(resp["text"], 3000)
    bad = classify_payload(obj, resp["text"], "详情")
    if resp["status"] != 200 or bad:
        kind, msg = bad if bad else classify_error(resp["error"], resp["status"], resp["text"])
        rec["stage"] = "detail"
        rec["diagnosisKind"], rec["diagnosis"] = kind, msg
        return rec, raw
    dlist = extract_list(obj)
    if not dlist:
        rec["stage"] = "detail"
        rec["diagnosisKind"] = "empty"
        rec["diagnosis"] = "搜索正常但详情为空"
        return rec, raw
    rec["detail"]["ok"] = True

    # ---------- ③ 播放
    detail = dlist[0]
    flag, ep_id = pick_episode(detail)
    if not flag:
        rec["stage"] = "play"
        rec["diagnosisKind"] = "empty"
        rec["diagnosis"] = "详情正常但无播放线路（vod_play_url 空）"
        return rec, raw
    raw["playline"] = {"flag": flag, "id": short(ep_id, 300)}
    resp = do_call("play", {"flag": flag, "id": ep_id})
    if resp is None:
        rec["stage"] = "play"
        rec["diagnosisKind"], rec["diagnosis"] = "timeout", "播放超时（超出单站预算）"
        return rec, raw
    rec["play"]["ms"] = resp["ms"]
    obj = parse_json(resp["text"])
    raw["play"] = short(resp["text"], 1500)
    bad = classify_payload(obj, resp["text"], "播放")
    if resp["status"] != 200 or bad:
        kind, msg = bad if bad else classify_error(resp["error"], resp["status"], resp["text"])
        rec["stage"] = "play"
        rec["diagnosisKind"], rec["diagnosis"] = kind, msg
        return rec, raw
    url = str((obj or {}).get("url") or "").strip()
    msg = str((obj or {}).get("msg") or "").strip()
    if not url:
        rec["stage"] = "play"
        rec["diagnosisKind"] = "empty"
        rec["diagnosis"] = f"播放地址为空（{short(msg, 50)}）" if msg else "播放地址为空"
        return rec, raw
    if not url.lower().startswith(("http://", "https://")):
        rec["stage"] = "play"
        rec["diagnosisKind"] = "client-parse"
        rec["diagnosis"] = "播放地址不是 http（需 parse 解析）"
        return rec, raw
    rec["play"]["ok"] = True
    rec["play"]["urlHost"] = host_of(url)
    rec["diagnosis"] = "正常"
    rec["diagnosisKind"] = "ok"
    return rec, raw


def pick_episode(detail):
    """从 vod_play_from / vod_play_url 取一条 flag + 一集 id（与前端 parsePlayLines 同规则）。"""
    froms = str(detail.get("vod_play_from") or "").split("$$$")
    groups = str(detail.get("vod_play_url") or "").split("$$$")
    for i, flag in enumerate(froms):
        if not flag.strip() or i >= len(groups):
            continue
        episodes = [e for e in groups[i].split("#") if e.strip()]
        best = ""
        for ep in episodes:
            idx = ep.find("$")
            cand = ep[idx + 1:].strip() if idx >= 0 else ep.strip()
            if not cand:
                continue
            if not best:
                best = cand
            if cand.lower().startswith(("http://", "https://")):
                best = cand
                break
        if best:
            return flag.strip(), best
    return "", ""


# ---------------------------------------------------------------- 报告

def summarize(records, meta):
    total = len(records)
    search_ok = sum(1 for r in records if r["search"]["ok"])
    detail_ok = sum(1 for r in records if r["detail"]["ok"])
    play_ok = sum(1 for r in records if r["play"]["ok"])
    reasons = {}
    for r in records:
        if r["play"]["ok"]:
            continue
        reasons[r["diagnosisKind"] or "unknown"] = reasons.get(r["diagnosisKind"] or "unknown", 0) + 1
    tool = [r for r in records if r["kind"] == "tool"]
    return {
        "generatedAt": now_iso(),
        "engine": meta,
        "summary": {
            "total": total,
            "searchOk": search_ok,
            "detailOk": detail_ok,
            "playOk": play_ok,
            "dead": total - play_ok,
            "toolSites": [r["key"] for r in tool],
            "reasonKinds": reasons,
        },
        "sites": records,
    }


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ----------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(description="点播源三级真探测（headless apiserver）")
    ap.add_argument("--meow", default=str(DEFAULT_MEOW), help="meow 仓库路径（只读借用）")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="本机真实 config.sites.json")
    ap.add_argument("--data-dir", default=str(TV_SOURCES / "tmp/vod-probe/inst"))
    ap.add_argument("--port", type=int, default=0, help="0 = 自动挑 19837-19898")
    ap.add_argument("--timeout-min", type=int, default=60, help="dev-serve 自身存活上限")
    ap.add_argument("--base", default="", help="已有的 apiserver（配 --no-spawn 用）")
    ap.add_argument("--no-spawn", action="store_true", help="不自己起实例，借用 --base")
    ap.add_argument("--site", action="append", default=[], help="只探指定 key（可重复）")
    ap.add_argument("--limit", type=int, default=0, help="只探前 N 站（调试用）")
    ap.add_argument("--workers", type=int, default=4, help="并发站数（对齐后端 probe pool）")
    ap.add_argument("--budget", type=float, default=25.0, help="单站总预算秒")
    ap.add_argument("--warmup-budget", type=float, default=180.0, help="首站的冷启动预算秒")
    ap.add_argument("--warmup", type=int, default=2, help="前 N 站按冷启动预算跑（jar 下载+dex 转换）")
    ap.add_argument("--http-timeout", type=float, default=10.0, help="单级 HTTP 超时秒")
    ap.add_argument("--word", action="append", default=[], help="搜索词，可重复")
    ap.add_argument("--out", default=str(TV_SOURCES / "report/vod-probe.json"))
    ap.add_argument("--no-seed-jars", action="store_true", help="不预置 jar 缓存")
    ap.add_argument("--no-policy", action="store_true", help="不复制 policy.json（drpy 脚本源会全挂）")
    ap.add_argument("--keep-data", action="store_true", help="保留 data-dir（默认也保留，仅提示用）")
    ap.add_argument("--pyrt-dir", default="",
                    help="pyrt 插件目录（含 pyrt.py，CI 上从 TV Release 的 pyrt zip 解出）；不给则 .py 源按运行时未配置处理")
    args = ap.parse_args(argv)

    args.words = args.word or list(DEFAULT_WORDS)
    meow = Path(args.meow).resolve()
    config_path = Path(args.config).expanduser()
    run_dir = TV_SOURCES / "tmp/vod-probe"
    run_dir.mkdir(parents=True, exist_ok=True)
    detail_dir = run_dir / "sites"
    detail_dir.mkdir(exist_ok=True)

    # pyrt sidecar：.py 源的运行时。CI/裸机上应用插件不会自动起，这里自己拉起一个，
    # 目录从 --pyrt-dir 传（TV Release 的 pyrt zip 解出来的插件目录）；起不来就让 .py 源报运行时未配置。
    pyrt = None
    pyrt_addr = ""
    if args.pyrt_dir:
        pyrt = PyRuntime(args.pyrt_dir, run_dir / "pyrt.log")
        pyrt_addr = pyrt.start()
        if pyrt_addr:
            log(f"pyrt sidecar：{pyrt_addr}")

    server = None
    try:
        if args.no_spawn:
            base = (args.base or "http://127.0.0.1:9979").rstrip("/")
        else:
            if not config_path.is_file():
                raise SystemExit(f"找不到真实源包配置：{config_path}")
            real = prepare_instance(meow, Path(args.data_dir), config_path,
                                    seed_jars=not args.no_seed_jars,
                                    copy_policy=not args.no_policy, pyrt_addr=pyrt_addr)
            port = pick_port(args.port)
            server = DevServer(meow, real, port, args.timeout_min, run_dir / "dev-serve.log")
            base = server.start()

        health = http_json(base, "/api/health", timeout=10)
        hobj = parse_json(health["text"]) or {}
        if not hobj.get("ok"):
            raise SystemExit(f"/api/health 不是 ok：{short(health['text'], 300)}")
        meta = {
            "version": hobj.get("version"),
            "sites": hobj.get("sites"),
            "configuredSites": hobj.get("configuredSites"),
            "spiderJar": hobj.get("spiderJar"),
            "jars": [{k: j.get(k) for k in ("name", "ok", "msg")} for j in (hobj.get("jars") or [])],
        }
        log(f"health ok：version={meta['version']} sites={meta['sites']} "
            f"configured={meta['configuredSites']} spiderJar={meta['spiderJar']}")
        if meta["jars"]:
            log("jars: " + short(json.dumps(meta["jars"], ensure_ascii=False), 300))

        # 站点表（includePending=1：把"配置里有但加载不了"的也列出来，单独标 unsupported）
        sites_resp = http_json(base, "/api/sites?includePending=1", timeout=15)
        sobj = parse_json(sites_resp["text"]) or {}
        sites = sobj.get("sites") if isinstance(sobj, dict) else sobj
        if not isinstance(sites, list) or not sites:
            raise SystemExit(f"/api/sites 拿不到站点表：{short(sites_resp['text'], 300)}")
        targets = []
        seen = set()
        for s in sites:
            if not isinstance(s, dict):
                continue
            key = str(s.get("key") or "").strip()
            if not key or key in seen or key.startswith("_"):
                continue
            seen.add(key)
            targets.append({"key": key, "name": str(s.get("name") or key),
                            "health": s.get("health") or {}})
        write_json(run_dir / "targets-all.json", targets)
        if args.site:
            want = set(args.site)
            targets = [t for t in targets if t["key"] in want]
        targets.sort(key=lambda t: t["key"])
        if args.limit:
            targets = targets[:args.limit]
        log(f"待探 {len(targets)} 站（workers={args.workers} budget={args.budget}s）")
        write_json(run_dir / "targets.json", targets)

        # 冷启动预热：第一站要付 jar 下载 + dex→class 转换的一次性成本，
        # 用宽预算跑，否则它会被 10s 超时误判成死源。
        warm_keys = {t["key"] for t in targets[:max(0, args.warmup)]}
        specs = [(t, t["key"] in warm_keys) for t in targets]

        records = []
        raw_all = {}
        done = 0
        lock = threading.Lock()

        def task(spec):
            nonlocal done
            t, warm = spec
            if (t["health"] or {}).get("unsupported"):
                reason = str(t["health"].get("unsupportedReason") or "该源在当前构建不可用")
                rec = {"key": t["key"], "name": t["name"],
                       "kind": "tool" if t["key"] in TOOL_SITES else "site",
                       "search": {"ok": False, "ms": 0, "count": 0},
                       "detail": {"ok": False, "ms": 0},
                       "play": {"ok": False, "ms": 0, "urlHost": ""},
                       "diagnosis": reason, "diagnosisKind": "unsupported",
                       "stage": "load", "unsupported": True}
                raw = {"key": t["key"], "name": t["name"], "unsupported": reason}
            else:
                rec, raw = probe_site(base, t["key"], t["name"], args, detail_dir, warm)
            with lock:
                records.append(rec)
                raw_all[t["key"]] = raw
                done += 1
                flag = "✅" if rec["play"]["ok"] else ("◻" if rec["search"]["ok"] else "❌")
                log(f"{done:>3}/{len(specs)} {flag} {t['key']} "
                    f"s{'ok' if rec['search']['ok'] else 'x'}/"
                    f"d{'ok' if rec['detail']['ok'] else 'x'}/"
                    f"p{'ok' if rec['play']['ok'] else 'x'} "
                    f"{rec['search']['ms']}+{rec['detail']['ms']}+{rec['play']['ms']}ms "
                    f"{rec['diagnosis']}")

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            list(pool.map(task, specs))

        order = {t["key"]: i for i, t in enumerate(targets)}
        records.sort(key=lambda r: order.get(r["key"], 1 << 30))
        report = summarize(records, meta)
        write_json(Path(args.out), report)
        write_json(run_dir / "raw.json", raw_all)
        log(f"报告已写：{args.out}")
        s = report["summary"]
        log(f"汇总 total={s['total']} searchOk={s['searchOk']} "
            f"detailOk={s['detailOk']} playOk={s['playOk']} dead={s['dead']}")
        log("死因：" + json.dumps(s["reasonKinds"], ensure_ascii=False))
        return 0
    finally:
        if server is not None:
            server.stop()
        if pyrt is not None:
            pyrt.stop()


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env node
/**
 * report.mjs —— 把几份探测产物合并成一份运维报告。
 *
 * 输入（缺哪个只在 missing 里记一笔，绝不报错退出）：
 *   dist/fetch-summary.json   ← scripts/fetch.mjs
 *   report/live-probe.json    ← scripts/probe-live.py
 *   report/vod-probe.json     ← scripts/probe-vod.py
 *   report/drift.json         ← scripts/drift.py（这里只取摘要，全文留在原文件）
 *
 * 输出：
 *   report/latest.json  机器可读（含 health.upstreams，客户端回填源健康得分用）
 *   report/latest.html  自包含单页（内联 CSS，无任何外部资源）
 *
 * 用法：
 *   node scripts/report.mjs [--root DIR] [--dist DIR] [--report-dir DIR]
 *                           [--out-json FILE] [--out-html FILE]
 *
 * 为什么容错这么松：四个产出物由不同脚本、不同轮次写出，字段名还在演进。
 * cron 里整天收告警邮件不如显示「缺失」——缺数据本身就在报告上看得见。
 */

import { readFile, writeFile, mkdir, stat } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const DEFAULT_ROOT = path.resolve(HERE, '..')
const TZ = process.env.TV_REPORT_TZ || 'Asia/Shanghai'

// ---------------------------------------------------------------- 参数

function parseArgs(argv) {
  const out = {}
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i]
    if (!a.startsWith('--')) continue
    const key = a.slice(2)
    if (key === 'help') {
      out.help = true
      continue
    }
    const next = argv[i + 1]
    if (!next || next.startsWith('--')) {
      out[key] = true
      continue
    }
    out[key] = next
    i++
  }
  return out
}

const args = parseArgs(process.argv.slice(2))
if (args.help) {
  console.log(`用法: node scripts/report.mjs [--root DIR] [--dist DIR] [--report-dir DIR]
                            [--out-json FILE] [--out-html FILE]
默认: root=${DEFAULT_ROOT}
      dist=<root>/dist  report-dir=<root>/report
      out-json=<report-dir>/latest.json  out-html=<report-dir>/latest.html
显式传入的 --dist/--report-dir/--out-* 若是相对路径，按当前工作目录解析。`)
  process.exit(0)
}

// 相对路径的口径：默认值挂 root 下；显式传的参数按 cwd 解析（跟普通命令行工具一致）。
// 踩过：两者混用会把 fixture 输出写进 cache/report-fixtures/cache/report-fixtures/。
const ROOT = path.resolve(typeof args.root === 'string' ? args.root : DEFAULT_ROOT)
const DIST_DIR = typeof args.dist === 'string' ? path.resolve(args.dist) : path.join(ROOT, 'dist')
const REPORT_DIR = typeof args['report-dir'] === 'string' ? path.resolve(args['report-dir']) : path.join(ROOT, 'report')
const OUT_JSON = typeof args['out-json'] === 'string' ? path.resolve(args['out-json']) : path.join(REPORT_DIR, 'latest.json')
const OUT_HTML = typeof args['out-html'] === 'string' ? path.resolve(args['out-html']) : path.join(REPORT_DIR, 'latest.html')

const INPUTS = {
  fetch: path.join(DIST_DIR, 'fetch-summary.json'),
  liveProbe: path.join(REPORT_DIR, 'live-probe.json'),
  vodProbe: path.join(REPORT_DIR, 'vod-probe.json'),
  vodSecurity: path.join(REPORT_DIR, 'vod-security.json'),
  drift: path.join(REPORT_DIR, 'drift.json'),
}

// ---------------------------------------------------------------- 小工具

const num = (v) => {
  const n = typeof v === 'number' ? v : Number(v)
  return Number.isFinite(n) ? n : null
}

function pickNum(obj, keys) {
  if (!obj || typeof obj !== 'object') return null
  for (const k of keys) {
    const n = num(obj[k])
    if (n !== null) return n
  }
  return null
}

function pickStr(obj, keys) {
  if (!obj || typeof obj !== 'object') return null
  for (const k of keys) {
    const v = obj[k]
    if (typeof v === 'string' && v.trim()) return v.trim()
  }
  return null
}

function pickBool(obj, keys) {
  if (!obj || typeof obj !== 'object') return null
  for (const k of keys) {
    if (typeof obj[k] === 'boolean') return obj[k]
  }
  return null
}

/** 找出第一个数组字段；兼容 {items:[...]} / {list:[...]} 包装 */
function firstArray(obj, keys) {
  if (!obj || typeof obj !== 'object') return null
  for (const k of keys) {
    if (Array.isArray(obj[k])) return obj[k]
  }
  for (const k of keys) {
    const wrap = obj[k]
    if (wrap && typeof wrap === 'object' && !Array.isArray(wrap)) {
      for (const inner of ['items', 'list', 'data', 'rows']) {
        if (Array.isArray(wrap[inner])) return wrap[inner]
      }
    }
  }
  return null
}

/**
 * 存活率归一化到 0..1。
 * probe 脚本可能写 0.68 也可能写 68.2（百分比），这里统一：>1.5 当百分比。
 */
function normRate(raw, alive, probed) {
  const r = num(raw)
  if (r !== null) return Math.max(0, Math.min(1, r > 1.5 ? r / 100 : r))
  if (num(alive) !== null && num(probed) > 0) return Math.max(0, Math.min(1, alive / probed))
  return null
}

const sum = (list, sel) => list.reduce((acc, x) => acc + (num(sel(x)) || 0), 0)

const fmtRate = (r) => (r === null || r === undefined ? '—' : `${(r * 100).toFixed(1)}%`)
const fmtNum = (n) => (n === null || n === undefined ? '—' : Number(n).toLocaleString('zh-CN'))

function fmtTime(d) {
  const dt = d instanceof Date ? d : new Date(d)
  if (Number.isNaN(dt.getTime())) return '—'
  try {
    return dt.toLocaleString('zh-CN', { timeZone: TZ, hour12: false })
  } catch {
    return dt.toISOString()
  }
}

function esc(v) {
  if (v === null || v === undefined) return ''
  return String(v)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

const relOf = (p) => path.relative(ROOT, p) || p
const log = (...a) => console.log('[report]', ...a)

async function readJsonSafe(file) {
  try {
    const st = await stat(file)
    const txt = await readFile(file, 'utf8')
    if (!txt.trim()) return { present: false, value: null, mtime: st.mtime.toISOString(), error: '空文件' }
    return { present: true, value: JSON.parse(txt), mtime: st.mtime.toISOString(), error: null }
  } catch (e) {
    if (e && e.code === 'ENOENT') return { present: false, value: null, mtime: null, error: null }
    return { present: false, value: null, mtime: null, error: String(e && e.message ? e.message : e) }
  }
}

/** 从 URL 或 host:port 取主机名；拿不到就原样返回 */
function hostOf(v) {
  const s = String(v || '').trim()
  if (!s) return ''
  try {
    return new URL(s).host || s
  } catch {
    return s.replace(/^[a-z]+:\/\//i, '').split('/')[0] || s
  }
}

// ---------------------------------------------------------------- 归一化

function normalizeFetch(raw) {
  if (!raw) return null
  const list = firstArray(raw, ['upstreams', 'sources', 'live']) || []
  const upstreams = list.map((u) => ({
    name: pickStr(u, ['name', 'id', 'source', 'title']) || '未命名',
    enabled: pickBool(u, ['enabled']) !== false,
    ok: pickBool(u, ['ok', 'success']) ?? !pickStr(u, ['error', 'failReason']),
    channels: pickNum(u, ['channels', 'channelCount', 'count', 'total', 'items']),
    urls: pickNum(u, ['urls', 'urlCount', 'lines', 'lineCount']),
    groups: pickNum(u, ['groups', 'groupCount', 'categories', 'categoryCount']),
    latencyMs: pickNum(u, ['latencyMs', 'ms', 'tookMs', 'elapsedMs']),
    via: pickStr(u, ['via', 'mirror', 'urlUsed', 'usedUrl', 'source']),
    note: pickStr(u, ['note', 'error', 'failReason', 'detail']),
  }))
  const totals = raw.totals || raw.summary || {}
  const merged = raw.merged && typeof raw.merged === 'object' ? raw.merged : {}
  const channelsSum = upstreams.length ? sum(upstreams, (u) => u.channels) : null
  const mergedChannels =
    pickNum(merged, ['channels', 'channelCount']) ??
    pickNum(totals, ['mergedChannels', 'dedupChannels', 'uniqueChannels']) ??
    pickNum(raw, ['mergedChannels'])
  const channels = pickNum(totals, ['channels', 'total', 'channelCount', 'rawChannels']) ?? channelsSum
  return {
    available: true,
    generatedAt: pickStr(raw, ['generatedAt', 'generated_at', 'at', 'date']) || null,
    upstreams,
    totals: {
      upstreams: pickNum(totals, ['upstreams', 'sources', 'upstreamCount']) ?? upstreams.length,
      channels,
      mergedChannels,
      mergedUrls: pickNum(merged, ['urls', 'urlCount', 'lines']),
      groups: pickNum(merged, ['groupCount']) ?? pickNum(totals, ['groups', 'categories', 'groupCount']),
    },
  }
}

function normalizeProbeLive(raw) {
  if (!raw) return null
  const list = firstArray(raw, ['upstreams', 'sources', 'live']) || []
  const upstreams = list.map((u) => {
    const probed = pickNum(u, ['probed', 'checked', 'tested', 'count', 'sampled'])
    const alive = pickNum(u, ['alive', 'ok', 'aliveCount', 'passed'])
    return {
      name: pickStr(u, ['name', 'id', 'source', 'upstream']) || '未命名',
      probed,
      alive,
      aliveRate: normRate(pickStr(u, ['aliveRate', 'rate', 'ratio']) ?? u.aliveRate, alive, probed),
      dead: pickNum(u, ['dead', 'failed', 'fail', 'deadCount']),
      note: pickStr(u, ['note', 'error', 'detail']),
    }
  })

  const channelsRaw = firstArray(raw, ['channels', 'results', 'items', 'probes']) || []
  const channels = channelsRaw.map((c) => {
    const okBool = pickBool(c, ['ok', 'alive', 'passed', 'success'])
    const status = pickStr(c, ['status', 'state'])
    const dead = okBool === false || (okBool === null && status ? !/^(ok|alive|pass|200)$/i.test(status) : false)
    return {
      upstream: pickStr(c, ['upstream', 'source', 'provider']) || '',
      name: pickStr(c, ['name', 'channel', 'title', 'channelName']) || '未命名',
      host: pickStr(c, ['host', 'urlHost']) || hostOf(pickStr(c, ['url', 'src', 'address'])),
      status: status || (okBool === false ? 'fail' : okBool ? 'ok' : 'unknown'),
      dead,
      resolution: pickStr(c, ['resolution', 'res']),
      codec: pickStr(c, ['codec']),
      bitrate: pickNum(c, ['bitrate', 'bitrateKbps']),
      error: pickStr(c, ['error', 'reason', 'note']),
    }
  })
  const deadChannels = channels.filter((c) => c.dead)

  const probedSum = sum(upstreams, (u) => u.probed)
  const aliveSum = sum(upstreams, (u) => u.alive)
  const totals = raw.totals || raw.summary || {}
  return {
    available: true,
    generatedAt: pickStr(raw, ['generatedAt', 'generated_at', 'at', 'date']) || null,
    mode: pickStr(raw, ['mode', 'scope']) || (probedSum && channels.length > probedSum ? 'full' : 'sample'),
    upstreams,
    totals: {
      upstreams: pickNum(totals, ['upstreams', 'sources']) ?? upstreams.length,
      probed: pickNum(totals, ['probed', 'checked', 'tested', 'total']) ?? (upstreams.length ? probedSum : null),
      alive: pickNum(totals, ['alive', 'ok', 'passed']) ?? (upstreams.length ? aliveSum : null),
      aliveRate: normRate(totals.aliveRate, pickNum(totals, ['alive', 'ok', 'passed']) ?? aliveSum, pickNum(totals, ['probed', 'checked', 'tested', 'total']) ?? probedSum),
    },
    deadChannels,
    deadChannelTotal: deadChannels.length,
  }
}

/**
 * 读一级探测结果。兼容三种写法：
 *   {search:{ok,ms}} / {search:true} / {searchOk:true,searchMs:123}
 * 播放这一级各脚本叫法不同，所以接受一组候选键名。
 */
function vodLevel(s, keys) {
  for (const key of keys) {
    const v = s[key]
    if (v && typeof v === 'object' && !Array.isArray(v)) {
      return { ok: pickBool(v, ['ok', 'alive', 'success', 'pass']) ?? null, ms: pickNum(v, ['ms', 'latencyMs', 'tookMs', 'elapsedMs']) }
    }
    if (typeof v === 'boolean') return { ok: v, ms: null }
    const okKey = `${key}Ok`
    if (typeof s[okKey] === 'boolean') {
      return { ok: s[okKey], ms: pickNum(s, [`${key}Ms`, `${key}LatencyMs`]) }
    }
  }
  return { ok: null, ms: null }
}

function normalizeVod(raw) {
  if (!raw) return null
  const list = firstArray(raw, ['sites', 'items', 'results']) || []
  const sites = list.map((s) => {
    const levels = {
      search: vodLevel(s, ['search']),
      detail: vodLevel(s, ['detail']),
      playerContent: vodLevel(s, ['playerContent', 'play', 'playback', 'player']),
    }
    const allOk = [levels.search.ok, levels.detail.ok, levels.playerContent.ok]
    const explicit = pickBool(s, ['ok', 'alive', 'healthy'])
    const ok = explicit !== null ? explicit : allOk.every((v) => v === true)
    return {
      key: pickStr(s, ['key', 'site', 'siteKey', 'id']) || '未命名',
      name: pickStr(s, ['name', 'title', 'label']) || '',
      host: pickStr(s, ['host', 'domain']) || '',
      search: levels.search,
      detail: levels.detail,
      playerContent: levels.playerContent,
      ok,
      level: [levels.search.ok, levels.detail.ok, levels.playerContent.ok].filter((v) => v === true).length,
      reason: pickStr(s, ['diagnosis', 'diagnosisText', 'reason', 'error', 'note', 'failure', 'failReason']),
      stage: pickStr(s, ['stage']),
      warmup: pickBool(s, ['warmup', 'sample']) === true,
      ms: pickNum(s, ['ms', 'totalMs', 'latencyMs']),
    }
  })
  const totals = raw.totals || raw.summary || {}
  const dead = pickNum(totals, ['dead', 'failed'])
  const alive = pickNum(totals, ['alive', 'ok', 'healthy', 'pass']) ?? sites.filter((s) => s.ok).length
  const total = pickNum(totals, ['total', 'sites', 'count']) ?? sites.length
  const engineRaw = raw.engine && typeof raw.engine === 'object' ? raw.engine : {}
  const jars = Array.isArray(engineRaw.jars) ? engineRaw.jars : []
  return {
    available: true,
    generatedAt: pickStr(raw, ['generatedAt', 'generated_at', 'at', 'date']) || null,
    mode: pickStr(raw, ['mode']) || 'three-level',
    sites,
    totals: {
      total,
      alive,
      dead,
      searchOk: pickNum(totals, ['searchOk', 'search']) ?? sites.filter((s) => s.search.ok).length,
      detailOk: pickNum(totals, ['detailOk', 'detail']) ?? sites.filter((s) => s.detail.ok).length,
      playerOk: pickNum(totals, ['playerOk', 'playOk', 'playerContent']) ?? sites.filter((s) => s.playerContent.ok).length,
      aliveRate: normRate(totals.aliveRate, alive, total),
    },
    engine: {
      version: pickStr(engineRaw, ['version']),
      sites: pickNum(engineRaw, ['sites']),
      configuredSites: pickNum(engineRaw, ['configuredSites']),
      spiderJar: pickBool(engineRaw, ['spiderJar']),
      jarsTotal: jars.length || null,
      jarsOk: jars.length ? jars.filter((j) => j && j.ok !== false).length : null,
    },
  }
}

function summarizeDrift(raw) {
  if (!raw) return { available: false }
  const list = firstArray(raw, ['upstreams', 'sources']) || []
  const upstreams = list.map((u) => {
    const mirrors = Array.isArray(u.mirrors) ? u.mirrors : []
    return {
      name: pickStr(u, ['name', 'id']) || '未命名',
      enabled: pickBool(u, ['enabled']) !== false,
      ok: pickBool(u, ['ok']) ?? false,
      httpStatus: pickNum(u, ['httpStatus', 'statusCode', 'code']),
      latencyMs: pickNum(u, ['latencyMs', 'ms']),
      status: pickStr(u, ['status']),
      changed: pickBool(u, ['changed']) === true,
      error: pickStr(u, ['error']),
      mirrors: mirrors.map((m) => ({
        url: pickStr(m, ['url']),
        ok: pickBool(m, ['ok']) ?? false,
        httpStatus: pickNum(m, ['httpStatus', 'statusCode']),
        latencyMs: pickNum(m, ['latencyMs', 'ms']),
        error: pickStr(m, ['error']),
      })),
    }
  })
  const spiderRaw = raw.spider && typeof raw.spider === 'object' ? raw.spider : {}
  const spider = {
    present: pickBool(spiderRaw, ['configExists', 'present']) ?? null,
    configPath: pickStr(spiderRaw, ['configPath']),
    host: pickStr(spiderRaw, ['urlHost', 'host']),
    file: pickStr(spiderRaw, ['fileName', 'file']),
    md5: pickStr(spiderRaw, ['md5']),
    previousMd5: pickStr(spiderRaw, ['previousMd5']),
    declaredMd5: pickStr(spiderRaw, ['declaredMd5']),
    changed: pickBool(spiderRaw, ['changed']) === true,
    broken: pickBool(spiderRaw, ['broken']) === true,
    md5Mismatch: pickBool(spiderRaw, ['md5Mismatch']) === true,
    sizeBytes: pickNum(spiderRaw, ['sizeBytes', 'size']),
    note: pickStr(spiderRaw, ['note', 'error']),
    checkedAt: pickStr(spiderRaw, ['checkedAt']),
  }
  const totals = raw.summary || raw.totals || {}
  return {
    available: true,
    path: relOf(INPUTS.drift),
    generatedAt: pickStr(raw, ['generatedAt', 'generated_at', 'at']) || null,
    timeoutSeconds: pickNum(raw, ['timeoutSeconds']),
    upstreams,
    spider,
    summary: {
      urls: pickNum(totals, ['urls', 'total']) ?? upstreams.reduce((n, u) => n + 1 + u.mirrors.length, 0),
      ok: pickNum(totals, ['ok']) ?? upstreams.filter((u) => u.ok).length,
      broken: pickNum(totals, ['broken', 'failed']) ?? upstreams.filter((u) => !u.ok).length,
      changed: pickNum(totals, ['changed']) ?? (spider.changed ? 1 : 0) + upstreams.filter((u) => u.changed).length,
      spiderChanged: spider.changed,
      spiderBroken: spider.broken,
    },
  }
}

function normalizeVodSecurity(raw) {
  if (!raw) return null
  const list = firstArray(raw, ['sites', 'items', 'results']) || []
  // 报告里只保留 suspect / blocked——pass 的进发布包就行，不用在报告里占版面
  const flagged = list
    .filter((s) => s && s.verdict && s.verdict !== 'pass')
    .map((s) => ({
      name: pickStr(s, ['name']) || '未命名',
      apiHost: pickStr(s, ['apiHost']) || '',
      jarHost: pickStr(s, ['jarHost']) || '',
      verdict: pickStr(s, ['verdict']) || 'unknown',
      reasons: Array.isArray(s.reasons) ? s.reasons.map(String) : [],
    }))
  const totals = raw.summary || raw.totals || {}
  const jars = Array.isArray(raw.jars) ? raw.jars : []
  return {
    available: true,
    generatedAt: pickStr(raw, ['generatedAt']) || null,
    totals: {
      total: pickNum(totals, ['total']),
      pass: pickNum(totals, ['pass']),
      suspect: pickNum(totals, ['suspect']) ?? flagged.filter((s) => s.verdict === 'suspect').length,
      blocked: pickNum(totals, ['blocked']) ?? flagged.filter((s) => s.verdict === 'blocked').length,
    },
    flagged,
    jars: { total: jars.length, ok: jars.filter((j) => j && j.ok !== false).length },
  }
}

// ---------------------------------------------------------------- 组装

function buildModel({ fetch, probe, vod, vodSecurity, drift, missing }) {
  const gen = new Date()

  // 上游存活率表：以 probe 为主，补 fetch 的频道数
  const fetchByName = new Map()
  for (const u of fetch?.upstreams || []) fetchByName.set(u.name, u)

  const probeByName = new Map()
  for (const u of probe?.upstreams || []) probeByName.set(u.name, u)

  const names = []
  for (const n of [...fetchByName.keys(), ...probeByName.keys()]) {
    if (!names.includes(n)) names.push(n)
  }
  const rows = names.map((name) => {
    const f = fetchByName.get(name)
    const p = probeByName.get(name)
    return {
      name,
      channels: f?.channels ?? null,
      urls: f?.urls ?? null,
      groups: f?.groups ?? null,
      fetchOk: f ? f.ok : null,
      probed: p?.probed ?? null,
      alive: p?.alive ?? null,
      aliveRate: p?.aliveRate ?? null,
      note: p?.note || f?.note || '',
    }
  })
  rows.sort((a, b) => {
    const ra = a.aliveRate
    const rb = b.aliveRate
    if (ra !== rb) return (rb ?? -1) - (ra ?? -1)
    return String(a.name).localeCompare(String(b.name))
  })

  const healthUpstreams = rows.map((r) => ({
    name: r.name,
    aliveRate: r.aliveRate,
    channels: r.channels,
    probed: r.probed,
    alive: r.alive,
  }))

  const vodDead = (vod?.sites || []).filter((s) => !s.ok).sort((a, b) => String(a.key).localeCompare(String(b.key)))

  return {
    generatedAt: gen.toISOString(),
    generatedAtLocal: fmtTime(gen),
    timezone: TZ,
    missing,
    inputs: {
      fetch: { path: relOf(INPUTS.fetch), present: Boolean(fetch), mtime: null },
      liveProbe: { path: relOf(INPUTS.liveProbe), present: Boolean(probe), mtime: null },
      vodProbe: { path: relOf(INPUTS.vodProbe), present: Boolean(vod), mtime: null },
      vodSecurity: { path: relOf(INPUTS.vodSecurity), present: Boolean(vodSecurity) },
      drift: { path: relOf(INPUTS.drift), present: Boolean(drift) },
    },
    live: {
      fetch: fetch || { available: false },
      probe: probe || { available: false },
      upstreams: rows,
      totals: {
        upstreams: rows.length,
        channels: fetch?.totals?.channels ?? null,
        mergedChannels: fetch?.totals?.mergedChannels ?? null,
        groups: fetch?.totals?.groups ?? null,
        probed: probe?.totals?.probed ?? null,
        alive: probe?.totals?.alive ?? null,
        aliveRate: probe?.totals?.aliveRate ?? null,
      },
      deadChannels: (probe?.deadChannels || []).slice(0, 200),
      deadChannelTotal: probe?.deadChannelTotal ?? 0,
    },
    vod: vod
      ? {
          available: true,
          generatedAt: vod.generatedAt,
          mode: vod.mode,
          totals: vod.totals,
          engine: vod.engine,
          dead: vodDead.slice(0, 200),
          deadTotal: vodDead.length,
        }
      : { available: false },
    drift: drift || { available: false },
    vodSecurity: vodSecurity || { available: false },
    // 给客户端回填源健康得分用的最小元数据（见 docs/integration.md）
    health: {
      updatedAt: gen.toISOString(),
      source: 'report/latest.json',
      upstreams: healthUpstreams,
    },
  }
}

// ---------------------------------------------------------------- HTML

const CSS = `
:root{
  --bg:#0f1115; --panel:#161a21; --panel-2:#1d222b; --line:#262d38;
  --fg:#e6e9ef; --dim:#98a2b3; --ok:#3ddc97; --warn:#ffb454; --bad:#ff5d6c; --accent:#6ea8fe;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--fg);
  font:14px/1.55 -apple-system,"Segoe UI","Noto Sans CJK SC","Noto Sans SC",system-ui,sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:28px 20px 56px}
h1{font-size:20px;margin:0 0 6px;font-weight:650;letter-spacing:.2px}
h2{font-size:15px;margin:0 0 12px;font-weight:600;color:var(--fg)}
h2 .count{color:var(--dim);font-weight:400;margin-left:6px;font-size:13px}
.sub{color:var(--dim);font-size:12.5px;margin:0}
.sub code{background:var(--panel-2);border:1px solid var(--line);border-radius:4px;padding:1px 5px;font-size:12px}
.banner{margin:18px 0 0;padding:10px 13px;border-radius:8px;border:1px solid #4a3a1c;
  background:#221c10;color:var(--warn);font-size:13px}
.banner b{color:var(--warn)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;margin:20px 0 26px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 15px}
.card .k{color:var(--dim);font-size:12px;letter-spacing:.3px}
.card .v{font-size:23px;font-weight:650;margin:6px 0 2px;font-variant-numeric:tabular-nums}
.card .x{color:var(--dim);font-size:12px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px 16px 6px;margin:0 0 20px}
table{width:100%;border-collapse:collapse;font-size:13px;margin:0 0 12px}
th,td{text-align:left;padding:7px 9px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:500;font-size:12px;background:var(--panel-2);position:sticky;top:0}
tbody tr:hover{background:#191e26}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.mono{font-family:ui-monospace,"JetBrains Mono",Menlo,Consolas,monospace;font-size:12px;color:var(--dim);
  word-break:break-all}
.ok{color:var(--ok)} .bad{color:var(--bad)} .warn{color:var(--warn)} .dim{color:var(--dim)}
.tag{display:inline-block;padding:0 7px;border-radius:20px;font-size:11.5px;line-height:19px;border:1px solid var(--line)}
.tag.ok{color:var(--ok);border-color:#1f5c44;background:#0f2a20}
.tag.bad{color:var(--bad);border-color:#5c2029;background:#2a1014}
.tag.warn{color:var(--warn);border-color:#5c4520;background:#2a2110}
.bar{position:relative;height:6px;border-radius:4px;background:#20252e;min-width:84px;overflow:hidden}
.bar i{position:absolute;inset:0 auto 0 0;border-radius:4px;background:linear-gradient(90deg,#2f6f5a,#3ddc97)}
.bar i.warn{background:linear-gradient(90deg,#7a5a1c,#ffb454)}
.bar i.bad{background:linear-gradient(90deg,#7a2a30,#ff5d6c)}
.rate{display:flex;align-items:center;gap:9px;white-space:nowrap}
.empty{padding:18px 2px 20px;color:var(--dim);font-size:13px}
footer{margin-top:8px;color:var(--dim);font-size:12px;line-height:1.7}
footer code{background:var(--panel-2);border:1px solid var(--line);border-radius:4px;padding:1px 5px}
@media (max-width:640px){.wrap{padding:18px 12px 40px}th,td{padding:6px 6px}.card .v{font-size:20px}}
`

function bar(rate) {
  if (rate === null || rate === undefined) return '<span class="dim">—</span>'
  const pct = Math.max(0, Math.min(100, rate * 100))
  const cls = pct >= 60 ? '' : pct >= 30 ? 'warn' : 'bad'
  return `<div class="rate"><div class="bar"><i class="${cls}" style="width:${pct.toFixed(1)}%"></i></div><span>${fmtRate(rate)}</span></div>`
}

function levelCell(lv) {
  if (!lv || lv.ok === null) return '<span class="dim">–</span>'
  const ms = lv.ms !== null && lv.ms !== undefined ? `<span class="dim"> ${Math.round(lv.ms)}ms</span>` : ''
  return lv.ok ? `<span class="ok">✓</span>${ms}` : `<span class="bad">✗</span>${ms}`
}

function renderHtml(m) {
  const out = []
  const missingBanner = m.missing.length
    ? `<div class="banner">本轮缺少输入（已跳过，未中断）：<b>${m.missing.map(esc).join('</b>、<b>')}</b></div>`
    : ''

  const liveTotals = m.live.totals
  const vodTotals = m.vod.available ? m.vod.totals : null
  const secTotals = m.vodSecurity.available ? m.vodSecurity.totals : null
  const drift = m.drift

  // 总览卡片
  const cards = [
    {
      k: '聚合上游 / 频道',
      v: `${fmtNum(liveTotals.upstreams)} / ${fmtNum(liveTotals.channels)}`,
      x: liveTotals.mergedChannels !== null ? `去重后 ${fmtNum(liveTotals.mergedChannels)} 条 · 分组 ${fmtNum(liveTotals.groups)}` : 'fetch 数据缺失',
    },
    {
      k: '直播存活性',
      v: fmtRate(liveTotals.aliveRate),
      x: liveTotals.probed !== null ? `抽样 ${fmtNum(liveTotals.probed)} · 存活 ${fmtNum(liveTotals.alive)}` : 'probe 数据缺失',
    },
    {
      k: '点播站点健康',
      v: vodTotals ? `${fmtNum(vodTotals.alive)} / ${fmtNum(vodTotals.total)}` : '—',
      x: vodTotals ? `三级全通 · 搜索 ${fmtNum(vodTotals.searchOk)} / 详情 ${fmtNum(vodTotals.detailOk)} / 播放 ${fmtNum(vodTotals.playerOk)}` : 'vod-probe 数据缺失',
    },
    {
      k: '点播安全扫描',
      v: secTotals ? `${fmtNum(secTotals.pass)} / ${fmtNum(secTotals.total)}` : '—',
      x: secTotals ? `通过 · 拦截 ${fmtNum(secTotals.blocked)} · 存疑 ${fmtNum(secTotals.suspect)}` : 'vod-security 数据缺失',
    },
    {
      k: '漂移监控',
      v: drift.available ? `变化 ${fmtNum(drift.summary.changed)} · 不可达 ${fmtNum(drift.summary.broken)}` : '—',
      x: drift.available ? `spider md5 ${drift.spider.changed ? '已变化' : drift.spider.broken ? '不可达' : '未变'}` : 'drift 数据缺失',
    },
  ]

  const cardHtml = cards
    .map(
      (c) => `<div class="card"><div class="k">${esc(c.k)}</div><div class="v">${esc(c.v)}</div><div class="x">${esc(c.x)}</div></div>`,
    )
    .join('')

  // 上游存活率表
  const upstreamRows = m.live.upstreams.length
    ? m.live.upstreams
        .map((r) => {
          // 0 抽样 ≠ 全红：没探测过就老实写「未探测」，别拿没数据当结论
          const noProbe = r.probed === null || r.probed === 0 || r.aliveRate === null
          const status = noProbe
            ? r.fetchOk === false
              ? '<span class="tag bad">聚合失败</span>'
              : '<span class="tag dim">未探测</span>'
            : r.aliveRate >= 0.6
              ? '<span class="tag ok">健康</span>'
              : r.aliveRate >= 0.3
                ? '<span class="tag warn">偏低</span>'
                : '<span class="tag bad">基本全红</span>'
          return `<tr><td>${esc(r.name)}</td><td>${status}</td><td class="n">${fmtNum(r.channels)}</td><td class="n">${fmtNum(r.urls)}</td><td class="n">${fmtNum(r.groups)}</td><td class="n">${fmtNum(r.probed)}</td><td class="n">${fmtNum(r.alive)}</td><td>${bar(r.aliveRate)}</td><td class="mono">${esc(r.note || '')}</td></tr>`
        })
        .join('')
    : '<tr><td colspan="9" class="empty">没有上游数据（fetch / probe 均缺失）</td></tr>'

  // 点播死亡名单
  const engineLine =
    m.vod.available && m.vod.engine
      ? `<div class="dim" style="font-size:12px;padding:0 0 10px">探测引擎：配置站点 ${fmtNum(m.vod.engine.configuredSites)} · 运行时站点 ${fmtNum(m.vod.engine.sites)} · spider jar ${m.vod.engine.spiderJar === false ? '<span class="bad">缺失</span>' : '<span class="ok">在</span>'}${m.vod.engine.jarsTotal ? ` · 站点 jar ${fmtNum(m.vod.engine.jarsOk)}/${fmtNum(m.vod.engine.jarsTotal)} 正常` : ''}</div>`
      : ''
  const vodBody = !m.vod.available
    ? '<tr><td colspan="6" class="empty">report/vod-probe.json 缺失，本轮无点播探测结果</td></tr>'
    : m.vod.dead.length === 0
      ? '<tr><td colspan="6" class="empty">没有死亡站点——全部站点三级探测通过</td></tr>'
      : m.vod.dead
          .map((s) => {
            const name = s.name && s.name !== s.key ? `${s.key} · ${s.name}` : s.key
            const stage = s.stage ? `<div class="dim" style="font-size:11.5px">卡在 ${esc(s.stage)}</div>` : ''
            return `<tr><td>${esc(name)}</td><td>${levelCell(s.search)}</td><td>${levelCell(s.detail)}</td><td>${levelCell(s.playerContent)}</td><td class="mono">${esc(s.host || '')}</td><td class="mono">${esc(s.reason || '')}${stage}</td></tr>`
          })
          .join('')

  const vodMore =
    m.vod.available && m.vod.deadTotal > m.vod.dead.length
      ? `<div class="dim" style="font-size:12px;padding:0 0 12px">共 ${fmtNum(m.vod.deadTotal)} 个死亡站点，这里只列前 ${m.vod.dead.length} 个；完整名单见 report/vod-probe.json。</div>`
      : ''

  // 抽样死亡频道
  const deadCh = m.live.deadChannels || []
  const deadChHtml = !m.live.probe.available
    ? ''
    : deadCh.length
      ? `<div class="panel"><h2>抽样死亡频道<span class="count">共 ${fmtNum(m.live.deadChannelTotal)} 条，列前 ${deadCh.length} 条</span></h2>
<table><thead><tr><th>上游</th><th>频道</th><th>线路 host</th><th>状态</th><th class="n">分辨率</th><th class="n">码率</th><th>原因</th></tr></thead><tbody>
${deadCh
  .map(
    (c) =>
      `<tr><td>${esc(c.upstream || '—')}</td><td>${esc(c.name)}</td><td class="mono">${esc(c.host || '')}</td><td>${c.dead ? '<span class="tag bad">死</span>' : esc(c.status)}</td><td class="n">${esc(c.resolution || '—')}</td><td class="n">${c.bitrate ? Math.round(c.bitrate) + 'k' : '—'}</td><td class="mono">${esc(c.error || '')}</td></tr>`,
  )
  .join('')}
</tbody></table></div>`
      : ''

  // 漂移面板
  let driftHtml
  if (!m.drift.available) {
    driftHtml = '<div class="panel"><h2>漂移监控</h2><div class="empty">report/drift.json 缺失，本轮未做上游可达性 / jar md5 检查</div></div>'
  } else {
    const sp = m.drift.spider
    const spStatus = sp.broken
      ? '<span class="tag bad">jar 不可达</span>'
      : sp.changed
        ? '<span class="tag warn">md5 已变化</span>'
        : sp.present === false
          ? '<span class="tag dim">本机无 config</span>'
          : '<span class="tag ok">未变</span>'
    const spRows = (m.drift.upstreams || [])
      .map((u) => {
        const mirrors = u.mirrors.length
          ? u.mirrors
              .map(
                (mm) =>
                  `<div class="${mm.ok ? 'ok' : 'bad'}">${mm.ok ? '✓' : '✗'} <span class="mono">${esc(hostOf(mm.url))}</span> ${mm.httpStatus ? `<span class="dim">${mm.httpStatus}</span>` : ''} ${mm.latencyMs !== null ? `<span class="dim">${Math.round(mm.latencyMs)}ms</span>` : ''} ${mm.error ? `<span class="dim">${esc(mm.error)}</span>` : ''}</div>`,
              )
              .join('')
          : '<span class="dim">无 mirrors</span>'
        return `<tr><td>${esc(u.name)}${u.enabled ? '' : ' <span class="tag dim">已停用</span>'}</td><td>${u.ok ? '<span class="tag ok">可达</span>' : '<span class="tag bad">不可达</span>'}</td><td class="n">${u.httpStatus ?? '—'}</td><td class="n">${u.latencyMs !== null ? Math.round(u.latencyMs) + 'ms' : '—'}</td><td class="mono">${esc(hostOf(u.mirrors[0]?.url || ''))}</td><td>${mirrors}</td></tr>`
      })
      .join('')
    driftHtml = `<div class="panel"><h2>漂移监控<span class="count">上游 URL 可达性（HEAD ${drift.timeoutSeconds ?? '—'}s 超时）+ spider jar md5</span></h2>
<table><thead><tr><th>上游</th><th>主 URL</th><th class="n">HTTP</th><th class="n">耗时</th><th>镜像</th><th>镜像结果</th></tr></thead><tbody>
${spRows || '<tr><td colspan="6" class="empty">没有上游漂移数据</td></tr>'}
</tbody></table>
<table><thead><tr><th>本机源包 jar（config.sites.json 顶层 spider）</th><th>状态</th><th>md5</th><th>上次 md5</th><th class="n">体积</th></tr></thead><tbody>
<tr><td><div class="mono">${esc(sp.host || '—')}${sp.file ? '/' + esc(sp.file) : ''}</div><div class="dim" style="font-size:11.5px">${esc(sp.configPath || '')}</div></td><td>${spStatus}</td><td class="mono">${esc(sp.md5 || '—')}${sp.declaredMd5 && sp.md5Mismatch ? '<div class="bad" style="font-size:11.5px">与 URL 声明 md5 不符</div>' : ''}</td><td class="mono">${esc(sp.previousMd5 || '—')}</td><td class="n">${sp.sizeBytes !== null && sp.sizeBytes !== undefined ? (sp.sizeBytes / 1024 / 1024).toFixed(2) + ' MB' : '—'}</td></tr>
</tbody></table>
${sp.note ? `<div class="dim" style="font-size:12px;padding:0 0 12px">${esc(sp.note)}</div>` : ''}</div>`
  }

  out.push('<!doctype html>')
  out.push('<html lang="zh-CN">')
  out.push('<head>')
  out.push('<meta charset="utf-8">')
  out.push('<meta name="viewport" content="width=device-width, initial-scale=1">')
  out.push(`<title>tv-sources 运维报告 · ${esc(m.generatedAtLocal)}</title>`)
  out.push(`<style>${CSS}</style>`)
  out.push('</head>')
  out.push('<body><div class="wrap">')
  out.push('<h1>tv-sources 运维报告</h1>')
  out.push(
    `<p class="sub">生成时间 <b>${esc(m.generatedAtLocal)}</b>（${esc(m.timezone)}）· 数据来源 <code>dist/fetch-summary.json</code> <code>report/live-probe.json</code> <code>report/vod-probe.json</code> <code>report/vod-security.json</code> <code>report/drift.json</code></p>`,
  )
  out.push(missingBanner)
  out.push(`<div class="cards">${cardHtml}</div>`)
  out.push(`<div class="panel"><h2>上游存活率<span class="count">按存活率降序</span></h2>
<table><thead><tr><th>上游</th><th>状态</th><th class="n">频道</th><th class="n">线路</th><th class="n">分组</th><th class="n">抽样</th><th class="n">存活</th><th>存活率</th><th>备注</th></tr></thead><tbody>
${upstreamRows}
</tbody></table></div>`)
  out.push(`<div class="panel"><h2>点播死亡名单<span class="count">${m.vod.available ? `死亡 ${fmtNum(m.vod.deadTotal)} / 共 ${fmtNum(m.vod.totals.total)}` : '数据缺失'}</span></h2>
${engineLine}
<table><thead><tr><th>站点</th><th>搜索</th><th>详情</th><th>播放</th><th>域名</th><th>原因</th></tr></thead><tbody>
${vodBody}
</tbody></table>${vodMore}</div>`)
  // 点播安全扫描面板：只列 suspect / blocked（pass 的不占版面）
  const flagged = m.vodSecurity.available ? m.vodSecurity.flagged : []
  const secHtml = !m.vodSecurity.available
    ? '<div class="panel"><h2>点播安全扫描</h2><div class="empty">report/vod-security.json 缺失，本轮未做防投毒扫描</div></div>'
    : `<div class="panel"><h2>点播安全扫描<span class="count">通过 ${fmtNum(m.vodSecurity.totals.pass)} / 共 ${fmtNum(m.vodSecurity.totals.total)} · 拦截 ${fmtNum(m.vodSecurity.totals.blocked)} · 存疑 ${fmtNum(m.vodSecurity.totals.suspect)}</span></h2>
${m.vodSecurity.jars.total ? `<div class="dim" style="font-size:12px;padding:0 0 10px">jar 完整性：${fmtNum(m.vodSecurity.jars.ok)}/${fmtNum(m.vodSecurity.jars.total)} 个下载检查通过（md5 基线钉扎）</div>` : ''}
<table><thead><tr><th>站点</th><th>结论</th><th>api 域名</th><th>jar 域名</th><th>原因</th></tr></thead><tbody>
${flagged.length
  ? flagged
      .map(
        (s) =>
          `<tr><td>${esc(s.name)}</td><td>${s.verdict === 'blocked' ? '<span class="tag bad">已拦截</span>' : '<span class="tag warn">存疑</span>'}</td><td class="mono">${esc(s.apiHost || '—')}</td><td class="mono">${esc(s.jarHost || '—')}</td><td class="mono">${esc(s.reasons.join('；') || '—')}</td></tr>`,
      )
      .join('')
  : '<tr><td colspan="5" class="empty">没有 suspect / blocked 站点</td></tr>'}
</tbody></table></div>`

  if (deadChHtml) out.push(deadChHtml)
  out.push(secHtml)
  out.push(driftHtml)
  out.push(
    `<footer>本页由 <code>scripts/report.mjs</code> 生成，单文件自包含（无外部 CSS/JS/字体）。<br>机器可读版本：<code>report/latest.json</code>（含 <code>health.upstreams[].aliveRate</code>，客户端回填源健康得分用）。<br>单位：存活率为抽样频道里 ffprobe 能出流的比例；点播三级 = search → detail → playerContent。</footer>`,
  )
  out.push('</div></body></html>')
  return out.join('\n')
}

// ---------------------------------------------------------------- main

async function main() {
  const [fetchIn, probeIn, vodIn, secIn, driftIn] = await Promise.all([
    readJsonSafe(INPUTS.fetch),
    readJsonSafe(INPUTS.liveProbe),
    readJsonSafe(INPUTS.vodProbe),
    readJsonSafe(INPUTS.vodSecurity),
    readJsonSafe(INPUTS.drift),
  ])

  const missing = []
  if (!fetchIn.present) missing.push(relOf(INPUTS.fetch))
  if (!probeIn.present) missing.push(relOf(INPUTS.liveProbe))
  if (!vodIn.present) missing.push(relOf(INPUTS.vodProbe))
  if (!secIn.present) missing.push(relOf(INPUTS.vodSecurity))
  if (!driftIn.present) missing.push(relOf(INPUTS.drift))

  for (const [label, io] of [
    ['fetch-summary', fetchIn],
    ['live-probe', probeIn],
    ['vod-probe', vodIn],
    ['drift', driftIn],
  ]) {
    if (!io.present && io.error) log(`${label} 读取失败：${io.error}`)
  }

  const fetch = fetchIn.present ? normalizeFetch(fetchIn.value) : null
  const probe = probeIn.present ? normalizeProbeLive(probeIn.value) : null
  const vod = vodIn.present ? normalizeVod(vodIn.value) : null
  const vodSecurity = secIn.present ? normalizeVodSecurity(secIn.value) : null
  const drift = driftIn.present ? summarizeDrift(driftIn.value) : null

  const model = buildModel({ fetch, probe, vod, vodSecurity, drift, missing })
  model.inputs.fetch.mtime = fetchIn.mtime
  model.inputs.liveProbe.mtime = probeIn.mtime
  model.inputs.vodProbe.mtime = vodIn.mtime

  await mkdir(path.dirname(OUT_JSON), { recursive: true })
  await mkdir(path.dirname(OUT_HTML), { recursive: true })
  await writeFile(OUT_JSON, JSON.stringify(model, null, 2) + '\n', 'utf8')
  await writeFile(OUT_HTML, renderHtml(model), 'utf8')

  log(`已写出 ${relOf(OUT_JSON)} 与 ${relOf(OUT_HTML)}`)
  log(
    `上游 ${model.live.upstreams.length} 条 · 点播死亡 ${model.vod.available ? model.vod.deadTotal : '缺数据'} · 缺少输入 ${missing.length ? missing.join(',') : '无'}`,
  )
  // 缺数据不是错误：cron 不应该因此整轮失败
  process.exit(0)
}

main().catch((e) => {
  console.error('[report] 未预期错误', e)
  process.exit(1)
})

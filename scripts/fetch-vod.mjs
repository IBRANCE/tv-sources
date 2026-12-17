/**
 * 点播源聚合管线：拉公开上游配置 → 解析（TVBox JSON / 多仓嵌套）→ 归一化 → 去重 → cache/vod/merged-sites.json。
 * 纯 node 内置模块，风格与 fetch.mjs 一致。
 *
 * 与直播链的区别：点播产物不直接进 dist/——先经 scripts/scan-vod.py 安全扫描，
 * 被拦截的站点剔除后才写 dist/config.all.json（可公开发 release）。
 *
 * 支持 3 种上游形态：
 *   1. 单仓直配    {"sites": [...], "spider": ..., "parses": ...}
 *   2. 多仓 urls   {"urls": [{"url": ..., "name": ...}, ...]}   （展开一层）
 *   3. 仓滩 storeHouse [{"sourceUrl": ..., "sourceName": ...}]  （展开一层）
 *
 * 站点字段只保留白名单里的（TV 端导入时也只认识这些），相对路径的 api/ext 按
 * 上游配置 URL 解析成绝对地址——TVBox 客户端本来就是这么解析的。
 *
 * 用法：node scripts/fetch-vod.mjs [--config upstreams.json]
 */

import { readFile, writeFile, mkdir } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(HERE, '..')
const TIMEOUT_MS = 15000
const MAX_SUB_DEPTH = 1 // 多仓只展开一层：仓滩下再套仓滩的先不管，报告里标 skipped
// TVBox 系上游对浏览器 UA 会回反爬页（饭太硬实测回公告图片），okhttp 是社区口径
const UA = 'okhttp/3.12.13'

// 站点字段白名单：TVBox 配置里站点表常有几十个杂字段（广告位、上游统计等），
// 聚合包只带 TV 端认识的，多的一律不带——这也是投毒面收窄的一部分
const SITE_FIELDS = [
  'name', 'type', 'api', 'searchable', 'quickSearch', 'filterable',
  'playerType', 'ext', 'jar', 'categories', 'header', 'timeout', 'doh',
]

function parseArgs(argv) {
  const out = {}
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i]
    if (!a.startsWith('--')) continue
    out[a.slice(2)] = argv[i + 1] && !argv[i + 1].startsWith('--') ? argv[i + 1] : true
  }
  return out
}

async function fetchText(url) {
  const ac = new AbortController()
  const timer = setTimeout(() => ac.abort(new Error('timeout')), TIMEOUT_MS)
  try {
    const res = await fetch(url, {
      signal: ac.signal,
      redirect: 'follow',
      headers: { 'User-Agent': UA, Accept: '*/*' },
    })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const text = await res.text()
    if (!text || !text.trim()) throw new Error('内容为空')
    return text
  } finally {
    clearTimeout(timer)
  }
}

// 单上游：url 失败依次试 mirrors，每个候选重试一次（与 fetch.mjs 同口径）
async function fetchUpstream(up) {
  const candidates = [up.url, ...(up.mirrors || [])].filter(Boolean)
  const attempts = []
  for (const url of candidates) {
    for (let i = 0; i < 2; i++) {
      try {
        const text = await fetchText(url)
        attempts.push({ url, ok: true })
        return { text, urlUsed: url, attempts }
      } catch (e) {
        attempts.push({ url, ok: false, error: String(e.cause?.message || e.message || e) })
      }
    }
  }
  return { text: null, urlUsed: null, attempts }
}

function parseJson(text) {
  // 上游常见把配置套一层 BOM/HTML 注释，先剥再 parse
  const t = text.replace(/^\uFEFF/, '').trim()
  try {
    return JSON.parse(t)
  } catch {
    // 社区配置大量带 // /* */ 注释与尾逗号（老刘备/ttkx/俊佬/刺桐等，实测踩过），容错剥掉再 parse
    return JSON.parse(stripJsonComments(t).replace(/,\s*([}\]])/g, '$1'))
  }
}

// 剥注释但保留字符串字面量内容（含转义与引号内的 "//"）
function stripJsonComments(text) {
  let out = ''
  let i = 0
  let inStr = false
  let strCh = ''
  const n = text.length
  while (i < n) {
    const c = text[i]
    if (inStr) {
      out += c
      if (c === '\\') {
        out += text[i + 1] ?? ''
        i += 2
        continue
      }
      if (c === strCh) inStr = false
      i++
      continue
    }
    if (c === '"' || c === "'") {
      inStr = true
      strCh = c
      out += c
      i++
      continue
    }
    if (c === '/' && text[i + 1] === '/') {
      while (i < n && text[i] !== '\n') i++
      continue
    }
    if (c === '/' && text[i + 1] === '*') {
      i += 2
      while (i < n && !(text[i] === '*' && text[i + 1] === '/')) i++
      i += 2
      continue
    }
    out += c
    i++
  }
  return out
}

// 相对 api/ext 依上游配置 URL 解析成绝对地址（TVBox 客户端同规则）；
// 非法 URL 原样保留——合法性由 scan-vod.py 判，这里不做裁决
function absolutize(v, baseUrl) {
  if (typeof v !== 'string' || !v.trim() || !baseUrl) return v
  const s = v.trim()
  if (/^(https?|clan|assets|proxy|tvbox|data|file):/i.test(s) || s.startsWith('./') || s.startsWith('../')) {
    if (s.startsWith('./') || s.startsWith('../')) {
      try {
        return new URL(s, baseUrl).toString()
      } catch {
        return v
      }
    }
    return v
  }
  // 形如 "xxx.json" 且能拼成合法绝对地址的当相对路径处理；
  // csp_XXX 这类 spider 类名不是路径（没有 /），绝不能拼——会变成 http://host/csp_XXX 假 URL
  if (!s.includes('://')) {
    if (!s.includes('/')) return v
    try {
    return new URL(s, baseUrl).toString()
    } catch {
      return v
    }
  }
  return v
}

function pickSites(raw, baseUrl) {
  // 返回 {sites: [...raw 站点], kind: 'direct'|'urls'|'storeHouse', subs: [子仓 URL]}
  if (!raw || typeof raw !== 'object') return { sites: [], kind: 'unknown', subs: [] }
  if (Array.isArray(raw.sites)) {
    return { kind: 'direct', sites: raw.sites, subs: [] }
  }
  const subs = []
  if (Array.isArray(raw.urls)) {
    for (const it of raw.urls) {
      if (it && typeof it.url === 'string' && it.url.trim()) subs.push(it.url.trim())
    }
    return { kind: 'urls', sites: [], subs }
  }
  if (Array.isArray(raw.storeHouse)) {
    for (const it of raw.storeHouse) {
      if (it && typeof it.sourceUrl === 'string' && it.sourceUrl.trim()) subs.push(it.sourceUrl.trim())
    }
    return { kind: 'storeHouse', sites: [], subs }
  }
  return { kind: 'unknown', sites: [], subs: [] }
}

function cleanSite(raw, baseUrl) {
  if (!raw || typeof raw !== 'object' || typeof raw.name !== 'string' || !raw.name.trim()) return null
  if (typeof raw.api !== 'string' || !raw.api.trim()) return null
  const site = {}
  for (const f of SITE_FIELDS) {
    if (raw[f] === undefined || raw[f] === null) continue
    if (f === 'api' || f === 'ext' || f === 'jar') {
      site[f] = absolutize(raw[f], baseUrl)
    } else {
      site[f] = raw[f]
    }
  }
  site.name = raw.name.trim()
  return site
}

async function main() {
  const args = parseArgs(process.argv.slice(2))
  const cfgPath = path.resolve(typeof args.config === 'string' ? args.config : path.join(ROOT, 'upstreams.json'))
  const cfg = JSON.parse(await readFile(cfgPath, 'utf8'))
  const vodCfg = cfg.vod || {}
  const ups = (vodCfg.upstreams || []).filter((u) => u && u.enabled && u.url)
  await mkdir(path.join(ROOT, 'cache', 'vod'), { recursive: true })

  // 跨上游去重：key = api（归一化后）——同一接口在多个上游重提是常态，
  // 保留首个出现的写法，attribution 记下所有来源
  const pool = new Map() // key -> site + attribution
  const upstreamStats = []

  async function collectFromUrl(url, upName, depth, seen) {
    if (seen.has(url)) return []
    seen.add(url)
    let raw
    try {
      raw = parseJson(await fetchText(url))
    } catch (e) {
      return [{ url, error: String(e.cause?.message || e.message || e), sites: 0 }]
    }
    const { kind, sites: rawSites, subs } = pickSites(raw, url)
    const collected = []
    if (kind === 'unknown') {
      collected.push({ url, error: '不是可识别的 TVBox 配置（缺 sites/urls/storeHouse）', sites: 0 })
      return collected
    }
    let n = 0
    for (const rs of rawSites) {
      const site = cleanSite(rs, url)
      if (!site) continue
      n++
      const key = `${site.type}|${String(site.api).trim()}`
      const existed = pool.get(key)
      if (existed) {
        if (!existed.sources.includes(upName)) existed.sources.push(upName)
      } else {
        pool.set(key, { ...site, sources: [upName] })
      }
    }
    collected.push({ url, error: null, kind, sites: n })
    if (subs.length) {
      if (depth >= MAX_SUB_DEPTH) {
        collected.push({ url, error: null, kind: `${kind}子仓超限(${subs.length}个，不再展开)`, sites: 0 })
      } else {
        for (const sub of subs) {
          collected.push(...(await collectFromUrl(sub, upName, depth + 1, seen)))
        }
      }
    }
    return collected
  }

  for (const up of ups) {
    const { text, urlUsed, attempts } = await fetchUpstream(up)
    const stat = {
      name: up.name,
      desc: up.desc || '',
      ok: false,
      urlUsed: null,
      sites: 0,
      error: null,
      attempts,
    }
    if (text) {
      stat.urlUsed = urlUsed
      // 上游名可能含 /（如 qist/OK影视），做缓存文件名必须消毒
      const safeName = up.name.replace(/[^\w.-]+/g, '_')
      await writeFile(path.join(ROOT, 'cache', 'vod', `upstream-${safeName}.json`), text, 'utf8')

      const seen = new Set()
      const parts = await collectFromUrl(urlUsed, up.name, 0, seen)
      stat.parts = parts
      stat.sites = parts.reduce((a, b) => a + (b.sites || 0), 0)
      const failed = parts.filter((p) => p.error)
      stat.ok = stat.sites > 0
      if (!stat.ok && failed.length) stat.error = failed[0].error
      if (failed.length) stat.partErrors = failed.map((f) => ({ url: f.url, error: f.error }))
    } else {
      const fail = attempts[attempts.length - 1]
      stat.error = fail ? fail.error : 'no candidate url'
    }
    upstreamStats.push(stat)
    console.log(`${stat.ok ? '✅' : '❌'} ${up.name}: ${stat.ok ? `${stat.sites} 站` : stat.error}`)
  }

  const merged = [...pool.values()]
  const outFile = path.join(ROOT, 'cache', 'vod', 'merged-sites.json')
  await writeFile(
    outFile,
    JSON.stringify(
      {
        generatedAt: new Date().toISOString(),
        upstreams: upstreamStats,
        siteCount: merged.length,
        sites: merged,
      },
      null,
      2,
    ) + '\n',
    'utf8',
  )
  console.log(`—— 聚合结果：${merged.length} 站（去重后）→ cache/vod/merged-sites.json`)
  if (!merged.length) {
    console.error('没有任何站点聚合进来——检查上游清单或网络')
    process.exit(1)
  }
}

main().catch((e) => {
  console.error('fetch-vod failed:', e)
  process.exit(1)
})

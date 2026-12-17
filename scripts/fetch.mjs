/**
 * 直播源聚合管线：拉上游 → 解析 → 归一化 → 去重 → dist/iptv.m3u。
 * 纯 node 内置模块。用法：node scripts/fetch.mjs
 *
 * 合并算法与客户端 liveMerge.ts 的两遍式一致：
 * 1) 全局线路池：归一化台名 → 线路集合（跨源共享，这是合并的目的）
 * 2) 分类结构：zh 分组内同 key 只建一行，分类归属取首个出现的源
 */

import { readFile, writeFile, mkdir } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  parsePlaylist,
  normChannelName,
  zhGroupName,
  normalizeGroupName,
} from '../lib/normalize.mjs'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const TIMEOUT_MS = 15000
const UA =
  'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'

// 内容校验：CDN 故障页/限流页有时也返回 200，非播放列表内容必须当作失败换 mirror
function looksLikePlaylist(text, format) {
  if (!text || !text.trim()) return false
  if (format === 'txt') return /#genre#/i.test(text)
  return /#EXTINF/i.test(text)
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
    return await res.text()
  } finally {
    clearTimeout(timer)
  }
}

// 单上游：url 失败依次试 mirrors，成功即返回 {text, urlUsed, attempts}
async function fetchUpstream(up) {
  const candidates = [up.url, ...(up.mirrors || [])].filter(Boolean)
  const attempts = []
  for (const url of candidates) {
    // GitHub raw / pages 偶发瞬时 TLS 断连（实测），每个候选重试一次再换下一个
    for (let i = 0; i < 2; i++) {
      try {
        const text = await fetchText(url)
        if (!looksLikePlaylist(text, up.format)) {
          throw new Error('内容不是播放列表（缺 EXTINF/#genre#）')
        }
        attempts.push({ url, ok: true })
        return { text, urlUsed: url, attempts }
      } catch (e) {
        attempts.push({ url, ok: false, error: String(e.cause?.message || e.message || e) })
      }
    }
  }
  return { text: null, urlUsed: null, attempts }
}

// 单上游内部：分类内同归一化名去重（urls 合并），并统计台数/分类数/线路数
function buildSourceTree(channels) {
  const groups = new Map() // rawGroup -> Map(key -> channel)
  const urls = new Set()
  for (const ch of channels) {
    for (const u of ch.urls) urls.add(u)
    const key = normChannelName(ch.name)
    let bucket = groups.get(ch.group)
    if (!bucket) {
      bucket = new Map()
      groups.set(ch.group, bucket)
    }
    const existed = bucket.get(key)
    if (existed) {
      for (const u of ch.urls) if (!existed.urls.includes(u)) existed.urls.push(u)
      // tvg-logo 取首个非空值：同一上游内同台不同行时 logo 可能只在某行有
      if (!existed.tvgLogo && ch.tvgLogo) existed.tvgLogo = ch.tvgLogo
      if (!existed.tvgName && ch.tvgName) existed.tvgName = ch.tvgName
    } else {
      bucket.set(key, { ...ch, urls: [...ch.urls], key })
    }
  }
  return { groups, urls }
}

async function main() {
  const cfg = JSON.parse(await readFile(path.join(ROOT, 'upstreams.json'), 'utf8'))
  const groupZh = cfg.groupZh || {}
  const liveUps = (cfg.live || []).filter((u) => u.enabled)
  await mkdir(path.join(ROOT, 'cache', 'live'), { recursive: true })
  await mkdir(path.join(ROOT, 'dist'), { recursive: true })

  const upstreamStats = []
  const sources = []

  for (const up of liveUps) {
    const { text, urlUsed, attempts } = await fetchUpstream(up)
    const ext = up.format === 'txt' ? 'txt' : 'm3u'
    const stat = {
      name: up.name,
      desc: up.desc,
      format: up.format,
      ok: false,
      urlUsed: null,
      channels: 0,
      groups: 0,
      urls: 0,
      error: null,
      attempts,
    }
    if (text) {
      await writeFile(path.join(ROOT, 'cache', 'live', `${up.name}.${ext}`), text, 'utf8')
      const channels = parsePlaylist(text, up.format)
      const tree = buildSourceTree(channels)
      stat.ok = true
      stat.urlUsed = urlUsed
      stat.channels = [...tree.groups.values()].reduce((n, m) => n + m.size, 0)
      stat.groups = tree.groups.size
      stat.urls = tree.urls.size
      sources.push({ up, tree })
    } else {
      const fail = attempts[attempts.length - 1]
      stat.error = fail ? fail.error : 'no candidate url'
    }
    upstreamStats.push(stat)
    console.log(
      `${stat.ok ? '✅' : '❌'} ${up.name}: ${stat.ok ? `${stat.channels} 台 / ${stat.groups} 分类 / ${stat.urls} 线路` : stat.error}`,
    )
  }

  // —— 跨源合并（两遍式）——
  const byGroup = new Map() // zhGroup -> Map(key -> {name, tvgName, tvgLogo})
  const pool = new Map() // key -> {name, urls: Map(url -> srcName), tvgName, tvgLogo}
  for (const { up, tree } of sources) {
    for (const [rawGroup, bucket] of tree.groups) {
      const zh = zhGroupName(normalizeGroupName(rawGroup), groupZh)
      let g = byGroup.get(zh)
      if (!g) {
        g = new Map()
        byGroup.set(zh, g)
      }
      for (const ch of bucket.values()) {
        const key = ch.key
        let p = pool.get(key)
        if (!p) {
          // 规范名取首次出现的写法：同台在所有分类里保持同一个名字
          p = { name: ch.name, urls: new Map(), tvgName: ch.tvgName, tvgLogo: ch.tvgLogo }
          pool.set(key, p)
        }
        if (!p.tvgName && ch.tvgName) p.tvgName = ch.tvgName
        if (!p.tvgLogo && ch.tvgLogo) p.tvgLogo = ch.tvgLogo
        for (const u of ch.urls) if (!p.urls.has(u)) p.urls.set(u, up.name)
        if (!g.has(key)) g.set(key, key)
      }
    }
  }

  const m3uLines = ['#EXTM3U']
  const groupDist = {}
  let totalUrls = 0
  for (const [zh, g] of byGroup) {
    for (const key of g.values()) {
      const p = pool.get(key)
      const urls = [...p.urls.keys()]
      if (!urls.length) continue
      totalUrls += urls.length
      groupDist[zh] = (groupDist[zh] || 0) + 1
      const attrs = [`tvg-id="${key}"`]
      if (p.tvgName) attrs.push(`tvg-name="${p.tvgName.replace(/"/g, '')}"`)
      if (p.tvgLogo) attrs.push(`tvg-logo="${p.tvgLogo.replace(/"/g, '')}"`)
      attrs.push(`group-title="${zh.replace(/"/g, '')}"`)
      m3uLines.push(`#EXTINF:-1 ${attrs.join(' ')},${p.name}`)
      m3uLines.push(urls.join(','))
    }
  }
  const totalChannels = Object.values(groupDist).reduce((a, b) => a + b, 0)
  await writeFile(path.join(ROOT, 'dist', 'iptv.m3u'), m3uLines.join('\n') + '\n', 'utf8')

  const summary = {
    generatedAt: new Date().toISOString(),
    upstreams: upstreamStats,
    merged: {
      channels: totalChannels,
      urls: totalUrls,
      groupCount: byGroup.size,
      groupDistribution: groupDist,
    },
  }
  await writeFile(
    path.join(ROOT, 'dist', 'fetch-summary.json'),
    JSON.stringify(summary, null, 2) + '\n',
    'utf8',
  )
  console.log(
    `—— 合并结果：${totalChannels} 台 / ${totalUrls} 线路 / ${byGroup.size} 分类 → dist/iptv.m3u`,
  )
  console.log(`—— 分类分布：${JSON.stringify(groupDist)}`)
}

main().catch((e) => {
  console.error('fetch failed:', e)
  process.exit(1)
})

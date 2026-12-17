/**
 * 直播源解析与归一化（纯 node 内置，无 npm 依赖）。
 *
 * 规则移植自客户端 liveMerge.ts（normChannelName/cleanChannelName/zhGroupName），
 * 保持「聚合端合并结果 = 客户端再合并时不产生二次去重」的一致性。
 * 聚合端比客户端多做一步：展示名在落盘前就清干净，下游拿到的是成品。
 */

/**
 * 归一化 key：跨源同名识别。
 * 刻意不去 4k/8k —— CCTV-4K 是独立频道，去掉会并进 CCTV；
 * 只去 hd/sd/fhd/uhd 与分辨率数字这类「同一台的清晰度版本」标记
 * （合并成多线路是合理的）。
 */
export function normChannelName(raw) {
  let s = String(raw || '').toLowerCase()
  // [Geo-blocked] / [Not 24/7] 这类「能不能播」的标记，不是台名
  s = s.replace(/\[[^\]]*\]/g, '')
  // (720p) / （高清）这类括号补充说明
  s = s.replace(/[（(][^）)]*[）)]/g, '')
  // 分辨率制式：1080p / 720p / 576i
  s = s.replace(/\d{3,4}[pi]/g, '')
  // 分隔符全去掉：CCTV-1 / CCTV 1 / cctv_1 是同一个台
  s = s.replace(/[\s\-_·.]/g, '')
  // 中文清晰度词
  s = s.replace(/(高清|超清|标清|蓝光)/g, '')
  // 结尾英文清晰度（分隔符已去掉，CCTV-1 HD → cctv1hd）
  s = s.replace(/(fhd|uhd|hd|sd)$/g, '')
  return s || String(raw || '').trim().toLowerCase()
}

// 展示名清理只动「噪音」，不动独立频道名：
// 括号噪音限定为含清晰度/分辨率字样（如 (720p)），避免误删「(重播)」这类有义标注
const QUALITY_PAREN = /[（(][^）)]*(?:\d{3,4}[pi]|高清|超清|标清|蓝光|fhd|uhd|hd|sd)[^）)]*[）)]/gi

/**
 * 展示名清理：去 [Geo-blocked] 噪音标记、去 1080p/高清 后缀修饰，
 * 空白归一。4k/8k 一律保留（CCTV-4K 是独立频道，实测踩过：删了会并台）。
 */
export function cleanChannelName(raw) {
  let s = String(raw || '')
    .replace(/\[[^\]]*\]/g, '')
    .replace(QUALITY_PAREN, '')
  // 独立 token 的清晰度修饰（CCTV-1 HD → CCTV-1）；\b 保证不伤 SDTV 这类台名
  s = s.replace(/\b\d{3,4}[pi]\b/gi, '')
  s = s.replace(/\b(?:fhd|uhd|hd|sd)\b/gi, '')
  s = s.replace(/(高清|超清|标清|蓝光)/g, '')
  return s.replace(/\s{2,}/g, ' ').trim()
}

/**
 * 分组中文化：groupZh 来自 upstreams.json（聚合端清单，与客户端内置表不同源）。
 * 未命中保留原文 —— 宁可显示英文也别塞进「其他」。
 */
export function zhGroupName(raw, groupZh = {}) {
  const k = String(raw || '').trim()
  if (!k) return '未分类'
  if (groupZh[k]) return groupZh[k]
  const lower = k.toLowerCase()
  if (groupZh[lower]) return groupZh[lower]
  return k
}

// 上游分组装饰符：Guovin 用「📺央视频道」、iptv-org 用「Education;Kids」复合分类。
// 先剥前缀 emoji/标点、复合分类取首段，跨源同类目才能落到同一个分组里
// （实测：不剥会多出十几个只差一个 emoji 的分组）。
// \p{M}：实测踩过 —— emoji 由基字符+U+FE0F 组成，FE0F 是 Mark 类，
// 不剥会留下「️广东频道」这种看不见的开头字符，跨源分组又对不上
const GROUP_DECOR = /^[\s\p{Extended_Pictographic}\p{Punctuation}\p{Symbol}\p{M}]+/u

export function normalizeGroupName(raw) {
  const first = String(raw || '')
    .split(';')
    .map((s) => s.trim())
    .find(Boolean)
  return (first || '').replace(GROUP_DECOR, '').trim()
}

/**
 * url 行拆分：CatVod m3u 惯例允许多线路用英文逗号拼在一行；
 * 但 url 本身也可能含逗号，所以只有「所有分段都带协议头」才按逗号拆，
 * 否则整行当作一条 url，避免把带参 url 拆碎。
 */
export function splitUrls(line) {
  const parts = String(line || '')
    .replace(/，/g, ',')
    .split(',')
    .map((t) => t.trim())
    .filter(Boolean)
  if (!parts.length) return []
  const withScheme = parts.filter((t) => /^[a-z][a-z0-9+.-]*:\/\//i.test(t))
  if (withScheme.length === parts.length) return parts
  if (withScheme.length) return withScheme
  return [parts.join(',')]
}

// EXTINF 属性值可含逗号（group-title="News, HD"），先找引号外的第一个逗号再切标题
function splitExtinf(line) {
  const attrs = {}
  let inQuote = false
  let commaAt = -1
  for (let i = 0; i < line.length; i++) {
    const ch = line[i]
    if (ch === '"') inQuote = !inQuote
    else if (ch === ',' && !inQuote) { commaAt = i; break }
  }
  const head = commaAt >= 0 ? line.slice(0, commaAt) : line
  const title = commaAt >= 0 ? line.slice(commaAt + 1).trim() : ''
  for (const m of head.matchAll(/([\w-]+)="([^"]*)"/g)) attrs[m[1]] = m[2]
  return { attrs, title }
}

/**
 * 解析 m3u：EXTINF 属性 tvg-name/tvg-logo/group-title + 标题；
 * EXTINF 之后连续的非注释行都属于该台（一条或多条 url）。
 */
// 元数据分组不是频道：与客户端 isMetadataGroup() 同口径，整组丢弃
// （实测 collect-tv-txt 把「更新时间」当分组带进了 8 个"台"）
// 上游会在关键词前后塞 emoji（Guovin 实测「🕘️更新时间」），只能包含匹配不能锚定
const METADATA_GROUP = /更新时间|更新日期|更新说明|关于本源|本源介绍|源介绍/i

function isMetadataGroup(group) {
  return METADATA_GROUP.test(String(group || '').trim())
}

export function parseM3u(text) {
  const channels = []
  let pending = null
  for (const rawLine of String(text || '').split(/\r?\n/)) {
    const line = rawLine.trim()
    if (!line) continue
    if (/^#EXTINF/i.test(line)) {
      if (pending) channels.push(pending)
      const { attrs, title } = splitExtinf(line)
      pending = {
        name: cleanChannelName(title),
        urls: [],
        group: String(attrs['group-title'] || '').trim(),
        tvgName: String(attrs['tvg-name'] || '').trim(),
        tvgLogo: String(attrs['tvg-logo'] || '').trim(),
      }
      continue
    }
    if (line.startsWith('#')) continue
    if (!pending) continue
    pending.urls.push(...splitUrls(line))
  }
  if (pending) channels.push(pending)
  return channels.filter((c) => c.name && c.urls.length && !isMetadataGroup(c.group))
}

/**
 * 解析 txt（分组名,#genre# / 台名,url）。
 * 全角逗号先归一 —— 部分中文社区源混用两种逗号，url 里不会出现全角逗号，安全。
 */
export function parseTxt(text) {
  const channels = []
  let group = ''
  for (const rawLine of String(text || '').split(/\r?\n/)) {
    const line = rawLine.trim().replace(/，/g, ',')
    if (!line || line.startsWith('#')) continue
    const commaAt = line.indexOf(',')
    if (commaAt < 0) continue
    const left = line.slice(0, commaAt).trim()
    const right = line.slice(commaAt + 1).trim()
    if (!left) continue
    if (/^#\s*genre\s*#$/i.test(right)) {
      group = left
      continue
    }
    const urls = splitUrls(right)
    if (!urls.length) continue
    channels.push({
      name: cleanChannelName(left),
      urls,
      group,
      tvgName: '',
      tvgLogo: '',
    })
  }
  return channels.filter((c) => c.name && !isMetadataGroup(c.group))
}

/** 按文件格式分派解析器 */
export function parsePlaylist(text, format) {
  return format === 'txt' ? parseTxt(text) : parseM3u(text)
}

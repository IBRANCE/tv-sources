# docs/integration.md —— TV 端接入 tv-sources 产物

本文只写「怎么接」与「怎么判对错」。产物怎么生成见 [README.md](../README.md)；TV 端口径见 meow 仓库 `site/docs/guide/source-pack.md` 与 `site/docs/dev/live.md`。

## 一、产物速查

| 产物 | 内容 | TV 端入口 |
|---|---|---|
| `dist/iptv.m3u` | 上游直播源聚合去重后的单文件列表（m3u，线路逗号合并） | 设置页「直播源」填 Release latest 地址 |
| `dist/config.all.json` | 点播公开聚合包（公开上游聚合 + scan-vod.py 安全扫描过滤后的 sites 表），随 Release 发布 | 设置「搜索与源 → 换源 → 配置地址」填 Release latest 地址 |
| `cache/vod/config.all.json` | 本机私有源包（pack-vod.py 打包，只在本机） | 「配置地址」填局域网地址 |
| `report/latest.json` / `latest.html` | 最近一轮探测汇总（源级 + 抽样频道级 + 点播三级 + 安全扫描 + 漂移） | 人工看 `latest.html`；`latest.json` 供回填 |
| `report/vod-security.json` | 点播防投毒扫描报告（域名级 blocked/suspect 明细 + jar md5） | 人工看；发布前把关 |
| `report/live-probe.json` / `vod-probe.json` / `drift.json` | 各步骤原始探测结果 | `latest.json` 的输入 |
| `dist/fetch-summary.json` | 抓取阶段各上游结果（频道数 / 分组数 / 实际命中的 URL） | `latest.json` 的输入 |

## 二、TV 端消费方式

### 2.1 直播源：`dist/iptv.m3u`

入口：TV 设置页「直播源」，把下面的地址填进去（判据：界面只接受 **http(s)** 开头，见 `LiveView.vue` 的添加校验；`file://` 会被前端拒掉，后端 `/api/live/playlist` 也是用 `HttpURLConnection` 拉的，本地文件同样不通）。三种接法：

| 方式 | 地址 | 适用 | 判据 |
|---|---|---|---|
| 本机静态服务 | `http://127.0.0.1:8808/iptv.m3u`（在 `dist/` 目录起 `python3 -m http.server 8808`） | 本机 TV 桌面版 | TV 能打开该地址即通；机器重启后服务要还在 |
| 局域网自建静态服务 / NAS | `http://<内网IP>:<端口>/iptv.m3u`（nginx / caddy / 网盘同步目录 + 静态服务） | 局域网内多台 TV | 手机或另一台机器 curl 该地址返回 `#EXTM3U` 开头 |
| GitHub Pages | `https://<user>.github.io/<repo>/iptv.m3u` | 任意网络 | 同上；Pages 有 CDN 缓存，想立即拿新版在地址后加 `?t=<时间戳>`（meow `source-pack.md` 同款做法） |

填完后判据：直播页能看到频道、分组与合并线路（线路 label 形如「线路 3 · <源名>」）；`lastSourceUrl` / 源得分正常累积。

### 2.2 点播源包：`dist/config.all.json`（公开聚合 + Release）

- **产出链**：`upstreams.json` 的 `vod.upstreams`（公开 TVBox 风格上游）→ `fetch-vod.mjs` 聚合去重 → `scan-vod.py` 防投毒扫描（blocked 站点剔除）→ `dist/config.all.json` → 随 Release 发布。
- **TV 端接法**（无需改客户端）：
  1. 设置 →「搜索与源」→「换源」：「配置地址」填 Release 固定地址：
     `https://github.com/IBRANCE/tv-sources/releases/latest/download/config.all.json`
     → 点「读取」看预览（站点数 / 冲突）→ 选「切换（替换）」或「并入（追加）」→ 确认导入。完整步骤与自检见 meow `site/docs/guide/source-pack.md`。
  2. 判据：导入卡下方「源 jar 状态」显示下载与 `Dex2Jvm` 转换结果；设置 →「连接」的站点数与源包一致；搜索一个常见片名能出结果。
- **本机私有包**（`cache/vod/config.all.json`）照旧走局域网地址导入，不入库、不发 release。
- **投毒防线**：发布包只含 scheme 合法（http/https）、域名不在黑名单、jar md5 通过钉扎校验的站点；`report/vod-security.json` 与 `latest.html` 的「点播安全扫描」面板可逐站核对 blocked/suspect 原因。

## 三、探测报告元数据：`report/latest.json`

### 3.1 结构

| 字段 | 类型 | 说明 |
|---|---|---|
| `generatedAt` / `generatedAtLocal` / `timezone` | string | 生成时间（UTC / 本地 / 时区名） |
| `missing` | string[] | 缺失的输入产物；某一步失败时报告仍会生成，缺的写在这里 |
| `inputs` | object | `{ fetch, liveProbe, vodProbe, vodSecurity, drift }`，各含 `{ path, present }`（fetch/liveProbe/vodProbe 另有 mtime） |
| `live.fetch` | object | `{ available, generatedAt, upstreams[], totals{ upstreams, channels, mergedChannels, mergedUrls, groups } }` |
| `live.probe` | object | `{ available, generatedAt, mode, upstreams[{ name, probed, alive, aliveRate, dead, note }], totals{ upstreams, probed, alive, aliveRate }, deadChannels[], deadChannelTotal }` |
| `live.upstreams[]` | object[] | 抓取+探测合并视图：`{ name, channels, urls, groups, fetchOk, probed, alive, aliveRate, note }` |
| `live.totals` | object | `{ upstreams, channels, mergedChannels, groups, probed, alive, aliveRate }` |
| `live.deadChannels[]` | object[] | 探测失败频道：`{ upstream, name, host, status, dead, resolution, codec, bitrate, error }`（只到域名级，不含完整 URL） |
| `vod` | object | `{ available, generatedAt, mode:"three-level", totals{ total, alive, dead, searchOk, detailOk, playerOk, aliveRate }, engine{ version, sites, configuredSites, spiderJar, jarsTotal, jarsOk }, dead[], deadTotal }` |
| `vodSecurity` | object | `{ available, generatedAt, totals{ total, pass, suspect, blocked }, flagged[{ name, apiHost, jarHost, verdict, reasons[] }], jars{ total, ok } }`——防投毒扫描摘要，只列 suspect/blocked |
| `drift` | object | `{ available, generatedAt, upstreams[], spider{ present, configPath, host, file, md5, previousMd5, declaredMd5, changed, broken, md5Mismatch, note, checkedAt }, summary{ urls, ok, broken, changed, spiderChanged, spiderBroken } }` |
| **`health`** | object | **回填专用**：`{ updatedAt, source:"report/latest.json", upstreams[{ name, aliveRate, channels, probed, alive }] }`，按 aliveRate 降序 |

判据：`live.probe` 的 `aliveRate` 是每上游抽样值（`probe-live.py` 默认每上游抽 60 条，`--limit 0` 为全量；`daily.sh` 未传 `--limit`，即默认抽样档），引用存活率时注明「抽样」，别当全量结论。

### 3.2 建议回填：直播源排序的 aliveRate 先验

**得分存哪**：TV 端源级得分在 `LiveView.vue` 的 `meow.live.srcScore`（localStorage），条目 `{ ok, fail, at }`，得分 `ok*2 - fail`，7 天过期；频道级灰显在 `stores/liveHealth.ts` 的 `meow.live.health.v1`（播放期实测，TTL 24h，**不需要回填**）。

**插在哪一步**：`orderedLives()` 的排序是两段链路——

1. 本地有成功记录（`haveOk`）：直接按 `srcScoreOf` 排，先验**不介入**（本地实测永远压过仓库先验）。
2. 本地无记录（冷启动）：现走「上次用的 → 内置每日更新（名称含「公共直播源」或 URL 含 `guovin.github.io`）→ 其余」。**先验插在这一段最前面**：读 `latest.json` 的 `health.upstreams[]`，按 `name` 匹配配置里的直播源名称，把 `aliveRate` 折算成种子得分写进 `srcScore`（如 `ok = round(aliveRate*20)`、`fail = 20 - ok`、`at = generatedAt` 的毫秒值），让第 1 段的得分排序直接生效；`latest.json` 也拿不到（离线 / 未托管）时才退回现有链路。

**判据（防踩坑）**：

- 键是**源名称**（`config.lives` 的 `name`），必须与 `upstreams.json` 的 `name`（`vbskycn` / `Guovin` / `iptv-org` / `collect-tv-txt`）一致，或至少能被 `isBuiltinSource()` 识别；对不上名的先验条目是死数据，排序会忽略它。
- 只做冷启动种子：只写本地不存在的 key，绝不覆盖运行期真实 `ok/fail`；同一 `at`（`generatedAt`）只注入一次，避免每轮打开都重置。
- 种子值要与 `aliveRate` 保序：`aliveRate` 高 → 得分高，即可。

## 四、每日更新

cron 示例（每天 07:30 一轮 fetch → fetch-vod → scan-vod → probe-live → probe-vod → pack-vod → drift → report → publish → release）：

```cron
30 7 * * * cd ~/WorkSpace/github/tv-sources && bash scripts/daily.sh
```

- **日志**：`cache/daily-logs/<YYYY-MM-DD>.log`（`cache/` 已 gitignore；cron 里没人看 stdout，复盘只靠这个文件）。
- **失败判据**：任一步骤非 0 时脚本退出码为 1，但后续步骤照跑；`report/latest.json` 的 `missing` 数组会列出缺的输入。步骤名 `fetch / fetch-vod / scan-vod / probe-live / probe-vod / pack-vod / drift / report / publish / release`，可用 `--only` / `--skip` 过滤、`--dry-run` 预演。`scan-vod` 退出码 4 = blocked 过半（上游疑似整体投毒），照常走完但汇总记账。
- 点播探测跑独立 data-dir 的 headless apiserver 实例，不碰正在运行的桌面 TV。
- 产物入库（`dist/`、`report/`）后 push 即发布；`release.sh` 在产物哈希相对当日 release 有变化时发日期 tag。

## 五、发布渠道（Release + Pages）

### 5.1 Release（主渠道，TV 端引用）

`release.sh` 发日期 tag（`vYYYY.MM.DD`），资产：

| 放 | 不放 |
|---|---|
| `dist/iptv.m3u` | 本机私有源包（`cache/vod/config.all.json`） |
| `dist/config.all.json`（公开聚合包，scan-vod 过滤后） | 任何 `config.sites.json`、token、解密产物 |
| `report/latest.json`、`latest.html` | 任何 jar 文件本体（jar 只在报告里留 md5 与域名） |

TV 端固定引用 `https://github.com/IBRANCE/tv-sources/releases/latest/download/<文件名>`，latest 永远指向最近一次发布。

### 5.2 Pages（可选，报告与人审）

`dist/iptv.m3u` 与 `report/` 入库 push 后即发布到 Pages；`vod-security.json` 同样入库，发布前人工把关 blocked 名单。

红线（与 README 一致）：**本机真实源包 / 站点配置 / 任何 token 绝不进 Release、Pages 与公开库**；公开聚合包（`dist/config.all.json`）是唯一放行的点播产物，且必须过 scan-vod.py。报告只写站点名、URL 域名级摘要与健康结论；`live.deadChannels` 已按域名级脱敏，引用时不要另行补全 URL。

判据：push 前用 `git status` 确认暂存区没有 `config.sites.json`；`.gitignore` 已挡本机私有配置、`*.jar`、`*.dex`，但**不要用 `git add -f` 绕过**。
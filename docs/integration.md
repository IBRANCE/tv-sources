# docs/integration.md —— TV 端接入 tv-sources 产物

本文只写「怎么接」与「怎么判对错」。产物怎么生成见 [README.md](../README.md)；TV 端口径见 meow 仓库 `site/docs/guide/source-pack.md` 与 `site/docs/dev/live.md`。

## 一、产物速查

| 产物 | 内容 | TV 端入口 |
|---|---|---|
| `dist/iptv.m3u` | 5 条上游直播源聚合去重后的单文件列表（m3u，线路逗号合并） | 设置页「直播源」 |
| `dist/config.all.json` | 点播源包（sites 表 + `spider`） | 设置「搜索与源 → 换源 → 配置地址」 |
| `report/latest.json` / `latest.html` | 最近一轮探测汇总（源级 + 抽样频道级 + 点播三级 + 漂移） | 人工看 `latest.html`；`latest.json` 供回填 |
| `report/live-probe.json` / `vod-probe.json` / `drift.json` | 各步骤原始探测结果 | `latest.json` 的输入 |
| `dist/fetch-summary.json` | 抓取阶段各上游结果（频道数 / 分组数 / 实际命中的 URL） | `latest.json` 的输入 |

> 当前管线**尚未产出** `dist/config.all.json`（见 §三）；`report/latest.json` 的 `missing` 数组会如实记录缺哪个输入。

## 二、TV 端消费方式

### 2.1 直播源：`dist/iptv.m3u`

入口：TV 设置页「直播源」，把下面的地址填进去（判据：界面只接受 **http(s)** 开头，见 `LiveView.vue` 的添加校验；`file://` 会被前端拒掉，后端 `/api/live/playlist` 也是用 `HttpURLConnection` 拉的，本地文件同样不通）。三种接法：

| 方式 | 地址 | 适用 | 判据 |
|---|---|---|---|
| 本机静态服务 | `http://127.0.0.1:8808/iptv.m3u`（在 `dist/` 目录起 `python3 -m http.server 8808`） | 本机 TV 桌面版 | TV 能打开该地址即通；机器重启后服务要还在 |
| 局域网自建静态服务 / NAS | `http://<内网IP>:<端口>/iptv.m3u`（nginx / caddy / 网盘同步目录 + 静态服务） | 局域网内多台 TV | 手机或另一台机器 curl 该地址返回 `#EXTM3U` 开头 |
| GitHub Pages | `https://<user>.github.io/<repo>/iptv.m3u` | 任意网络 | 同上；Pages 有 CDN 缓存，想立即拿新版在地址后加 `?t=<时间戳>`（meow `source-pack.md` 同款做法） |

填完后判据：直播页能看到频道、分组与合并线路（线路 label 形如「线路 3 · <源名>」）；`lastSourceUrl` / 源得分正常累积。

### 2.2 点播源包：`dist/config.all.json`（当前未产出）

- **现状**：`upstreams.json` 的 `vod.mode = "local-config"`——点播探测目标就是**本机 TV 已导入的源包**（`~/.local/share/com.meow.tv/data/config.sites.json`），`report/vod-probe.json` 只记录这批站点的三级探测结论（search → detail → playerContent），不产出可分发的源包。
- **将来产出时的接法**（管线补上 `dist/config.all.json` 后，无需改客户端）：
  1. 把 `config.all.json` 放到 http(s) 可达地址（同 §2.1 三种方式）。
  2. TV 设置 →「搜索与源」→「换源」：填「配置地址」→ 点「读取」看预览（站点数 / 冲突）→ 选「切换（替换）」或「并入（追加）」→ 确认导入。完整步骤与自检见 meow `site/docs/guide/source-pack.md`。
  3. 判据：导入卡下方「源 jar 状态」显示下载与 `Dex2Jvm` 转换结果；设置 →「连接」的站点数与源包一致；搜索一个常见片名能出结果。
  4. 管线侧配套：`drift.py` 目前盯本机 config 的 `spider` 字段 md5；源包进 `dist/` 后应把监控对象换成 `dist/config.all.json` 的 `spider` jar，md5 变化在 `report/drift.json` 标红。

## 三、探测报告元数据：`report/latest.json`

### 3.1 结构

| 字段 | 类型 | 说明 |
|---|---|---|
| `generatedAt` / `generatedAtLocal` / `timezone` | string | 生成时间（UTC / 本地 / 时区名） |
| `missing` | string[] | 缺失的输入产物；某一步失败时报告仍会生成，缺的写在这里 |
| `inputs` | object | `{ fetch, liveProbe, vodProbe, drift }`，各含 `{ path, present, mtime }` |
| `live.fetch` | object | `{ available, generatedAt, upstreams[], totals{ upstreams, channels, mergedChannels, mergedUrls, groups } }` |
| `live.probe` | object | `{ available, generatedAt, mode, upstreams[{ name, probed, alive, aliveRate, dead, note }], totals{ upstreams, probed, alive, aliveRate }, deadChannels[], deadChannelTotal }` |
| `live.upstreams[]` | object[] | 抓取+探测合并视图：`{ name, channels, urls, groups, fetchOk, probed, alive, aliveRate, note }` |
| `live.totals` | object | `{ upstreams, channels, mergedChannels, groups, probed, alive, aliveRate }` |
| `live.deadChannels[]` | object[] | 探测失败频道：`{ upstream, name, host, status, dead, resolution, codec, bitrate, error }`（只到域名级，不含完整 URL） |
| `vod` | object | `{ available, generatedAt, mode:"three-level", totals{ total, alive, dead, searchOk, detailOk, playerOk, aliveRate }, engine{ version, sites, configuredSites, spiderJar, jarsTotal, jarsOk }, dead[], deadTotal }` |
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

cron 示例（每天 07:30 一轮 fetch → probe-live → probe-vod → drift → report）：

```cron
30 7 * * * cd ~/WorkSpace/github/tv-sources && bash scripts/daily.sh
```

- **日志**：`cache/daily-logs/<YYYY-MM-DD>.log`（`cache/` 已 gitignore；cron 里没人看 stdout，复盘只靠这个文件）。
- **失败判据**：任一步骤非 0 时脚本退出码为 1，但后续步骤照跑；`report/latest.json` 的 `missing` 数组会列出缺的输入。步骤名 `fetch / probe-live / probe-vod / drift / report`，可用 `--only` / `--skip` 过滤、`--dry-run` 预演。
- 点播探测跑独立 data-dir 的 headless apiserver 实例，不碰正在运行的桌面 TV。
- 产物入库（`dist/`、`report/`）后 push 即发布到 Pages；提交节奏由维护者控制。

## 五、GitHub Pages 托管

建议单独开 `gh-pages`（或用 Pages 默认分支配置）只放这几样：

| 放 | 不放 |
|---|---|
| `dist/iptv.m3u` | `dist/config.all.json`（若将来产出：含 spider jar 地址与 token） |
| `report/latest.json`、`latest.html`、`live-probe.json`、`vod-probe.json`、`drift.json` | 任何 `config.sites.json`、`*.jar` / `*.dex`、解密产物、token |
| `dist/fetch-summary.json` | `cache/`（本机源包缓存与探测缓存） |

红线（与 README 一致）：**真实源包 / 站点配置 / jar / 任何 token 绝不进 Pages 与公开库**。报告本身只写站点名、URL 域名级摘要与健康结论，可以公开；`live.deadChannels` 已按域名级脱敏，引用时不要另行补全 URL。

判据：push 前用 `git status` 确认暂存区只有上表左列；`.gitignore` 已挡 `config.sites.json`、`*.jar`、`*.dex`，但**不要用 `git add -f` 绕过**。
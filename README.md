# tv-sources

TV（meow）的源维护仓：上游聚合 + 存活探测 + 防投毒扫描 + 产出可直接导入客户端的产物，发布到 GitHub Release。

## 产物

| 文件 | 是什么 | 在 TV 里怎么用 |
|---|---|---|
| `dist/iptv.m3u` | 全部上游直播源聚合去重后的单文件播放列表 | 设置页「直播源」填 Release 固定地址（见下） |
| `dist/config.all.json` | 点播公开聚合包（公开上游聚合 + 安全扫描 + **当天三级探测全通**过滤后的 sites 表） | 设置页「配置地址」填 Release 固定地址 |
| `dist/config.pool.json` | 本机池产物：只含 `sources/local-*.json` 两份池子的站——可播站按三级探测过滤，`csp_` 站按 jar 可达/md5 保留（`_pack.probe.jarOnly` 记数），带 `spider/parses/rules…` 顶层表 | 设置页「配置地址」填 Release 固定地址（自带 jar 与解析表，只有本机能用） |
| `cache/vod/config.all.json` | 点播源包（本机真实配置打包，**只在本机，不入库**） | 设置页「配置地址」填局域网地址导入 |
| `report/latest.json` / `latest.html` | 最近一轮探测报告（源级 + 抽样频道级） | 人工看；存活率元数据回填客户端 |
| `report/vod-security.json` | 点播防投毒扫描报告（域名级，blocked/suspect 明细） | 人工看；发布前把关 |

## Release 与 TV 导入

产物有变化时自动发日期 tag（`vYYYY.MM.DD`），TV 端固定引用 latest 地址，源每日自动更新、客户端零改动：

```text
https://github.com/IBRANCE/tv-sources/releases/latest/download/iptv.m3u
https://github.com/IBRANCE/tv-sources/releases/latest/download/config.all.json
https://github.com/IBRANCE/tv-sources/releases/latest/download/config.pool.json
```

## 结构

```
upstreams.json      上游清单（直播社区源 + 点播公开上游 + 安全扫描配置，失效的条目 enabled:false）
sources/local-pool.json 本机池兜底副本（634 条直连/drpy/pyrt 源；已剔隐私源与本机地址；daily 链当普通上游探测）
sources/local-jar-pool.json 本机池 csp_ 部分（257 条需要 jar 的站 + 顶层 spider/parses/rules/hosts/doh 表）
scripts/fetch.mjs   拉直播上游 → 解析（m3u/txt 双格式）→ 归一化 → 去重 → dist/iptv.m3u
scripts/fetch-vod.mjs   拉点播公开上游（TVBox JSON/多仓）→ 归一化 → 去重 → cache/vod/merged-sites.json
scripts/scan-vod.py     点播防投毒扫描（scheme/域名黑名单/jar md5 钉扎）→ dist/config.all.json + report/vod-security.json
scripts/probe-vod.py    点播源真探测（headless apiserver：search → detail → playerContent）；--config 可探公开聚合包
scripts/filter-vod.py   发布前按三级探测结果过滤：只发「今天探测可播」的站；覆盖率/全通率过低触发保护闸保留全量包
scripts/pool-pack.py    生成本机池产物 dist/config.pool.json（可播站 + jarOnly 的 csp_ 站 + 顶层表）
scripts/probe-live.py   直播存活性探测（ffprobe）
scripts/probe-vod.py    点播源真探测（headless apiserver：search → detail → playerContent）
scripts/drift.py        上游漂移监控（jar md5 / 上游 URL 可达性）
scripts/report.mjs      汇总探测结果 → report/latest.json + latest.html
scripts/release.sh      产物有变化时发 GitHub Release（日期 tag，latest 地址固定）
scripts/daily.sh        本地 cron 入口：fetch → scan → probe → pack-vod → report → publish → release
scripts/pack-vod.py     本机点播配置打包成可导入的 config.all.json（cache/vod/，不入库）
lib/normalize.mjs       台名归一化 + 分组中文化（与客户端 liveMerge.ts 同规则）
report/                 探测报告（入库）
cache/                  抓取与探测缓存（不入库）
```

## 红线

- **可公开**：点播公开上游聚合包（`dist/config.all.json`，来源本身是公开仓/公开站，且经过 scan-vod.py 安全扫描）、脱敏报告（只写站点名、URL 域名级摘要与健康结论）。
- **不可公开**：本机 TV 数据目录的真实源包 / 站点配置 / 任何 token（`cache/`、本机 config 一律 gitignore）——红线只放宽了「公开上游聚合包」，本机私有配置照旧不出仓。
- 本机池只进「去 jar + 去隐私 + 去本机地址」的公开子集（`sources/local-pool.json`，634 条）：需要 jar 的 `csp_` 类 257 条与 `privacy.json` 名单里的源一律不入仓。
- 点播探测跑自己的 headless 后端实例（独立 data-dir），不碰正在运行的桌面实例。
- 上游投毒防线：release 前强制过 scan-vod.py（scheme 白名单、域名黑名单、jar md5 基线钉扎、声明 md5 校验），blocked 站点直接不进发布包；blocked 过半判上游整体投毒，整轮标红。

## 自动化（GitHub 全自动）

| 链 | 跑在哪 | 步骤 | 触发 |
|---|---|---|---|
| 全链 | GitHub Actions（`.github/workflows/daily.yml`） | fetch → fetch-vod → scan-vod → probe-vod-public（三级真探测，headless Java 宿主 + drpy/pyrt sidecar）→ filter-vod → probe-live（全量）→ drift → report → 提交产物 → release | 每日 UTC 23:30（北京 07:30）+ 手动 dispatch |
| 本机链（可选备用） | 本机（`scripts/daily.sh`） | 同上，另含本机私有包 probe-vod / pack-vod | 本地 cron，建议 `30 7 * * *` |

全链跑在 CI 上需要 `secrets.TV_TOKEN`（对私有仓 IBRANCE/TV 只读的 PAT）：三级真探测的 Java 宿主（`server/host/dev-serve.sh`，缺 classes 自动 javac）与 drpy/pyrt 引擎 sidecar 都从 TV 仓检出。没有该 secret 时 workflow 自动退化为直播链 only（config.all.json 那轮不产出不发布）。

filter-vod 有保护闸：探测样本 <50 条或探内全通率 <20%（网络劣化）时保留全量包不发过滤版。Release 产物哈希一致时自动跳过（防重复空发布）。

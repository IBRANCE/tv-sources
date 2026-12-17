# tv-sources

TV（meow）的源维护仓：上游聚合 + 存活探测 + 产出可直接导入客户端的两份产物。

## 产物

| 文件 | 是什么 | 在 TV 里怎么用 |
|---|---|---|
| `dist/iptv.m3u` | 全部上游直播源聚合去重后的单文件播放列表 | 设置页「直播源」填它的 http(s) 地址 |
| `dist/config.all.json` | 点播源包（sites 表 + spider 字段） | 设置页「配置地址」导入 |
| `report/latest.json` / `latest.html` | 最近一轮探测报告（源级 + 抽样频道级） | 人工看；存活率元数据回填客户端 |

## 结构

```
upstreams.json      上游清单（直播 5 条社区源；点播读本机源包）
scripts/fetch.mjs   拉上游 → 解析（m3u/txt 双格式）→ 归一化 → 去重 → dist/iptv.m3u
scripts/probe-live.py   直播存活性探测（ffprobe）
scripts/probe-vod.py    点播源真探测（headless apiserver：search → detail → playerContent）
scripts/drift.py        上游漂移监控（jar md5 / 上游 URL 可达性）
scripts/report.mjs      汇总探测结果 → report/latest.json + latest.html
scripts/daily.sh        本地 cron 入口：fetch → probe → report → 提交
lib/normalize.mjs       台名归一化 + 分组中文化（与客户端 liveMerge.ts 同规则）
report/                 探测报告（入库）
cache/                  抓取与探测缓存（不入库）
```

## 红线

- 真实源包 / 站点配置 / jar / 任何 token **不入库**（`cache/`、本机 config 一律 gitignore）。
- 报告只写站点名、URL 域名级摘要与健康结论，不写完整站点配置。
- 点播探测跑自己的 headless 后端实例（独立 data-dir），不碰正在运行的桌面实例。

## 更新节奏

本地 cron 每日一跑 `scripts/daily.sh`；上游漂移（md5 变化、上游全红）在报告里标红提醒换上游。

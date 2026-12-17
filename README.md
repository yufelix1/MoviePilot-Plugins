# MoviePilot-Plugins

MoviePilot 第三方插件仓库，支持 MoviePilot V3（`plugins.v3/`）与 V2（`plugins.v2/`）。

```text
https://github.com/yufelix1/MoviePilot-Plugins
```

## 插件合集

| 插件 | 功能 | MoviePilot 版本 |
| --- | --- | --- |
| [CMS115 自动整理](#cms115-自动整理) | 基于 CMS 同步事件，自动识别并整理 115 网盘。 | V3: `>=3.0.0` / V2: `>=2.12.0,<3` |
| [AB115助手](#ab115助手) | 基于 AutoBangumi 的 organized-records 插件，联动 MoviePilot 自动化管理 115 网盘。 | V3: `>=3.0.0` / V2: `>=2.12.0,<3` |

## CMS115 自动整理

插件 ID：`CMS115Organizer`，V3 源码位于 [`plugins.v3/cms115organizer`](./plugins.v3/cms115organizer)（V2 历史版本位于 [`plugins.v2/cms115organizer`](./plugins.v2/cms115organizer)）。

按 Cron 调度周期读取 CMS 数据库中上一调度窗口内的事件，将待整理目录中的文件或目录交给 MoviePilot 整理。媒体识别、目标目录、整理方式、重命名及元数据刮削均复用 MoviePilot 的配置。

## AB115助手

插件 ID：`AB115Helper`，V3 源码位于 [`plugins.v3/ab115helper`](./plugins.v3/ab115helper)（V2 历史版本位于 [`plugins.v2/ab115helper`](./plugins.v2/ab115helper)）。

基于 AutoBangumi 的 `organized-records` 插件数据库，定时读取待处理整理记录，按配置的路径映射将本地番剧文件上传至 115 网盘指定目录（保留相对子目录结构），上传成功后自动回写记录状态。

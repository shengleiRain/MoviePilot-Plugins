# 免识别下载（MoviePilot V2）

MoviePilot 的人工下载接口只受理能识别成电影或电视剧的资源。本插件提供一套
独立 API：按**资源类型**搜索 M-Team，并**不经媒体识别、不经整理**把下载直接
提交到该类型的目录。适合 PrivateFilm 这类自己扫描入库的调用方。

插件由「M-Team 成人区番号搜索」（`MTeamAdultSearch` 1.4.0）改名并泛化而来。
成人类型的搜索与提交行为与原插件一致。

## 资源类型

| `type` | 名称 | 搜索范围（M-Team） | 下载目录 |
| --- | --- | --- | --- |
| `av`（缺省） | 成人 | 成人区全部（`mode=adult`） | 成人下载目录 |
| `music` | 音乐 | 普通区 · 无损音乐（分类 `434`） | 音乐下载目录 |
| `other` | 其他 | 普通区全部分类 | 其他下载目录 |

- 分类 ID 取自 M-Team 的 `torrent/categoryList`。「Music」大类下只有无损音乐
  （`434`）和演唱/MV（`406`）两个子类；演唱会和 MV 是视频，归「其他」。
- 成人类型沿用番号归一化与女优别名扩展；音乐、其他类型的关键词按原样
  发给 M-Team，不做任何改写。

## 前置条件

在 MoviePilot 中先配置一个 M-Team 站点，并在该站点配置 API Access Token。
插件从 MoviePilot 的 `mTorrent` 站点配置读取 API Key，不在插件配置页重复
保存密钥。

## 安装到 MoviePilot V2

本项目是插件源码仓库，不是需要单独启动的服务。

### 本地插件仓测试

1. 将仓库目录映射到 MoviePilot V2 容器内，例如：
   `D:\projects\flutter\private-film\MoviePilot-Plugins` →
   `/config/local-plugins/MoviePilot-Plugins`。
2. 在 MoviePilot 环境中设置：
   `PLUGIN_LOCAL_REPO_PATHS=/config/local-plugins/MoviePilot-Plugins`。
3. 开发时可设置 `PLUGIN_AUTO_RELOAD=true`，或者重启 MoviePilot。
4. 在插件管理中刷新并安装/启用 `DirectDownload`。

MoviePilot 原生运行在 Windows 时，`PLUGIN_LOCAL_REPO_PATHS` 直接填写仓库
绝对路径即可。

### 远程插件市场安装

将本仓库地址加入 MoviePilot 的 `PLUGIN_MARKET`：

```text
https://github.com/shengleiRain/MoviePilot-Plugins
```

刷新插件市场，再安装 `免识别下载`。V2 使用 `package.v2.json` 和
`plugins.v2/directdownload/`。

## 插件设置页

1. 打开 `免识别下载` 的设置，打开 `启用插件`。
2. 先在 MoviePilot 的下载目录设置里为需要的类型配好目录。插件只接受
   MoviePilot 已配置的下载根目录及其子目录。
3. 在 `成人下载目录` / `音乐下载目录` / `其他下载目录` 中各选一个目录；
   留空表示该类型使用 MoviePilot 默认目录。
4. **不要为这些目录开启 MoviePilot 的整理监控。** 资源不经识别，MoviePilot
   无法整理它们；下载完成后由调用方（如 PrivateFilm 的媒体源）扫描入库。
5. 按需开关 `提交成功后推送通知`，保存设置。

`支持的站点` 只显示当前已适配的站点（目前为馒头/M-Team），可多选，留空表示
使用全部已适配站点。

目录值使用 MoviePilot 的路径语义，例如：

```text
/downloads/music
rclone:/moviepilot/music
```

插件使用 MoviePilot 的目录 allowlist 校验保存路径，不接受未配置的任意路径。
插件详情页展示状态、绑定站点、各类型目录与最近提交记录；某类型的目录配置
失效时详情页会单独提示。

## 从旧插件迁移

- 旧插件的配置不会自动迁移：安装本插件后重新选择目录，再停用并卸载
  `M-Team 成人区番号搜索`。
- 调用方把接口路径从 `/api/v1/plugin/MTeamAdultSearch/...` 改为
  `/api/v1/plugin/DirectDownload/...`。`/search` 不带 `type` 时的请求与
  响应与旧插件一致。

## API

```text
POST /api/v1/plugin/DirectDownload/search
POST /api/v1/plugin/DirectDownload/submit
GET  /api/v1/plugin/DirectDownload/types
GET  /api/v1/plugin/DirectDownload/sites
GET  /api/v1/plugin/DirectDownload/paths
GET  /api/v1/plugin/DirectDownload/history
```

所有接口在插件停用时都返回 409 `plugin_disabled`。

`/search` 请求体：

```json
{"keyword":"周杰伦","type":"music","page":1,"page_size":100,
 "max_pages":1,"sort":"site","free_only":false}
```

- `type`：资源类型，缺省 `av`；未知取值返回 400 `invalid_type`
- `max_pages`（1–5）：一次请求聚合多页并按资源 ID 去重
- `sort`：`site` / `seeders` / `size` / `time` / `free_first`
- `free_only`：只返回免费（下载系数为 0）的资源，候选含 `is_free` 标识
- `site_ids`：可选，把这次搜索限定在插件已启用站点的一个子集里；包含未启用的
  站点 ID 时返回 400 `invalid_site_selection`
- 响应的 `total`：结果全部取回时，是去重并过滤后的准确条数；只取回一部分时，
  单个上游查询仍给出站点的匹配总数，而 `free_only` 或别名扩展出多个查询时
  为 `null`（重叠部分无法得知，不再把各查询的总数相加）
- 相同关键词与类型的结果短时缓存 120 秒，对站点请求保持最小间隔

响应带 `type` 与 `is_av_number`（仅成人类型的番号关键词为真）。搜索响应只
包含安全候选字段；原始 M-Team 行数据保存在插件进程内的短期搜索会话中。

`/types` 返回每个类型的名称、搜索范围标签、当前生效的下载目录，以及目录
配置无效时的原因（`save_path_error`）和是否使用默认目录（`uses_default_path`）。

`/history` 按时间倒序返回最近 50 次提交的 `time` / `type` / `keyword` /
`title` / `download_id` / `save_path`；插件详情页只展示其中最近 5 条。

`/submit` 用 `/search` 返回的 `search_id` / `id` 提交，下载进入**搜索时所用
类型**的目录。插件在 MoviePilot 进程内生成 `genDlToken` 凭据下载 URL 并通过
宿主下载链创建任务，成功后记录提交历史并可推送通知。

错误响应使用标准 HTTP 状态码，detail 格式 `[错误码] 说明`：

| 状态码 | 错误码 | 含义 |
| --- | --- | --- |
| 400 | `invalid_keyword` / `invalid_type` / `invalid_sort` / `invalid_api_url` / `invalid_save_path` / `site_not_configured` / `invalid_site_selection` | 请求参数或宿主配置问题 |
| 404 | `candidate_not_found` | 候选不存在或已被提交 |
| 409 | `plugin_disabled` | 插件未启用 |
| 410 | `session_expired` | 搜索会话过期，需重新搜索 |
| 422 | `download_rejected` | MoviePilot 明确未创建下载任务 |
| 502 | `upstream_error` / `download_unknown` | 站点失败，或下载结果未知（请到下载器确认） |

## 正常搜索隔离

插件不实现 `get_module()`，不修改 `IndexerModule`、`SearchChain` 或
`MTorrentSpider`。MoviePilot 自带的 `/search/media` 和 `/search/title` 仍由
宿主原逻辑处理。

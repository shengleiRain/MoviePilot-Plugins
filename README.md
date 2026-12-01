# MoviePilot Plugins（PrivateFilm 私有插件市场）

本仓库是与 [jxxghp/MoviePilot-Plugins](https://github.com/jxxghp/MoviePilot-Plugins)
结构对齐的第三方插件市场仓库，供 MoviePilot 通过 `PLUGIN_MARKET` 安装。
仓库内有两个插件：

- **`DirectDownload`（免识别下载）**：同时提供 **MoviePilot V2（`1.1.0`）**
  与 **MoviePilot V3（`2.1.0`）** 两个实现。插件通过独立的 API 按资源类型
  （成人 / 音乐 / 其他）搜索 M-Team，并**不经媒体识别**把下载直接提交到该
  类型的目录；不修改 MoviePilot 内置的正常电影/电视剧搜索。它由
  `MTeamAdultSearch`（M-Team 成人区番号搜索）改名泛化而来，成人类型的行为
  与原插件一致。详见 [plugins.v2/directdownload/README.md](plugins.v2/directdownload/README.md)。
- **`P123Sync`（123云盘同步）**：本地目录单向同步到 123 云盘，供 PrivateFilm
  的获取进度查询同步状态。详见 [plugins.v2/p123sync/README.md](plugins.v2/p123sync/README.md)。

## 仓库结构

```text
package.v2.json                 # V2 市场索引（DirectDownload、P123Sync）
package.v3.json                 # V3 市场索引（DirectDownload，>=3.0.0）
plugins.v2/directdownload/      # 免识别下载 · V2 实现
plugins.v3/directdownload/      # 免识别下载 · V3 实现（SDK 导入，行为与 V2 一致）
plugins.v2/p123sync/            # 123云盘同步 · V2 实现（含 Vue 前端）
frontend.v2/p123sync/           # P123Sync 的 Vue 前端源码
icons/Moviepilot_A.png          # 插件图标（取自官方仓库）
tests/                          # V2/V3 契约测试、宿主桩端点测试、两版实现一致性守护
.github/scripts/                # 版本门禁与前端发布物检查脚本
```

免识别下载的两个实现按官方市场规则各自自包含（市场按整目录下发），共享的
纯逻辑 `contracts.py`（资源类型与搜索范围、番号归一化、M-Team 请求体、
genDlToken 凭据封装）在两个目录中各存一份，由
`tests/test_contracts_parity.py` 守护字节级一致。两份 `__init__.py` 只允许在
模块文档字符串、宿主导入、版本号和通知枚举名四处不同，由
`tests/test_plugin_parity.py` 守护，因此在一版里修的问题不会漏掉另一版。

MoviePilot 安装时会按宿主版本自动选择：V2 宿主读 `package.v2.json` +
`plugins.v2/`；V3 宿主读 `package.v3.json` + `plugins.v3/`。V3 版本号按
官方规则相对 V2 版本做大版本跃迁（`1.1.0` → `2.1.0`）。

## 安装

### 远程插件市场（推荐）

将本仓库地址加入 MoviePilot 的 `PLUGIN_MARKET`（逗号分隔可多市场共存）：

```text
https://github.com/shengleiRain/MoviePilot-Plugins
```

刷新插件市场后安装 `免识别下载`。

### 本地插件仓（开发）

1. 将仓库目录映射到 MoviePilot 容器内，例如：
   `D:\projects\flutter\private-film\MoviePilot-Plugins` →
   `/config/local-plugins/MoviePilot-Plugins`。
2. 设置 `PLUGIN_LOCAL_REPO_PATHS=/config/local-plugins/MoviePilot-Plugins`。
3. 开发时可设置 `PLUGIN_AUTO_RELOAD=true`，或者重启 MoviePilot。
4. 在插件管理中刷新并安装/启用 `DirectDownload`。

MoviePilot 原生运行在 Windows 时，`PLUGIN_LOCAL_REPO_PATHS` 直接填写仓库
绝对路径即可。

## 免识别下载：配置与使用

1. 先在 MoviePilot 中配置 M-Team 站点，包含 API Access Token 和
   `mTorrent` 解析器。插件设置页的“支持的站点”只显示已适配站点；当前为
   馒头/M-Team，可多选，留空表示全部已适配站点。
2. 在 MoviePilot 的下载目录设置里为需要的资源类型配好目录，然后在插件
   设置页为 `成人下载目录` / `音乐下载目录` / `其他下载目录` 各选一个；
   选择器只会列出 MoviePilot 已配置的下载根目录，留空表示使用默认目录。
3. **不要为这些目录开启 MoviePilot 的整理监控。** 资源不经识别，下载完成后
   由 PrivateFilm 的媒体源扫描入库。
4. 在插件管理中启用 `免识别下载`。
5. 可选配置：支持的站点、M-Team API 地址（默认官方地址）、请求超时、
   `提交成功后推送通知` 开关（通过 MoviePilot 消息渠道推送）。

无效或未配置的目录会在提交时被拒绝，插件详情页也会按类型提示，并展示最近
提交记录。插件不会重复保存 M-Team API Key，一切凭据留在 MoviePilot 侧。

从旧的 `M-Team 成人区番号搜索` 迁移：安装本插件并重新选择目录后，停用并
卸载旧插件；调用方把接口路径改为 `/api/v1/plugin/DirectDownload/...`。

## 插件 API

插件不实现 `get_module()`，不修改宿主的 `IndexerModule`、`SearchChain` 或
M-Team 爬虫；只暴露独立接口（`apikey` 鉴权，返回裸业务模型，V2/V3 路径与
契约一致）：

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

- `type`：资源类型 `av`（缺省）/ `music` / `other`，决定搜索范围与提交时的
  下载目录；未知取值返回 400 `invalid_type`
- `keyword`：成人类型兼容标准番号（自动归一化）和自由关键词（响应中
  `is_av_number` 区分）；音乐、其他类型按原样搜索
- `max_pages`（1–5）：一次请求聚合多页并按资源 ID 去重
- `sort`：`site`（站点原始顺序）/ `seeders` / `size` / `time` / `free_first`
  （免费优先，其余保持站点顺序）
- `free_only`：只返回免费（下载系数为 0）的资源，候选含 `is_free` 标识
- `site_ids`：可选，把这次搜索限定在插件已启用站点的一个子集里
- `total`：结果全部取回时是去重并过滤后的准确条数；只取回一部分时，单个上游
  查询仍给出站点的匹配总数，`free_only` 或别名扩展出多个查询时为 `null`
- 相同关键词与类型的结果短时缓存 120 秒，对站点请求保持最小间隔，避免频繁触发

`/types` 返回每个类型的名称、搜索范围、当前生效的下载目录与配置问题；
`/history` 按时间倒序返回最近 50 次提交。

`/submit` 用 `/search` 返回的 `search_id` / `id` 提交，插件在 MoviePilot
进程内生成 `genDlToken` 凭据下载 URL 并通过宿主下载链创建任务，下载进入
搜索时所用类型的目录；成功后记录提交历史并可推送通知。

错误响应使用标准 HTTP 状态码，格式为 `[错误码] 说明`：

| 状态码 | 错误码 | 含义 |
| --- | --- | --- |
| 400 | `invalid_keyword` / `invalid_type` / `invalid_sort` / `invalid_api_url` / `invalid_save_path` / `site_not_configured` / `invalid_site_selection` | 请求参数或宿主配置问题 |
| 404 | `candidate_not_found` | 候选不存在或已被提交 |
| 409 | `plugin_disabled` | 插件未启用 |
| 410 | `session_expired` | 搜索会话过期，需重新搜索 |
| 422 | `download_rejected` | MoviePilot 明确未创建下载任务 |
| 502 | `upstream_error` / `download_unknown` | 站点失败，或下载结果未知（请到下载器确认） |

## PrivateFilm 集成约定

PrivateFilm 调用 `/search` 获取候选，只保存返回的不透明 `search_id` / `id`，
提交时回传给 `/submit`。M-Team API Key 与下载凭据绝不下发给 Flutter 端。

## 验证

本地（无需 MoviePilot 宿主）：

```bash
python -m compileall -q plugins.v2 plugins.v3
python -m pytest tests/ -q
python .github/scripts/check_plugin_versions.py package.v2.json package.v3.json
```

P123Sync 前端（`frontend.v2/p123sync`）：`npm ci && npm test && npm run build`，然后在仓库根目录运行
`python .github/scripts/check_p123sync_frontend_bundle.py frontend.v2/p123sync/dist/assets`，
确认已提交的 bundle 与当前源码的构建一致（CI 会做同样的检查；JavaScript 文件逐字节相同，
或仅压缩器分配的局部变量名不同也算一致）。

`tests/v2/p123sync/test_p123client_contract.py` 对照真实安装的 `p123client` 检查插件调用的
方法签名；本机没装这个库时该文件会被跳过，CI 会按 `requirements.txt` 里固定的版本安装后再跑。

真机冒烟（V2 与 V3 各一次）：安装启用插件后，在 `/docs` 调 `/search` 与
`/submit` 走通「搜索 → 候选提交 → 下载任务创建」链路；V3 首次加载时观察
日志无 `[兼容导入]` 旧路径告警。

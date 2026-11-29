# 免识别下载（MoviePilot V3）

这是 `DirectDownload` 的 MoviePilot V3 版本，与 `plugins.v2/directdownload` 的
V2 版本功能一致：按资源类型搜索 M-Team，并**不经媒体识别、不经整理**把下载
直接提交到该类型的目录。资源类型、设置页、接口与错误码见
[V2 版说明](../../plugins.v2/directdownload/README.md)。

V3 版本按官方 `V3_Plugin_Adaptation.md` 要求使用 SDK 命名空间
（`app.sdk.media` / `app.sdk.network` / `app.application.directory`），
插件 API 路径与 V2 版完全相同。插件由「M-Team 成人区番号搜索」改名而来，
成人类型的行为与原插件一致。

## 安装到 MoviePilot V3

将本仓库地址加入 MoviePilot 的 `PLUGIN_MARKET`：

```text
https://github.com/shengleiRain/MoviePilot-Plugins
```

V3 宿主会优先读取 `package.v3.json` 并安装 `plugins.v3/directdownload/`；
V2 宿主读取 `package.v2.json`。本地插件仓测试的方式与 V2 版相同，在插件
管理中安装/启用 `DirectDownload`。

## 设置要点

1. 先在 MoviePilot 的下载目录设置里为需要的类型配好目录。
2. 在 `成人下载目录` / `音乐下载目录` / `其他下载目录` 中各选一个目录；
   留空表示使用 MoviePilot 默认目录。
3. **不要为这些目录开启 MoviePilot 的整理监控**：资源不经识别，下载完成后由
   调用方扫描入库。

## API

```text
POST /api/v1/plugin/DirectDownload/search
POST /api/v1/plugin/DirectDownload/submit
GET  /api/v1/plugin/DirectDownload/types
GET  /api/v1/plugin/DirectDownload/sites
GET  /api/v1/plugin/DirectDownload/paths
```

V3 下插件路由返回裸业务模型（宿主不额外包装顶层字段），与 V2 版对调用方
的线上契约一致。错误响应为标准 HTTP 状态码，detail 格式 `[错误码] 说明`。

## 正常搜索隔离

插件不实现 `get_module()`，不修改宿主的索引器模块或搜索链。MoviePilot
自带的搜索仍由宿主原逻辑处理。

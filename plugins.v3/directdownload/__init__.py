"""MoviePilot V3 plugin for downloads that skip media recognition.

MoviePilot's manual download route only accepts a resource it can recognize as
a movie or TV show. The plugin owns a separate API that searches M-Team for a
given resource type (adult, music, other) and submits the download straight
into the directory configured for that type, without recognition or
organizing. It never overrides the global indexer module, so MoviePilot's
normal M-Team movie/TV search stays unchanged.

This V3 copy mirrors ``plugins.v2/directdownload``. The two files may only
differ in this docstring, the host imports (``app.sdk.media`` /
``app.sdk.network`` / ``app.application.directory``), ``plugin_version`` and
the notification enum name; ``tests/test_plugin_parity.py`` guards that, so a
fix made in one copy is never forgotten in the other.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field

from app.application.directory import DirectoryHelper, validate_download_save_path
from app.chain.download import DownloadChain
from app.plugins import _PluginBase
from app.sdk.media import Context, MediaInfo, MetaInfo, TorrentInfo
from app.sdk.network import RequestUtils, SitesHelper
from app.schemas.types import MediaType, MessageType
from .contracts import (
    DEFAULT_API_BASE_URL,
    DEFAULT_RESOURCE_TYPE,
    RESOURCE_TYPES,
    build_credential_enclosure,
    build_search_payload,
    expand_search_keywords,
    normalize_free_keyword,
    normalize_search_keyword,
    resource_type_key,
    resource_type_name,
    resource_type_spec,
    save_path_config_key,
)


DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 100
MAX_PAGE = 500
MAX_PAGES_PER_REQUEST = 5
SESSION_TTL_SECONDS = 15 * 60
MAX_SESSIONS = 40
SEARCH_CACHE_TTL_SECONDS = 120
SEARCH_CACHE_MAX_ENTRIES = 20
MIN_REQUEST_INTERVAL_SECONDS = 1.0
HISTORY_KEY = "submission_history"
HISTORY_LIMIT = 50
HISTORY_PAGE_SIZE = 5
SORT_OPTIONS = ("site", "seeders", "size", "time", "free_first")
# Download-history `source` marker of this plugin, also used as username.
PLUGIN_SOURCE = "DirectDownload"
# Add a dedicated adapter marker here when another provider's request/download
# contract is implemented. Never broaden this list without a matching adapter.
SUPPORTED_SITE_MARKERS = ("m-team", "mteam", "馒头")


class PluginApiError(Exception):
    """Plugin API failure mapped to a stable HTTP status and error code."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class SearchRequest(BaseModel):
    """Search input exposed by the plugin API."""

    keyword: str = Field(..., min_length=1, max_length=100)
    # 资源类型：决定搜索范围，以及提交时使用哪个类型的下载目录。缺省为
    # 成人，未带 type 的旧调用方行为不变。
    type: str = Field(default=DEFAULT_RESOURCE_TYPE, max_length=20)
    page: int = Field(default=1, ge=1, le=MAX_PAGE)
    page_size: int = Field(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE)
    max_pages: int = Field(default=1, ge=1, le=MAX_PAGES_PER_REQUEST)
    sort: str = Field(default="site")
    free_only: bool = Field(default=False)
    # PrivateFilm may narrow the plugin's configured supported-site set for one search.
    site_ids: Optional[List[int]] = None


class SearchCandidate(BaseModel):
    """Safe projection returned to the caller; no M-Team download URL."""

    id: str
    title: str
    site_name: str
    size_bytes: Optional[int] = None
    seeders: Optional[int] = None
    peers: Optional[int] = None
    published_at: Optional[str] = None
    category: Optional[str] = None
    labels: List[str] = Field(default_factory=list)
    download_factor: Optional[float] = None
    upload_factor: Optional[float] = None
    detail_url: Optional[str] = None
    is_free: bool = False


class SupportedSite(BaseModel):
    """Safe site projection exposed to the host UI."""

    id: int
    name: str
    domain: Optional[str] = None
    pri: Optional[int] = None


class SearchResponse(BaseModel):
    """Search result envelope for PrivateFilm and other clients."""

    search_id: str
    keyword: str
    type: str = DEFAULT_RESOURCE_TYPE
    page: int
    page_size: int
    total: Optional[int] = None
    items: List[SearchCandidate]
    is_av_number: bool = False


class SubmitRequest(BaseModel):
    """Opaque candidate reference used for a download submission."""

    search_id: str = Field(..., min_length=16, max_length=64)
    candidate_id: str = Field(..., min_length=16, max_length=64)


class SubmitResponse(BaseModel):
    """Download submission result."""

    submitted: bool
    download_id: Optional[str] = None
    save_path: Optional[str] = None
    title: Optional[str] = None


class PathResponse(BaseModel):
    """A MoviePilot-configured download path."""

    name: str
    save_path: str
    media_type: Optional[str] = None
    media_category: Optional[str] = None


class TypeResponse(BaseModel):
    """A resource type together with its configured download directory."""

    key: str
    name: str
    search_label: str
    save_path: Optional[str] = None
    # Why the configured directory is unusable; submit would reject it.
    save_path_error: Optional[str] = None
    # No directory chosen for this type: downloads go to MoviePilot's default.
    uses_default_path: bool = False


class HistoryRecord(BaseModel):
    """One stored submission, as listed on the plugin detail page."""

    time: Optional[str] = None
    type: Optional[str] = None
    keyword: Optional[str] = None
    title: Optional[str] = None
    download_id: Optional[str] = None
    save_path: Optional[str] = None


@dataclass
class _StoredCandidate:
    """Raw row of one candidate; its session holds the site context."""

    raw: Dict[str, Any]
    site_id: int
    keyword: str
    # Carried per candidate so submit resolves the directory of the type the
    # search was made for, whatever the plugin config looked like since.
    resource_type: str


@dataclass
class _FetchedRow:
    """A provider row paired with a site id; credentials stay out of cache."""

    raw: Dict[str, Any]
    site_id: int


@dataclass
class _SearchSession:
    """Short-lived in-memory search session."""

    created_at: float
    keyword: str
    candidates: Dict[str, _StoredCandidate]
    resource_type: str
    # One copy of each searched site's context, credentials included, taken
    # at search time; the session's candidates refer to it by site id.
    sites: Dict[int, Dict[str, Any]] = field(default_factory=dict)


class DirectDownload(_PluginBase):
    """Search M-Team per resource type and download without recognition."""

    plugin_name = "免识别下载"
    plugin_desc = (
        "搜索 M-Team 指定类型的资源并跳过媒体识别直接提交 MoviePilot 下载；"
        "成人、音乐、其他三类资源可分别设置下载目录。"
    )
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "2.1.0"
    plugin_author = "PrivateFilm"
    author_url = "https://github.com/shengleirain"
    plugin_config_prefix = "directdownload_"
    plugin_order = 80
    auth_level = 2

    _enabled = False
    _config: Dict[str, Any] = {}
    _notify = True
    _sessions: Dict[str, _SearchSession] = {}
    _search_cache: Dict[str, Dict[str, Any]] = {}
    _last_upstream_at = 0.0
    _lock = threading.RLock()
    # resource type key -> why its configured download path is unusable
    _save_path_errors: Dict[str, str] = {}

    def init_plugin(self, config: dict = None):
        """Load repeatable plugin configuration and clear stale sessions."""

        self._config = dict(config or {})
        self._enabled = bool(self._config.get("enabled", False))
        self._notify = bool(self._config.get("notify", True))
        self._save_path_errors = {}
        for spec in RESOURCE_TYPES:
            type_key = spec["key"]
            if not self._string(self._config.get(save_path_config_key(type_key))):
                continue
            try:
                self._save_path(type_key)
            except Exception as error:
                self._save_path_errors[type_key] = self._message_of(error)
        with self._lock:
            self._sessions.clear()
            self._search_cache.clear()

    def get_state(self) -> bool:
        """Return whether the plugin is enabled."""

        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """This plugin is driven by API calls from PrivateFilm."""

        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """Expose search, submit, type, site, path and history endpoints."""

        return [
            {
                "path": "/search",
                "endpoint": self.search,
                "methods": ["POST"],
                "auth": "apikey",
                "summary": "按资源类型搜索 M-Team 资源",
                "response_model": SearchResponse,
            },
            {
                "path": "/submit",
                "endpoint": self.submit,
                "methods": ["POST"],
                "auth": "apikey",
                "summary": "不经识别提交资源到 MoviePilot",
                "response_model": SubmitResponse,
            },
            {
                "path": "/types",
                "endpoint": self.types,
                "methods": ["GET"],
                "auth": "apikey",
                "summary": "查询支持的资源类型及下载目录",
                "response_model": List[TypeResponse],
            },
            {
                "path": "/sites",
                "endpoint": self.sites,
                "methods": ["GET"],
                "auth": "apikey",
                "summary": "查询插件支持的站点",
                "response_model": List[SupportedSite],
            },
            {
                "path": "/paths",
                "endpoint": self.paths,
                "methods": ["GET"],
                "auth": "apikey",
                "summary": "查询 MoviePilot 下载路径",
                "response_model": List[PathResponse],
            },
            {
                "path": "/history",
                "endpoint": self.history,
                "methods": ["GET"],
                "auth": "apikey",
                "summary": "查询最近的提交记录",
                "response_model": List[HistoryRecord],
            },
        ]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """Render the configuration form on a responsive grid."""

        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "notify",
                                            "label": "提交成功后推送通知",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "timeout_seconds",
                                            "label": "请求超时（秒）",
                                            "type": "number",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "api_base_url",
                                            "label": "M-Team API 地址",
                                            "placeholder": DEFAULT_API_BASE_URL,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            self._save_path_field(spec, md=4) for spec in RESOURCE_TYPES
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "site_ids",
                                            "label": "支持的站点",
                                            "items": self._site_options(),
                                            "item-title": "title",
                                            "item-value": "value",
                                            "multiple": True,
                                            "chips": True,
                                            "closable-chips": True,
                                            "hint": "只显示本插件已适配的站点；留空表示使用全部已适配站点",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "api_base_url": DEFAULT_API_BASE_URL,
            **{save_path_config_key(spec["key"]): "" for spec in RESOURCE_TYPES},
            "timeout_seconds": 30,
            "notify": True,
            "site_ids": [],
        }

    def _save_path_field(self, spec: Dict[str, Any], md: int = 4) -> Dict[str, Any]:
        """One grid column holding the directory select of a resource type."""

        return {
            "component": "VCol",
            "props": {"cols": 12, "md": md},
            "content": [
                {
                    "component": "VSelect",
                    "props": {
                        "model": save_path_config_key(spec["key"]),
                        "label": f"{spec['name']}下载目录",
                        "items": self._download_path_options(
                            self._config.get(save_path_config_key(spec["key"]))
                        ),
                        "item-title": "title",
                        "item-value": "value",
                        "clearable": True,
                        "hint": (
                            "只显示 MoviePilot 已配置的下载目录，清空表示使用默认目录；"
                            "资源不经整理，请勿为该目录开启 MoviePilot 整理监控"
                        ),
                        "persistentHint": True,
                    },
                }
            ],
        }

    def get_page(self) -> List[dict]:
        """Show the plugin status, bound site, per-type directories and history."""

        status = "已启用" if self._enabled else "未启用"
        site_text = "未找到 M-Team 站点"
        try:
            sites = self._resolve_sites()
            site_names = "、".join(
                self._string(site.get("name")) or "M-Team" for site in sites
            )
            site_text = f"已启用站点：{site_names}"
        except Exception as error:
            site_text = self._message_of(error)
        path_text = "；".join(
            f"{spec['name']}：{self._configured_path_label(spec['key'])}"
            for spec in RESOURCE_TYPES
        )

        pages = [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": (
                        "本插件只提供独立的免识别下载 API，不重载全局索引器；"
                        "MoviePilot 原有的普通电影/电视剧搜索保持不变。"
                        "下载不经识别也不经整理，完成后由调用方（如 PrivateFilm）扫描入库。"
                    ),
                },
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": f"状态：{status}；{site_text}",
                },
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": f"下载目录：{path_text}",
                },
            },
        ]
        for spec in RESOURCE_TYPES:
            error = self._save_path_errors.get(spec["key"])
            if not error:
                continue
            pages.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "text": (
                            f"{spec['name']}下载目录配置无效：{error}。"
                            "请在 MoviePilot 下载目录中先配置并重新选择。"
                        ),
                    },
                }
            )
        records = self._load_history()
        summary = "最近提交：暂无" if not records else "最近提交："
        pages.append(
            {
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal", "text": summary},
            }
        )
        for record in records[:HISTORY_PAGE_SIZE]:
            if not isinstance(record, dict):
                continue
            saved_at = self._string(record.get("time")) or "-"
            title = self._string(record.get("title")) or "未命名资源"
            download_id = self._string(record.get("download_id")) or "-"
            type_prefix = self._history_type_prefix(record)
            pages.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "success",
                        "variant": "tonal",
                        "density": "compact",
                        "text": f"{saved_at}｜{type_prefix}{title}｜任务 {download_id}",
                    },
                }
            )
        return pages

    def stop_service(self):
        """Release short-lived in-memory sessions when the plugin stops."""

        with self._lock:
            self._sessions.clear()
            self._search_cache.clear()
        self._enabled = False

    def search(self, request: SearchRequest) -> SearchResponse:
        """Search M-Team for a resource type and store opaque candidates server-side."""

        try:
            return self._search(request)
        except PluginApiError as error:
            raise self._to_http_error(error) from error

    def submit(self, request: SubmitRequest) -> SubmitResponse:
        """Submit a stored candidate through MoviePilot's DownloadChain."""

        try:
            return self._submit(request)
        except PluginApiError as error:
            raise self._to_http_error(error) from error

    def types(self) -> List[TypeResponse]:
        """Return each resource type with the directory its downloads land in."""

        try:
            self._require_enabled()
        except PluginApiError as error:
            raise self._to_http_error(error) from error
        result: List[TypeResponse] = []
        for spec in RESOURCE_TYPES:
            type_key = spec["key"]
            configured = self._config.get(save_path_config_key(type_key))
            error = self._save_path_errors.get(type_key)
            save_path = None
            if self._string(configured) and not error:
                try:
                    save_path = self._save_path(type_key)
                except Exception as failure:
                    error = self._message_of(failure)
            result.append(
                TypeResponse(
                    key=type_key,
                    name=resource_type_name(type_key),
                    search_label=str(spec["search_label"]),
                    save_path=save_path,
                    save_path_error=error,
                    uses_default_path=not self._string(configured),
                )
            )
        return result

    def sites(self) -> List[SupportedSite]:
        """Return only sites this plugin can actually search."""

        try:
            self._require_enabled()
            return [
                SupportedSite(
                    id=int(site["id"]),
                    name=self._string(site.get("name")) or "M-Team",
                    domain=self._string(site.get("domain")),
                    pri=self._int_value(site.get("pri")),
                )
                for site in self._resolve_sites()
            ]
        except PluginApiError as error:
            raise self._to_http_error(error) from error

    def history(self) -> List[HistoryRecord]:
        """Return the stored submissions, newest first."""

        try:
            self._require_enabled()
        except PluginApiError as error:
            raise self._to_http_error(error) from error
        records: List[HistoryRecord] = []
        for record in self._load_history():
            try:
                records.append(HistoryRecord(**record))
            except Exception:
                # A malformed stored row must not hide the other records.
                continue
        return records

    def paths(self) -> List[PathResponse]:
        """Return configured MoviePilot paths without exposing arbitrary paths."""

        try:
            self._require_enabled()
        except PluginApiError as error:
            raise self._to_http_error(error) from error
        result: List[PathResponse] = []
        for entry in DirectoryHelper().get_download_dirs() or []:
            path = self._string(getattr(entry, "download_path", None))
            if not path:
                continue
            storage = self._string(getattr(entry, "storage", None)) or "local"
            name = self._string(getattr(entry, "name", None)) or path
            result.append(
                PathResponse(
                    name=name,
                    save_path=f"{storage}:{path}",
                    media_type=self._string(getattr(entry, "media_type", None)),
                    media_category=self._string(
                        getattr(entry, "media_category", None)
                    ),
                )
            )
        return result

    def _search(self, request: SearchRequest) -> SearchResponse:
        """Search implementation shared by the API endpoint."""

        self._require_enabled()
        if request.sort not in SORT_OPTIONS:
            raise PluginApiError(
                400,
                "invalid_sort",
                f"sort 必须是 {'/'.join(SORT_OPTIONS)} 之一",
            )
        try:
            type_key = resource_type_key(request.type)
        except ValueError as error:
            raise PluginApiError(400, "invalid_type", str(error)) from error
        try:
            if type_key == DEFAULT_RESOURCE_TYPE:
                keyword, is_av_number = normalize_search_keyword(request.keyword)
                search_terms = expand_search_keywords(keyword)
            else:
                # Music and other types take plain text: no AV-number
                # rewriting and no actress-alias expansion.
                keyword, is_av_number = normalize_free_keyword(request.keyword), False
                search_terms = [keyword]
        except ValueError as error:
            raise PluginApiError(400, "invalid_keyword", str(error)) from error

        sites = self._resolve_sites(request.site_ids)
        sites_by_id = {int(site["id"]): site for site in sites}
        site_signature = tuple(int(site["id"]) for site in sites)
        cache_key = (
            type_key,
            tuple(search_terms),
            request.page,
            request.page_size,
            request.max_pages,
            site_signature,
        )
        entry = self._cache_get(cache_key)
        if entry is not None:
            fetched_rows: List[_FetchedRow] = entry["rows"]
            complete: bool = entry["complete"]
            single_query: bool = entry["single_query"]
            upstream_total: Optional[int] = entry["upstream_total"]
        else:
            fetched_rows = []
            # True when every match of every upstream query was fetched, so
            # the rows can be counted exactly once deduplicated and filtered.
            complete = True
            upstream_total = None
            queries = 0
            seen_torrent_ids = set()
            try:
                for site in sites:
                    terms_to_query = search_terms[:2] if not is_av_number else search_terms[:1]
                    for term in terms_to_query:
                        rows, site_total = self._fetch_rows(
                            keyword=term,
                            page=request.page,
                            page_size=request.page_size,
                            max_pages=request.max_pages,
                            site=site,
                            type_key=type_key,
                        )
                        queries += 1
                        if queries == 1:
                            upstream_total = site_total
                        if site_total is None or len(rows) < site_total:
                            complete = False
                        for row in rows:
                            tid = self._string(row.get("id"))
                            if tid and tid in seen_torrent_ids:
                                continue
                            if tid:
                                seen_torrent_ids.add(tid)
                            fetched_rows.append(
                                _FetchedRow(raw=dict(row), site_id=int(site["id"]))
                            )
            except ValueError as error:
                raise PluginApiError(400, "invalid_api_url", str(error)) from error
            single_query = queries == 1
            self._cache_put(
                cache_key, fetched_rows, complete, single_query, upstream_total
            )

        fetched_rows = self._sorted_rows(
            fetched_rows, request.sort, request.free_only
        )
        if complete:
            total = len(fetched_rows)
        elif single_query and not request.free_only:
            # A single query that was not fully fetched still has a usable
            # match count; the free share of the unfetched matches is unknown.
            total = upstream_total
        else:
            # The terms of an actress alias, or several sites, return the same
            # torrents, so their match counts cannot be added up.
            total = None

        session_id = uuid4().hex
        safe_items: List[SearchCandidate] = []
        stored: Dict[str, _StoredCandidate] = {}
        for fetched in fetched_rows:
            row = fetched.raw
            site = sites_by_id.get(fetched.site_id)
            if site is None:
                continue
            torrent_id = self._string(row.get("id"))
            title = self._string(row.get("name"))
            if not torrent_id or not title:
                continue
            candidate_id = uuid4().hex
            stored[candidate_id] = _StoredCandidate(
                raw=dict(row),
                site_id=fetched.site_id,
                keyword=keyword,
                resource_type=type_key,
            )
            safe_items.append(self._safe_candidate(candidate_id, row, site))

        with self._lock:
            self._purge_sessions()
            self._sessions[session_id] = _SearchSession(
                created_at=time.time(),
                keyword=keyword,
                candidates=stored,
                resource_type=type_key,
                sites=sites_by_id,
            )

        return SearchResponse(
            search_id=session_id,
            keyword=keyword,
            type=type_key,
            page=request.page,
            page_size=request.page_size,
            total=total,
            items=safe_items,
            is_av_number=is_av_number,
        )

    def _submit(self, request: SubmitRequest) -> SubmitResponse:
        """Submit implementation shared by the API endpoint."""

        self._require_enabled()
        # The candidate carries the resource type, so the directory is resolved
        # after taking it. An unusable directory puts the candidate back.
        stored, site = self._take_candidate(request.search_id, request.candidate_id)
        try:
            save_path = self._save_path(stored.resource_type)
        except ValueError as error:
            self._restore_candidate(request.search_id, request.candidate_id, stored)
            raise PluginApiError(400, "invalid_save_path", str(error)) from error
        raw = stored.raw
        torrent_id = self._string(raw.get("id"))
        title = self._string(raw.get("name"))
        if not torrent_id or not title:
            raise PluginApiError(400, "invalid_candidate", "M-Team 候选缺少必要字段")

        api_key = self._site_api_key(site)
        user_agent = self._site_user_agent(site)
        try:
            api_url = self._api_base_url()
        except ValueError as error:
            raise PluginApiError(400, "invalid_api_url", str(error)) from error
        torrent_dict = self._torrent_dict(
            raw=raw,
            site=site,
            enclosure=build_credential_enclosure(
                api_url=api_url,
                torrent_id=torrent_id,
                api_key=api_key,
                user_agent=user_agent,
                use_proxy=bool(site.get("proxy")),
            ),
        )

        torrent = TorrentInfo()
        torrent.from_dict(torrent_dict)
        metainfo = MetaInfo(title=title, subtitle=torrent_dict.get("description"))
        mediainfo = MediaInfo()
        mediainfo.from_dict(
            {
                "title": title,
                # MoviePilot's download chain requires a media type to place
                # the task in a directory and record it; the download itself is
                # never recognized. "adult" only marks the adult type.
                "type": MediaType.MOVIE,
                "adult": stored.resource_type == DEFAULT_RESOURCE_TYPE,
            }
        )
        context = Context(
            meta_info=metainfo,
            media_info=mediainfo,
            torrent_info=torrent,
        )
        try:
            result = DownloadChain().download_single(
                context=context,
                username=self.plugin_name,
                save_path=save_path,
                source=PLUGIN_SOURCE,
                return_detail=True,
            )
        except Exception as error:
            # The remote outcome is unknown after entering the host chain. Do not
            # restore the candidate automatically, which prevents duplicate tasks.
            raise PluginApiError(
                502,
                "download_unknown",
                "MoviePilot 下载状态未知，请在下载器中确认任务状态",
            ) from error
        download_id = result[0] if isinstance(result, tuple) else result
        if not download_id:
            self._restore_candidate(request.search_id, request.candidate_id, stored)
            raise PluginApiError(
                422,
                "download_rejected",
                "MoviePilot 未能创建下载任务，请检查下载器和下载目录配置",
            )
        record = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "type": stored.resource_type,
            "keyword": stored.keyword,
            "title": title,
            "download_id": str(download_id),
            "save_path": save_path or "",
        }
        self._record_history(record)
        self._notify_submit(record)
        return SubmitResponse(
            submitted=True,
            download_id=str(download_id),
            save_path=save_path,
            title=title,
        )

    def _fetch_rows(
        self,
        keyword: str,
        page: int,
        page_size: int,
        max_pages: int,
        site: Dict[str, Any],
        type_key: str = DEFAULT_RESOURCE_TYPE,
    ) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        """Fetch up to ``max_pages`` pages and merge them without duplicates."""

        rows: List[Dict[str, Any]] = []
        seen: set = set()
        total: Optional[int] = None
        url = f"{self._api_base_url()}/torrent/search"
        for index in range(max_pages):
            payload = build_search_payload(keyword, page + index, page_size, type_key)
            self._throttle()
            body = self._post_json(url, payload, site)
            page_rows, page_total = self._parse_search_response(body)
            if total is None:
                total = page_total
            for row in page_rows:
                torrent_id = self._string(row.get("id"))
                if not torrent_id or torrent_id in seen:
                    continue
                seen.add(torrent_id)
                rows.append(row)
            if len(page_rows) < page_size:
                break
            if total is not None and len(rows) >= total:
                break
        return rows, total

    def _sorted_rows(
        self,
        rows: List[_FetchedRow],
        sort: str,
        free_only: bool,
    ) -> List[_FetchedRow]:
        """Apply the free filter and requested ordering to a page copy."""

        rows = list(rows)
        if free_only:
            rows = [item for item in rows if self._row_is_free(item.raw)]
        if sort == "seeders":
            rows.sort(
                key=lambda item: self._int_value(
                    (item.raw.get("status") or {}).get("seeders")
                )
                or 0,
                reverse=True,
            )
        elif sort == "size":
            rows.sort(
                key=lambda item: self._int_value(item.raw.get("size")) or 0,
                reverse=True,
            )
        elif sort == "time":
            rows.sort(
                key=lambda item: self._string(item.raw.get("createdDate")) or "",
                reverse=True,
            )
        elif sort == "free_first":
            rows.sort(key=lambda item: 0 if self._row_is_free(item.raw) else 1)
        return rows

    def _row_is_free(self, row: Dict[str, Any]) -> bool:
        status = row.get("status") if isinstance(row.get("status"), dict) else {}
        return self._discount_factor(status.get("discount")) == 0.0

    def _cache_get(self, key: Tuple[Any, ...]) -> Optional[Dict[str, Any]]:
        with self._lock:
            entry = self._search_cache.get(key)
            if not entry:
                return None
            if time.time() > entry["expires_at"]:
                self._search_cache.pop(key, None)
                return None
            return entry

    def _cache_put(
        self,
        key: Tuple[Any, ...],
        rows: List[_FetchedRow],
        complete: bool,
        single_query: bool,
        upstream_total: Optional[int],
    ) -> None:
        """Cache fetched rows with what is known about their match count."""

        with self._lock:
            now = time.time()
            expired = [
                item for item, entry in self._search_cache.items()
                if now > entry["expires_at"]
            ]
            for item in expired:
                self._search_cache.pop(item, None)
            while len(self._search_cache) >= SEARCH_CACHE_MAX_ENTRIES:
                oldest = min(
                    self._search_cache.items(),
                    key=lambda pair: pair[1]["created_at"],
                )[0]
                self._search_cache.pop(oldest, None)
            self._search_cache[key] = {
                "created_at": now,
                "expires_at": now + SEARCH_CACHE_TTL_SECONDS,
                "rows": rows,
                "complete": complete,
                "single_query": single_query,
                "upstream_total": upstream_total,
            }

    def _throttle(self) -> None:
        """Keep a minimum interval between upstream M-Team requests.

        The slot is reserved under the lock, but the waiting itself happens
        without it, so submits and cache reads are not blocked meanwhile.
        """

        with self._lock:
            now = time.time()
            wait = self._last_upstream_at + MIN_REQUEST_INTERVAL_SECONDS - now
            self._last_upstream_at = max(
                now, self._last_upstream_at + MIN_REQUEST_INTERVAL_SECONDS
            )
        if wait > 0:
            time.sleep(wait)

    def _record_history(self, record: Dict[str, Any]) -> None:
        """Persist the newest-first submission history, never failing submits."""

        records = self._load_history()
        records.insert(0, record)
        del records[HISTORY_LIMIT:]
        try:
            self.save_data(HISTORY_KEY, records)
        except Exception:
            pass

    def _load_history(self) -> List[Dict[str, Any]]:
        try:
            records = self.get_data(HISTORY_KEY)
        except Exception:
            return []
        if not isinstance(records, list):
            return []
        return [record for record in records if isinstance(record, dict)]

    def _notify_submit(self, record: Dict[str, Any]) -> None:
        """Push a message-channel notification; failures never block submits."""

        if not self._notify:
            return
        type_prefix = self._history_type_prefix(record)
        text = f"{type_prefix}{record['title']}\n下载 ID：{record['download_id']}"
        if record.get("save_path"):
            text += f"\n保存目录：{record['save_path']}"
        try:
            self.post_message(
                mtype=MessageType.Plugin,
                title="免识别下载任务已提交",
                text=text,
            )
        except Exception:
            pass

    @staticmethod
    def _history_type_prefix(record: Dict[str, Any]) -> str:
        """``[类型名] `` for records that carry a known resource type."""

        try:
            return f"[{resource_type_name(str(record.get('type') or ''))}] "
        except KeyError:
            return ""

    def _configured_path_label(self, type_key: str) -> str:
        """Configured directory of a type, or MoviePilot's default when empty."""

        return (
            self._string(self._config.get(save_path_config_key(type_key)))
            or "MoviePilot 默认下载目录"
        )

    def _download_path_options(self, current: Any = None) -> List[Dict[str, str]]:
        """Build form options from MoviePilot's configured download roots."""

        options: List[Dict[str, str]] = [
            {"title": "使用 MoviePilot 默认下载目录", "value": ""}
        ]
        try:
            for entry in DirectoryHelper().get_download_dirs() or []:
                path = self._string(getattr(entry, "download_path", None))
                if not path:
                    continue
                storage = self._string(getattr(entry, "storage", None)) or "local"
                value = path if storage == "local" else f"{storage}:{path}"
                name = self._string(getattr(entry, "name", None)) or path
                options.append({"title": f"{name}（{value}）", "value": value})
        except Exception:
            # The form must still render when the host has no directory
            # configuration yet; submit-time validation remains authoritative.
            pass

        current = self._string(current)
        if current and not any(item["value"] == current for item in options):
            options.append({"title": f"当前配置（{current}）", "value": current})
        return options

    def _site_options(self) -> List[Dict[str, Any]]:
        """Return safe choices for the plugin form, without exposing credentials."""

        return [
            {
                "title": self._string(site.get("name")) or "M-Team",
                "value": int(site["id"]),
            }
            for site in self._discover_supported_sites()
        ]

    @staticmethod
    def _is_supported_site(site: Dict[str, Any]) -> bool:
        """The first adapter supports only M-Team's mTorrent contract."""

        if str(site.get("parser") or "") != "mTorrent":
            return False
        identity = f"{site.get('name', '')} {site.get('domain', '')}".lower()
        return any(marker in identity for marker in SUPPORTED_SITE_MARKERS)

    def _discover_supported_sites(self) -> List[Dict[str, Any]]:
        indexers = SitesHelper().get_indexers() or []
        return [
            dict(item)
            for item in indexers
            if isinstance(item, dict) and self._is_supported_site(item)
        ]

    def _configured_site_ids(self) -> List[int]:
        value = self._config.get("site_ids")
        if isinstance(value, str):
            values: Any = value.split(",")
        elif isinstance(value, (list, tuple, set)):
            values = value
        else:
            values = []
        result: List[int] = []
        for item in values:
            try:
                site_id = int(item)
            except (TypeError, ValueError):
                continue
            if site_id > 0 and site_id not in result:
                result.append(site_id)
        return result

    def _resolve_sites(
        self, requested_ids: Optional[List[int]] = None
    ) -> List[Dict[str, Any]]:
        """Resolve configured/requested sites and fail closed on unsupported IDs."""

        supported = self._discover_supported_sites()
        if not supported:
            raise PluginApiError(
                400,
                "site_not_configured",
                "未找到已适配的 M-Team 站点：请先配置 mTorrent 解析器和 API Access Token",
            )
        by_id = {int(site["id"]): site for site in supported}
        configured_ids = self._configured_site_ids()
        allowed = (
            [by_id[site_id] for site_id in configured_ids if site_id in by_id]
            if configured_ids
            else supported
        )
        if configured_ids and len(allowed) != len(configured_ids):
            missing = [
                str(site_id) for site_id in configured_ids if site_id not in by_id
            ]
            raise PluginApiError(
                400,
                "invalid_site_selection",
                f"插件配置包含不支持的站点：{','.join(missing)}",
            )
        if requested_ids:
            requested = self._normalize_site_ids(requested_ids)
            if len(requested) != len(requested_ids):
                raise PluginApiError(
                    400,
                    "invalid_site_selection",
                    "请求包含无效的站点 ID",
                )
            allowed_by_id = {int(site["id"]): site for site in allowed}
            missing = [
                str(site_id) for site_id in requested if site_id not in allowed_by_id
            ]
            if missing:
                raise PluginApiError(
                    400,
                    "invalid_site_selection",
                    f"请求包含插件未启用的站点：{','.join(missing)}",
                )
            selected = [allowed_by_id[site_id] for site_id in requested]
        else:
            selected = allowed
        for site in selected:
            if not self._site_api_key(site):
                raise PluginApiError(
                    400,
                    "site_not_configured",
                    f"站点 {self._string(site.get('name')) or site.get('id')} 未配置 API Access Token",
                )
        return [dict(site) for site in selected]

    @staticmethod
    def _normalize_site_ids(values: Any) -> List[int]:
        if isinstance(values, str):
            values = values.split(",")
        if not isinstance(values, (list, tuple, set)):
            return []
        result: List[int] = []
        for value in values:
            try:
                site_id = int(value)
            except (TypeError, ValueError):
                continue
            if site_id > 0 and site_id not in result:
                result.append(site_id)
        return result

    def _post_json(
        self,
        url: str,
        payload: Dict[str, Any],
        site: Dict[str, Any],
    ) -> Dict[str, Any]:
        """POST JSON through MoviePilot's HTTP helper."""

        response = RequestUtils(
            headers={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "User-Agent": self._site_user_agent(site),
                "x-api-key": self._site_api_key(site),
            },
            proxies=None,
            referer=self._site_referer(site),
            timeout=self._timeout_seconds(),
        ).post_res(url=url, json=payload)
        if response is None:
            raise PluginApiError(502, "upstream_error", "M-Team 搜索请求无法连接")
        if response.status_code < 200 or response.status_code >= 300:
            raise PluginApiError(
                502,
                "upstream_error",
                f"M-Team 搜索返回 HTTP {response.status_code}",
            )
        try:
            body = response.json()
        except Exception as error:
            raise PluginApiError(
                502, "upstream_error", "M-Team 返回格式无效"
            ) from error
        if not isinstance(body, dict):
            raise PluginApiError(502, "upstream_error", "M-Team 返回格式无效")
        return body

    def _parse_search_response(
        self,
        body: Dict[str, Any],
    ) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        """Validate M-Team's response envelope and extract the result page."""

        code = body.get("code")
        if code not in (None, 0, "0", 200, "200"):
            message = self._string(body.get("message")) or "M-Team 搜索失败"
            raise PluginApiError(502, "upstream_error", message)
        data = body.get("data")
        if not isinstance(data, dict):
            return [], 0
        rows = data.get("data")
        if not isinstance(rows, list):
            return [], self._int_value(data.get("total"))
        valid_rows = [row for row in rows if isinstance(row, dict)]
        return valid_rows, self._int_value(data.get("total"))

    def _safe_candidate(
        self,
        candidate_id: str,
        raw: Dict[str, Any],
        site: Dict[str, Any],
    ) -> SearchCandidate:
        """Project a row without returning credential-bearing download data."""

        status = raw.get("status") if isinstance(raw.get("status"), dict) else {}
        labels = raw.get("labelsNew")
        if not isinstance(labels, list):
            labels = []
        download_factor = self._discount_factor(status.get("discount"))
        return SearchCandidate(
            id=candidate_id,
            title=self._string(raw.get("name")) or "未命名资源",
            site_name=self._string(site.get("name")) or "M-Team",
            size_bytes=self._int_value(raw.get("size")),
            seeders=self._int_value(status.get("seeders")),
            peers=self._int_value(status.get("leechers")),
            published_at=self._string(raw.get("createdDate")),
            category=self._string(raw.get("category")),
            labels=[str(label) for label in labels if str(label).strip()],
            download_factor=download_factor,
            upload_factor=self._upload_factor(status.get("discount")),
            detail_url=self._detail_url(site, raw.get("id")),
            is_free=download_factor == 0.0,
        )

    def _torrent_dict(
        self,
        raw: Dict[str, Any],
        site: Dict[str, Any],
        enclosure: str,
    ) -> Dict[str, Any]:
        """Build the TorrentInfo-compatible input consumed by DownloadChain."""

        status = raw.get("status") if isinstance(raw.get("status"), dict) else {}
        return {
            "title": self._string(raw.get("name")),
            "description": self._string(raw.get("smallDescr")),
            "enclosure": enclosure,
            "pubdate": self._string(raw.get("createdDate")),
            "size": self._int_value(raw.get("size")) or 0,
            "seeders": self._int_value(status.get("seeders")) or 0,
            "peers": self._int_value(status.get("leechers")) or 0,
            "grabs": self._int_value(status.get("timesCompleted")) or 0,
            "downloadvolumefactor": self._discount_factor(
                status.get("discount")
            ),
            "uploadvolumefactor": self._upload_factor(status.get("discount")),
            "page_url": self._detail_url(site, raw.get("id")),
            "site": site.get("id"),
            "site_name": self._string(site.get("name")),
            "site_cookie": self._string(site.get("cookie")),
            "site_ua": self._site_user_agent(site),
            "site_proxy": bool(site.get("proxy")),
            "category": MediaType.MOVIE.value,
        }

    def _take_candidate(
        self,
        search_id: str,
        candidate_id: str,
    ) -> Tuple[_StoredCandidate, Dict[str, Any]]:
        """Consume an opaque candidate exactly once after TTL validation.

        Returns the candidate with its site context as captured at search
        time; only that copy carries the credentials needed to download.
        """

        with self._lock:
            self._purge_sessions()
            session = self._sessions.get(search_id)
            if not session:
                raise PluginApiError(410, "session_expired", "搜索会话不存在或已过期")
            candidate = session.candidates.pop(candidate_id, None)
            if not candidate:
                raise PluginApiError(404, "candidate_not_found", "搜索候选不存在或已提交")
            site = session.sites.get(candidate.site_id)
            if site is None:
                raise PluginApiError(404, "candidate_not_found", "搜索候选的站点信息已失效")
            return candidate, site

    def _restore_candidate(
        self,
        search_id: str,
        candidate_id: str,
        candidate: _StoredCandidate,
    ) -> None:
        """Restore a candidate only when the host definitively created no task."""

        with self._lock:
            session = self._sessions.get(search_id)
            if not session:
                return
            if time.time() - session.created_at > SESSION_TTL_SECONDS:
                return
            session.candidates.setdefault(candidate_id, candidate)

    def _purge_sessions(self) -> None:
        """Bound memory and remove expired candidate sessions."""

        now = time.time()
        expired = [
            key
            for key, session in self._sessions.items()
            if now - session.created_at > SESSION_TTL_SECONDS
        ]
        for key in expired:
            self._sessions.pop(key, None)
        while len(self._sessions) >= MAX_SESSIONS:
            oldest = min(self._sessions.items(), key=lambda item: item[1].created_at)[0]
            self._sessions.pop(oldest, None)

    def _require_enabled(self) -> None:
        if not self._enabled:
            raise PluginApiError(409, "plugin_disabled", "免识别下载插件未启用")

    @staticmethod
    def _to_http_error(error: PluginApiError) -> HTTPException:
        return HTTPException(
            status_code=error.status_code,
            detail=f"[{error.code}] {error.message}",
        )

    @staticmethod
    def _message_of(error: Exception) -> str:
        return str(getattr(error, "message", None) or error)

    def _api_base_url(self) -> str:
        value = self._string(self._config.get("api_base_url")) or DEFAULT_API_BASE_URL
        value = value.rstrip("/")
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("M-Team API 地址必须是 http:// 或 https://")
        if not parsed.path.rstrip("/").endswith("/api"):
            value = f"{value}/api"
        return value.rstrip("/")

    def _save_path(self, type_key: str) -> Optional[str]:
        """Validated download directory of a resource type; None = MoviePilot default."""

        value = self._string(self._config.get(save_path_config_key(type_key)))
        if not value:
            return None
        return validate_download_save_path(value)

    def _timeout_seconds(self) -> int:
        value = self._int_value(self._config.get("timeout_seconds")) or 30
        return min(max(value, 5), 120)

    def _site_api_key(self, site: Dict[str, Any]) -> str:
        return self._string(site.get("apikey")) or self._string(site.get("api_key")) or ""

    def _site_user_agent(self, site: Dict[str, Any]) -> str:
        return self._string(site.get("ua")) or "MoviePilot-DirectDownload/1.0"

    def _site_referer(self, site: Dict[str, Any]) -> str:
        domain = self._string(site.get("domain")) or "https://m-team.cc/"
        return domain.rstrip("/") + "/browse"

    def _detail_url(self, site: Dict[str, Any], torrent_id: Any) -> Optional[str]:
        value = self._string(torrent_id)
        domain = self._string(site.get("domain"))
        if not value or not domain:
            return None
        return domain.rstrip("/") + f"/detail/{value}"

    @staticmethod
    def _discount_factor(value: Any) -> float:
        return {
            "FREE": 0.0,
            "PERCENT_50": 0.5,
            "PERCENT_70": 0.3,
            "_2X_FREE": 0.0,
            "_2X_PERCENT_50": 0.5,
        }.get(str(value or ""), 1.0)

    @staticmethod
    def _upload_factor(value: Any) -> float:
        return {
            "_2X": 2.0,
            "_2X_FREE": 2.0,
            "_2X_PERCENT_50": 2.0,
        }.get(str(value or ""), 1.0)

    @staticmethod
    def _string(value: Any) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _int_value(value: Any) -> Optional[int]:
        try:
            if value is None or value == "":
                return None
            return int(float(value))
        except (TypeError, ValueError):
            return None

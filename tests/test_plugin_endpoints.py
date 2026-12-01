"""Endpoint-level tests for both plugin generations with stubbed host."""

from __future__ import annotations

import threading

import pytest

import _harness as harness


pytestmark = pytest.mark.parametrize("generation", ["v2", "v3"])


@pytest.fixture
def env(generation):
    module = harness.load_plugin(generation)
    harness.reset(module)
    plugin = harness.make_plugin(module)
    return module, plugin


def _queue_search(*bodies):
    for body in bodies:
        harness.RequestUtils.responses.append(
            harness._FakeResponse(200, body)
        )


def test_search_returns_sanitized_candidates_with_free_flag(env):
    module, plugin = env
    free_row = harness.make_row(101, name="FREE-ROW", discount="FREE", seeders=5)
    paid_row = harness.make_row(102, name="PAID-ROW", discount="", seeders=1)
    _queue_search(harness.mteam_body([paid_row, free_row], total=2))

    response = plugin.search(module.SearchRequest(keyword="PRED-879"))

    assert response.is_av_number is True
    assert response.total == 2
    assert [item.title for item in response.items] == ["PAID-ROW", "FREE-ROW"]
    free_item = response.items[1]
    assert free_item.is_free is True
    assert free_item.download_factor == 0.0
    assert response.items[0].is_free is False
    # No credential-bearing fields leak to the caller.
    leaked = response.model_dump()
    assert "enclosure" not in str(leaked) and "api_key" not in str(leaked)
    upstream = harness.RequestUtils.calls[0]
    assert upstream["json"]["keyword"] == "PRED-879"
    assert upstream["json"]["mode"] == "adult"


def test_search_sort_and_free_only(env):
    module, plugin = env
    rows = [
        harness.make_row(1, name="PAID", discount="", seeders=1, size=10),
        harness.make_row(2, name="FREE", discount="FREE", seeders=9, size=20),
    ]
    _queue_search(harness.mteam_body(rows, total=2))

    by_seeders = plugin.search(
        module.SearchRequest(keyword="PRED-879", sort="seeders")
    )
    assert [item.title for item in by_seeders.items] == ["FREE", "PAID"]

    free_only = plugin.search(
        module.SearchRequest(keyword="PRED-879", free_only=True)
    )
    assert [item.title for item in free_only.items] == ["FREE"]


def test_search_free_first_is_stable(env):
    module, plugin = env
    rows = [
        harness.make_row(1, name="PAID-1", discount=""),
        harness.make_row(2, name="FREE-1", discount="_2X_FREE"),
        harness.make_row(3, name="PAID-2", discount=""),
    ]
    _queue_search(harness.mteam_body(rows, total=3))

    response = plugin.search(
        module.SearchRequest(keyword="PRED-879", sort="free_first")
    )
    assert [item.title for item in response.items] == ["FREE-1", "PAID-1", "PAID-2"]


def test_search_merges_pages_and_dedupes(env):
    module, plugin = env
    page_one = [harness.make_row(1), harness.make_row(2)]
    page_two = [harness.make_row(2), harness.make_row(3)]  # row 2 repeats
    _queue_search(
        harness.mteam_body(page_one, total=3),
        harness.mteam_body(page_two, total=3),
    )

    response = plugin.search(
        module.SearchRequest(keyword="PRED-879", page_size=2, max_pages=2)
    )

    assert response.total == 3
    assert len(response.items) == 3
    assert len(harness.RequestUtils.calls) == 2
    second_page = harness.RequestUtils.calls[1]["json"]
    assert second_page["pageNumber"] == 2


def test_search_cache_prevents_repeat_upstream_calls(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(1)], total=1))

    first = plugin.search(module.SearchRequest(keyword="PRED-879"))
    second = plugin.search(
        module.SearchRequest(keyword="PRED-879", sort="seeders")
    )

    assert len(harness.RequestUtils.calls) == 1
    assert first.search_id != second.search_id
    assert [a.id for a in first.items] != [] and len(second.items) == 1
    assert "site-api-key" not in repr(module.DirectDownload._search_cache)


def test_free_keyword_search(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(1)], total=1))

    response = plugin.search(module.SearchRequest(keyword=" Some   Actor "))

    assert response.is_av_number is False
    assert response.keyword == "Some Actor"
    assert harness.RequestUtils.calls[0]["json"]["keyword"] == "Some Actor"


def test_actress_chinese_alias_search(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(101)], total=1))

    response = plugin.search(module.SearchRequest(keyword="三上悠亚"))

    assert response.is_av_number is False
    assert response.keyword == "三上悠亚"
    # Canonical Japanese name is prioritized for upstream search
    assert harness.RequestUtils.calls[0]["json"]["keyword"] == "三上悠亜"



def test_invalid_sort_rejected(env):
    module, plugin = env
    with pytest.raises(harness.HTTPException) as error:
        plugin.search(module.SearchRequest(keyword="PRED-879", sort="bogus"))
    assert error.value.status_code == 400
    assert "[invalid_sort]" in error.value.detail


def test_disabled_plugin_rejected(env):
    module, _ = env
    plugin = harness.make_plugin(module, {"enabled": False})
    with pytest.raises(harness.HTTPException) as error:
        plugin.search(module.SearchRequest(keyword="PRED-879"))
    assert error.value.status_code == 409
    assert "[plugin_disabled]" in error.value.detail


def test_upstream_error_mapped(env):
    module, plugin = env
    harness.RequestUtils.responses.append(
        harness._FakeResponse(200, {"code": 403, "message": "forbidden"})
    )
    with pytest.raises(harness.HTTPException) as error:
        plugin.search(module.SearchRequest(keyword="PRED-879"))
    assert error.value.status_code == 502
    assert "[upstream_error]" in error.value.detail
    assert "forbidden" in error.value.detail


def test_submit_creates_download_history_and_notification(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(7, name="TARGET")], total=1))
    response = plugin.search(module.SearchRequest(keyword="PRED-879"))

    result = plugin.submit(
        module.SubmitRequest(
            search_id=response.search_id, candidate_id=response.items[0].id
        )
    )

    assert result.submitted is True
    assert result.download_id == "dl-hash-1"
    assert result.title == "TARGET"
    assert harness.DownloadChain.calls[0]["save_path"] is None
    assert harness.DownloadChain.calls[0]["source"] == "DirectDownload"
    history = plugin.get_data("submission_history")
    assert history[0]["title"] == "TARGET"
    assert history[0]["download_id"] == "dl-hash-1"
    assert history[0]["type"] == "av"
    assert len(plugin.messages) == 1
    assert plugin.messages[0]["mtype"] == "插件消息"
    assert plugin.messages[0]["title"] == "免识别下载任务已提交"
    assert "TARGET" in plugin.messages[0]["text"]


def test_submit_notification_can_be_disabled(env):
    module, plugin = env
    plugin = harness.make_plugin(module, {"notify": False})
    _queue_search(harness.mteam_body([harness.make_row(7)], total=1))
    response = plugin.search(module.SearchRequest(keyword="PRED-879"))

    plugin.submit(
        module.SubmitRequest(
            search_id=response.search_id, candidate_id=response.items[0].id
        )
    )

    assert plugin.messages == []


def test_submit_candidate_consumed_once(env):
    module, plugin = env
    rows = [harness.make_row(7), harness.make_row(8)]
    _queue_search(harness.mteam_body(rows, total=2))
    response = plugin.search(module.SearchRequest(keyword="PRED-879"))
    request = module.SubmitRequest(
        search_id=response.search_id, candidate_id=response.items[0].id
    )

    plugin.submit(request)
    with pytest.raises(harness.HTTPException) as error:
        plugin.submit(request)

    assert error.value.status_code == 404
    assert "[candidate_not_found]" in error.value.detail
    # Other candidates in the same session stay usable.
    plugin.submit(
        module.SubmitRequest(
            search_id=response.search_id, candidate_id=response.items[1].id
        )
    )


def test_submit_expired_session(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(7)], total=1))
    response = plugin.search(module.SearchRequest(keyword="PRED-879"))
    harness.expire_session(module, response.search_id)

    with pytest.raises(harness.HTTPException) as error:
        plugin.submit(
            module.SubmitRequest(
                search_id=response.search_id, candidate_id=response.items[0].id
            )
        )

    assert error.value.status_code == 410
    assert "[session_expired]" in error.value.detail


def test_submit_rejects_invalid_save_path_without_consuming(env):
    module, plugin = env
    plugin = harness.make_plugin(module, {"save_path_av": "/not/allowed"})
    _queue_search(harness.mteam_body([harness.make_row(7)], total=1))
    response = plugin.search(module.SearchRequest(keyword="PRED-879"))

    with pytest.raises(harness.HTTPException) as error:
        plugin.submit(
            module.SubmitRequest(
                search_id=response.search_id, candidate_id=response.items[0].id
            )
        )

    assert error.value.status_code == 400
    assert "[invalid_save_path]" in error.value.detail
    # The candidate is not consumed by the rejected submit.
    session = module.DirectDownload._sessions[response.search_id]
    assert response.items[0].id in session.candidates


def test_submit_with_configured_save_path(env):
    module, _ = env
    plugin = harness.make_plugin(module, {"save_path_av": "/downloads/av"})
    _queue_search(harness.mteam_body([harness.make_row(7)], total=1))
    response = plugin.search(module.SearchRequest(keyword="PRED-879"))

    result = plugin.submit(
        module.SubmitRequest(
            search_id=response.search_id, candidate_id=response.items[0].id
        )
    )

    assert result.save_path == "/downloads/av"
    assert harness.DownloadChain.calls[0]["save_path"] == "/downloads/av"


def test_submit_reinserts_candidate_when_host_definitively_rejects(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(7)], total=1))
    response = plugin.search(module.SearchRequest(keyword="PRED-879"))
    candidate_id = response.items[0].id
    harness.DownloadChain.next_download_id = None

    with pytest.raises(harness.HTTPException) as error:
        plugin.submit(
            module.SubmitRequest(
                search_id=response.search_id, candidate_id=candidate_id
            )
        )

    assert error.value.status_code == 422
    assert "[download_rejected]" in error.value.detail
    harness.DownloadChain.next_download_id = "dl-retry"
    result = plugin.submit(
        module.SubmitRequest(
            search_id=response.search_id, candidate_id=candidate_id
        )
    )
    assert result.submitted is True
    assert result.download_id == "dl-retry"


def test_sites_and_form_expose_only_supported_mteam_sites(env):
    module, plugin = env

    sites = plugin.sites()
    assert [site.id for site in sites] == [1]
    assert sites[0].name == "M-Team"
    form, defaults = plugin.get_form()
    assert defaults["site_ids"] == []
    serialized = str(form)
    assert "支持的站点" in serialized
    assert "M-Team" in serialized


def test_configured_unsupported_site_is_rejected(env):
    module, plugin = env
    plugin = harness.make_plugin(module, {"site_ids": [999]})

    with pytest.raises(harness.HTTPException) as error:
        plugin.sites()

    assert error.value.status_code == 400
    assert "[invalid_site_selection]" in error.value.detail


def test_paths_lists_configured_dirs(env):
    module, plugin = env
    result = plugin.paths()
    assert [(item.name, item.save_path) for item in result] == [
        ("成人目录", "local:/downloads/av"),
        ("音乐目录", "local:/downloads/music"),
        ("其他目录", "local:/downloads/other"),
    ]


def test_site_auto_binding_ignores_legacy_site_id(env):
    module, plugin = env
    plugin = harness.make_plugin(module, {"site_id": 999})
    _queue_search(harness.mteam_body([harness.make_row(1)], total=1))

    response = plugin.search(module.SearchRequest(keyword="PRED-879"))

    # The M-Team mTorrent site is bound automatically; site_id is ignored.
    assert response.items[0].site_name == "M-Team"
    upstream = harness.RequestUtils.calls[0]
    assert upstream["json"]["keyword"] == "PRED-879"


# ---- resource types -------------------------------------------------------


def test_search_without_type_keeps_the_adult_scope(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(1)], total=1))

    response = plugin.search(module.SearchRequest(keyword="PRED-879"))

    # A caller predating resource types must keep the AV behaviour untouched.
    assert response.type == "av"
    assert response.is_av_number is True
    assert harness.RequestUtils.calls[0]["json"] == {
        "keyword": "PRED-879",
        "mode": "adult",
        "categories": [],
        "pageNumber": 1,
        "pageSize": 100,
        "visible": 1,
    }


def test_music_search_is_scoped_to_the_music_category(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(1)], total=1))

    response = plugin.search(module.SearchRequest(keyword="周杰伦", type="music"))

    assert response.type == "music"
    assert response.is_av_number is False
    upstream = harness.RequestUtils.calls[0]["json"]
    assert upstream["mode"] == "normal"
    assert upstream["categories"] == ["434"]
    assert upstream["keyword"] == "周杰伦"


def test_other_search_covers_every_normal_category(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(1)], total=1))

    response = plugin.search(module.SearchRequest(keyword="演唱会", type="other"))

    assert response.type == "other"
    upstream = harness.RequestUtils.calls[0]["json"]
    assert upstream["mode"] == "normal"
    assert upstream["categories"] == []


def test_music_keyword_is_sent_as_typed(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(1)], total=1))

    response = plugin.search(module.SearchRequest(keyword=" abc  123 ", type="music"))

    # No AV-number rewriting (case, separators) and no alias expansion.
    assert response.keyword == "abc 123"
    assert response.is_av_number is False
    assert harness.RequestUtils.calls[0]["json"]["keyword"] == "abc 123"


def test_type_is_normalized_and_rejects_unknown_values(env):
    module, plugin = env
    _queue_search(
        harness.mteam_body([harness.make_row(1)], total=1),
        harness.mteam_body([harness.make_row(1)], total=1),
    )

    assert plugin.search(module.SearchRequest(keyword="x", type="")).type == "av"
    assert plugin.search(module.SearchRequest(keyword="x", type=" MUSIC ")).type == "music"

    with pytest.raises(harness.HTTPException) as error:
        plugin.search(module.SearchRequest(keyword="x", type="movie"))
    assert error.value.status_code == 400
    assert "[invalid_type]" in error.value.detail
    # The rejected request never reached M-Team.
    assert len(harness.RequestUtils.calls) == 2


def test_empty_music_keyword_is_rejected(env):
    module, plugin = env
    with pytest.raises(harness.HTTPException) as error:
        plugin.search(module.SearchRequest(keyword="   ", type="music"))
    assert error.value.status_code == 400
    assert "[invalid_keyword]" in error.value.detail


def test_search_cache_is_partitioned_by_type(env):
    module, plugin = env
    _queue_search(
        harness.mteam_body([harness.make_row(1)], total=1),
        harness.mteam_body([harness.make_row(1)], total=1),
    )

    plugin.search(module.SearchRequest(keyword="PRED-879", type="av"))
    plugin.search(module.SearchRequest(keyword="PRED-879", type="other"))

    # The same keyword in another scope must not reuse the cached adult rows.
    assert len(harness.RequestUtils.calls) == 2
    assert [call["json"]["mode"] for call in harness.RequestUtils.calls] == [
        "adult",
        "normal",
    ]


def test_submit_downloads_into_the_directory_of_the_searched_type(env):
    module, _ = env
    plugin = harness.make_plugin(
        module, {"save_path_av": "/downloads/av", "save_path_music": "/downloads/music"}
    )
    _queue_search(harness.mteam_body([harness.make_row(7, name="ALBUM")], total=1))
    response = plugin.search(module.SearchRequest(keyword="周杰伦", type="music"))

    result = plugin.submit(
        module.SubmitRequest(
            search_id=response.search_id, candidate_id=response.items[0].id
        )
    )

    assert result.save_path == "/downloads/music"
    call = harness.DownloadChain.calls[0]
    assert call["save_path"] == "/downloads/music"
    # The adult marker is reserved for the adult type.
    assert call["context"].media_info.data["adult"] is False
    history = plugin.get_data("submission_history")
    assert history[0]["type"] == "music"
    assert plugin.messages[0]["text"].startswith("[音乐] ALBUM")


def test_submit_adult_keeps_the_adult_marker(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(7)], total=1))
    response = plugin.search(module.SearchRequest(keyword="PRED-879"))

    plugin.submit(
        module.SubmitRequest(
            search_id=response.search_id, candidate_id=response.items[0].id
        )
    )

    assert harness.DownloadChain.calls[0]["context"].media_info.data["adult"] is True


def test_invalid_music_directory_does_not_affect_adult_submits(env):
    module, _ = env
    plugin = harness.make_plugin(
        module, {"save_path_av": "/downloads/av", "save_path_music": "/not/allowed"}
    )
    _queue_search(
        harness.mteam_body([harness.make_row(7, name="SONG")], total=1),
        harness.mteam_body([harness.make_row(8, name="VIDEO")], total=1),
    )
    music = plugin.search(module.SearchRequest(keyword="周杰伦", type="music"))
    adult = plugin.search(module.SearchRequest(keyword="PRED-879"))

    with pytest.raises(harness.HTTPException) as error:
        plugin.submit(
            module.SubmitRequest(
                search_id=music.search_id, candidate_id=music.items[0].id
            )
        )
    assert error.value.status_code == 400
    assert "[invalid_save_path]" in error.value.detail
    assert music.items[0].id in module.DirectDownload._sessions[music.search_id].candidates

    result = plugin.submit(
        module.SubmitRequest(
            search_id=adult.search_id, candidate_id=adult.items[0].id
        )
    )
    assert result.submitted is True
    assert result.save_path == "/downloads/av"


def test_type_without_directory_falls_back_to_moviepilot_default(env):
    module, plugin = env
    _queue_search(harness.mteam_body([harness.make_row(7)], total=1))
    response = plugin.search(module.SearchRequest(keyword="周杰伦", type="music"))

    result = plugin.submit(
        module.SubmitRequest(
            search_id=response.search_id, candidate_id=response.items[0].id
        )
    )

    assert result.submitted is True
    assert result.save_path is None


def test_types_lists_every_type_with_its_directory(env):
    module, _ = env
    plugin = harness.make_plugin(
        module, {"save_path_av": "/downloads/av", "save_path_music": "/not/allowed"}
    )

    result = plugin.types()

    assert [(item.key, item.name, item.search_label) for item in result] == [
        ("av", "成人", "成人区"),
        ("music", "音乐", "音乐区"),
        ("other", "其他", "全部分类"),
    ]
    adult, music, other = result
    assert adult.save_path == "/downloads/av" and adult.save_path_error is None
    assert adult.uses_default_path is False
    assert music.save_path is None and music.save_path_error is not None
    assert other.save_path is None and other.save_path_error is None
    assert other.uses_default_path is True


def test_types_requires_the_plugin_to_be_enabled(env):
    module, _ = env
    plugin = harness.make_plugin(module, {"enabled": False})
    with pytest.raises(harness.HTTPException) as error:
        plugin.types()
    assert error.value.status_code == 409
    assert "[plugin_disabled]" in error.value.detail


def test_form_offers_one_directory_select_per_type(env):
    module, plugin = env

    form, defaults = plugin.get_form()

    assert defaults["save_path_av"] == ""
    assert defaults["save_path_music"] == ""
    assert defaults["save_path_other"] == ""
    assert "save_path" not in defaults
    serialized = str(form)
    for label in ("成人下载目录", "音乐下载目录", "其他下载目录"):
        assert label in serialized
    # Every configured MoviePilot directory is selectable for every type.
    assert serialized.count("音乐目录（/downloads/music）") == 3


def test_details_page_reports_each_directory_and_broken_ones(env):
    module, _ = env
    plugin = harness.make_plugin(
        module, {"save_path_av": "/downloads/av", "save_path_music": "/not/allowed"}
    )

    serialized = str(plugin.get_page())

    assert "成人：/downloads/av" in serialized
    assert "音乐：/not/allowed" in serialized
    assert "其他：MoviePilot 默认下载目录" in serialized
    assert "音乐下载目录配置无效" in serialized
    assert "成人下载目录配置无效" not in serialized


def test_history_rows_show_the_resource_type(env):
    module, _ = env
    plugin = harness.make_plugin(module, {"save_path_music": "/downloads/music"})
    _queue_search(harness.mteam_body([harness.make_row(7, name="ALBUM")], total=1))
    response = plugin.search(module.SearchRequest(keyword="周杰伦", type="music"))
    plugin.submit(
        module.SubmitRequest(
            search_id=response.search_id, candidate_id=response.items[0].id
        )
    )

    serialized = str(plugin.get_page())

    assert "[音乐] ALBUM" in serialized
    # Rows written before resource types existed carry no type prefix.
    plugin.save_data(
        "submission_history",
        [{"time": "2026-01-01 00:00:00", "title": "OLD", "download_id": "x"}],
    )
    assert "｜OLD｜" in str(plugin.get_page())


# ---- endpoint consistency -------------------------------------------------


def test_sites_requires_the_plugin_to_be_enabled_like_the_other_endpoints(env):
    module, _ = env
    plugin = harness.make_plugin(module, {"enabled": False})

    with pytest.raises(harness.HTTPException) as error:
        plugin.sites()

    assert error.value.status_code == 409
    assert "[plugin_disabled]" in error.value.detail


def test_history_lists_stored_submissions_newest_first(env):
    module, plugin = env
    plugin.save_data(
        "submission_history",
        [
            {
                "time": "2026-02-02 00:00:00",
                "type": "music",
                "keyword": "周杰伦",
                "title": "NEW",
                "download_id": "dl-2",
                "save_path": "/downloads/music",
            },
            {"time": "2026-01-01 00:00:00", "title": "OLD", "download_id": "dl-1"},
            {"time": 123, "title": "MALFORMED"},
            "not-a-record",
        ],
    )

    records = plugin.history()

    assert [(record.title, record.type, record.download_id) for record in records] == [
        ("NEW", "music", "dl-2"),
        ("OLD", None, "dl-1"),
    ]


def test_history_requires_the_plugin_to_be_enabled(env):
    module, _ = env
    plugin = harness.make_plugin(module, {"enabled": False})

    with pytest.raises(harness.HTTPException) as error:
        plugin.history()

    assert error.value.status_code == 409
    assert "[plugin_disabled]" in error.value.detail


def test_api_registers_every_documented_endpoint(env):
    module, plugin = env

    paths = [api["path"] for api in plugin.get_api()]

    assert paths == ["/search", "/submit", "/types", "/sites", "/paths", "/history"]


# ---- match count ----------------------------------------------------------

# Both alias terms of 三上悠亚 are queried upstream; a torrent matching the
# two of them is one result, whatever their match counts say.


def test_search_total_counts_a_torrent_matched_by_several_terms_once(env):
    module, plugin = env
    row = harness.make_row(1)
    _queue_search(harness.mteam_body([row], total=1), harness.mteam_body([row], total=1))

    response = plugin.search(module.SearchRequest(keyword="三上悠亚"))

    assert len(response.items) == 1
    assert response.total == 1


def test_search_total_is_unknown_when_overlapping_queries_are_partial(env):
    module, plugin = env
    rows = [harness.make_row(index) for index in range(1, 101)]
    _queue_search(harness.mteam_body(rows, total=250), harness.mteam_body(rows, total=250))

    response = plugin.search(module.SearchRequest(keyword="三上悠亚"))

    assert len(response.items) == 100
    assert response.total is None


def test_search_total_of_a_single_partial_query_is_the_upstream_count(env):
    module, plugin = env
    rows = [harness.make_row(index) for index in range(1, 101)]
    _queue_search(harness.mteam_body(rows, total=250))

    response = plugin.search(module.SearchRequest(keyword="PRED-879"))

    # Nothing overlaps, so the upstream count stays usable for paging.
    assert response.total == 250


def test_search_total_reflects_the_free_filter(env):
    module, plugin = env
    rows = [harness.make_row(1, discount=""), harness.make_row(2, discount="FREE")]
    _queue_search(harness.mteam_body(rows, total=2))
    # Everything was fetched, so the filtered count is exact.
    assert plugin.search(module.SearchRequest(keyword="PRED-879", free_only=True)).total == 1

    partial = [harness.make_row(index, discount="") for index in range(1, 101)]
    _queue_search(harness.mteam_body(partial, total=250))
    # How many of the unfetched 150 matches are free is unknown.
    assert plugin.search(module.SearchRequest(keyword="ABP-123", free_only=True)).total is None


def test_search_total_survives_the_cache_and_follows_the_filter(env):
    module, plugin = env
    rows = [harness.make_row(1, discount=""), harness.make_row(2, discount="FREE")]
    _queue_search(harness.mteam_body(rows, total=2))

    assert plugin.search(module.SearchRequest(keyword="PRED-879")).total == 2
    # Served from the cache: the count must follow the filter of this request.
    assert plugin.search(module.SearchRequest(keyword="PRED-879", free_only=True)).total == 1
    assert len(harness.RequestUtils.calls) == 1


# ---- sessions and throttle ------------------------------------------------


def test_session_keeps_one_site_snapshot_instead_of_one_copy_per_candidate(env):
    module, plugin = env
    rows = [harness.make_row(index) for index in range(1, 4)]
    _queue_search(harness.mteam_body(rows, total=3))

    response = plugin.search(module.SearchRequest(keyword="PRED-879"))

    session = module.DirectDownload._sessions[response.search_id]
    assert set(session.sites) == {1}
    assert session.sites[1]["apikey"] == "site-api-key"
    assert [candidate.site_id for candidate in session.candidates.values()] == [1, 1, 1]
    # The site context, credentials included, lives on the session alone.
    assert all(not hasattr(candidate, "site") for candidate in session.candidates.values())


def test_throttle_waits_without_holding_the_lock(env):
    module, plugin = env
    module.MIN_REQUEST_INTERVAL_SECONDS = 0.6
    plugin._throttle()  # takes the first slot
    waiting = threading.Event()

    def throttled_again():
        waiting.set()
        plugin._throttle()

    waiter = threading.Thread(target=throttled_again, daemon=True)
    waiter.start()
    assert waiting.wait(2)

    # The waiter sleeps until its slot; the lock must stay free meanwhile.
    acquired = plugin._lock.acquire(timeout=0.2)
    if acquired:
        plugin._lock.release()
    waiter.join(timeout=5)

    assert acquired and not waiter.is_alive()

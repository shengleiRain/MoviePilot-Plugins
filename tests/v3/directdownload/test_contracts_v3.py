"""Pure contract tests for the MoviePilot V3 direct-download plugin."""

import base64
import importlib.util
import json
from pathlib import Path

import pytest

_PLUGIN_DIR = (
    Path(__file__).resolve().parents[3] / "plugins.v3" / "directdownload"
)


def _load_contracts():
    spec = importlib.util.spec_from_file_location(
        "directdownload_contracts_v3", _PLUGIN_DIR / "contracts.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


contracts = _load_contracts()


def test_normalizes_common_av_number_separators():
    assert contracts.normalize_av_keyword(" pred 879 ") == "PRED-879"
    assert contracts.normalize_av_keyword("PRED_879") == "PRED-879"


def test_free_keyword_passes_through_with_flag():
    keyword, is_av = contracts.normalize_search_keyword(" Some   Actor ")
    assert keyword == "Some Actor"
    assert is_av is False


def test_strict_number_detected_by_search_normalizer():
    keyword, is_av = contracts.normalize_search_keyword("pred 879")
    assert keyword == "PRED-879"
    assert is_av is True


def test_empty_keyword_rejected():
    with pytest.raises(ValueError):
        contracts.normalize_search_keyword("   ")


def test_builds_mteam_adult_search_payload():
    assert contracts.build_search_payload("PRED-879", 1, 100) == {
        "keyword": "PRED-879",
        "mode": "adult",
        "categories": [],
        "pageNumber": 1,
        "pageSize": 100,
        "visible": 1,
    }


# ---- resource types -------------------------------------------------------


def test_resource_types_cover_three_scopes():
    assert [spec["key"] for spec in contracts.RESOURCE_TYPES] == ["av", "music", "other"]
    assert contracts.DEFAULT_RESOURCE_TYPE == "av"
    music = contracts.resource_type_spec("music")
    assert music["mode"] == "normal"
    # Only the lossless-music category; concerts and MVs are video.
    assert music["categories"] == ("434",)
    assert contracts.resource_type_spec("other")["categories"] == ()
    assert contracts.resource_type_name("music") == "音乐"


def test_resource_type_key_normalizes_and_rejects_unknown_values():
    assert contracts.resource_type_key(None) == "av"
    assert contracts.resource_type_key("") == "av"
    assert contracts.resource_type_key(" MUSIC ") == "music"
    with pytest.raises(ValueError):
        contracts.resource_type_key("movie")


def test_builds_music_search_payload_with_category_filter():
    payload = contracts.build_search_payload("周杰伦 太阳之子", 2, 50, "music")
    assert payload == {
        "keyword": "周杰伦 太阳之子",
        "mode": "normal",
        "categories": ["434"],
        "pageNumber": 2,
        "pageSize": 50,
        "visible": 1,
    }


def test_music_payload_does_not_rewrite_av_number_like_keywords():
    # The same text is an AV number to the adult scope and plain text to music.
    assert contracts.build_search_payload("abc 123", 1, 100)["keyword"] == "ABC-123"
    assert (
        contracts.build_search_payload("abc 123", 1, 100, "music")["keyword"]
        == "abc 123"
    )


def test_free_keyword_collapses_whitespace_only():
    assert contracts.normalize_free_keyword("  abc\n 123 ") == "abc 123"
    with pytest.raises(ValueError):
        contracts.normalize_free_keyword("   ")


def test_save_path_config_key_matches_type_key():
    assert contracts.save_path_config_key("music") == "save_path_music"
    assert [
        contracts.save_path_config_key(spec["key"]) for spec in contracts.RESOURCE_TYPES
    ] == ["save_path_av", "save_path_music", "save_path_other"]


def test_builds_moviepilot_credential_enclosure():
    enclosure = contracts.build_credential_enclosure(
        api_url="https://api.m-team.cc/api",
        torrent_id="123",
        api_key="secret",
        user_agent="UA",
        use_proxy=False,
    )
    encoded, url = enclosure.split("]", 1)
    descriptor = json.loads(base64.b64decode(encoded[1:]).decode("utf-8"))
    assert url == "https://api.m-team.cc/api/torrent/genDlToken"
    assert descriptor["method"] == "post"
    assert descriptor["params"] == {"id": "123"}
    assert descriptor["header"]["x-api-key"] == "secret"


def test_expands_av_code_as_single_item():
    assert contracts.expand_search_keywords("pred 879") == ["PRED-879"]


def test_expands_actress_chinese_aliases():
    terms = contracts.expand_search_keywords("三上悠亚")
    assert terms[0] == "三上悠亜"

    terms_aizawa = contracts.expand_search_keywords("相泽南")
    assert terms_aizawa[0] == "相沢みなみ"

    terms_kawakita = contracts.expand_search_keywords("河北彩花")
    assert "河北彩花" in terms_kawakita
    assert "河北彩伽" in terms_kawakita


def test_converts_unlisted_simplified_kanji():
    terms = contracts.expand_search_keywords("松下纱荣子")
    assert terms[0] == "松下紗栄子"
    assert "松下纱荣子" in terms

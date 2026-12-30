from pathlib import Path

import pytest

from daily_agent.skill_catalog import SkillRecord
from daily_agent.skill_handlers import weather
from daily_agent.skill_runtime import SKILL_STATUS_ERROR, SKILL_STATUS_SUCCESS, SkillExecutionContext


@pytest.fixture(autouse=True)
def _stub_nominatim(monkeypatch):
    monkeypatch.setattr(weather, "_search_nominatim", lambda place: None)


def _context(inputs: dict) -> SkillExecutionContext:
    skill = SkillRecord(
        name="weather",
        description="查询天气",
        path=Path("/tmp/weather"),
        source="workspace",
        status="enabled",
        tools=("weather_query",),
        tool_name="weather_query",
        triggers=("天气",),
        execution={"type": "python_callable", "entrypoint": "daily_agent.skill_handlers.weather:run"},
        interaction_mode="react_tool",
    )
    return SkillExecutionContext(
        query="成都今天天气如何",
        user_id="user-1",
        session_id="session-1",
        skill=skill,
        working_directory="/tmp",
        inputs=inputs,
    )


def _forecast_payload() -> dict:
    return {
        "current": {
            "temperature_2m": 28.4,
            "apparent_temperature": 30.1,
            "relative_humidity_2m": 72,
            "weather_code": 61,
            "wind_speed_10m": 8.5,
        },
        "daily": {
            "time": ["2026-07-17", "2026-07-18"],
            "weather_code": [61, 2],
            "temperature_2m_max": [31.0, 32.5],
            "temperature_2m_min": [24.2, 24.8],
            "precipitation_probability_max": [70, 25],
        },
    }


def test_weather_skill_returns_current_weather_and_forecast(monkeypatch):
    responses = {
        weather.GEOCODING_URL: {
            "results": [
                {
                    "name": "成都",
                    "latitude": 30.67,
                    "longitude": 104.07,
                    "country": "中国",
                    "admin1": "四川",
                }
            ]
        },
        weather.FORECAST_URL: _forecast_payload(),
    }
    monkeypatch.setattr(weather, "_request_json", lambda url, params: responses[url])

    result = weather.run(context=_context({"city": "成都", "forecast_days": 2}))

    assert result.status == SKILL_STATUS_SUCCESS
    assert "中国 · 四川 · 成都天气" in result.response_text
    assert "当前 **小雨，28.4°C**" in result.response_text
    assert "2026-07-18：多云" in result.response_text
    assert result.observation["provider"] == "open-meteo"


def test_weather_skill_reports_unknown_city(monkeypatch):
    monkeypatch.setattr(weather, "_request_json", lambda url, params: {"results": []})

    result = weather.run(context=_context({"city": "不存在的城市"}))

    assert result.status == SKILL_STATUS_ERROR
    assert "没有找到城市" in result.response_text


def test_weather_skill_requires_city():
    result = weather.run(context=_context({}))

    assert result.status == SKILL_STATUS_ERROR
    assert "哪个城市" in result.response_text


def test_weather_skill_rejects_forecast_days_out_of_range():
    result = weather.run(context=_context({"city": "成都", "forecast_days": 30}))

    assert result.status == SKILL_STATUS_ERROR
    assert "1 到 7 天" in result.response_text


def test_weather_skill_prefers_real_city_over_same_name_village(monkeypatch):
    responses = {
        weather.GEOCODING_URL: {
            "results": [
                {
                    "name": "海口",
                    "latitude": 26.1,
                    "longitude": 102.2,
                    "country": "中国",
                    "country_code": "CN",
                    "admin1": "云南",
                    "feature_code": "PPL",
                    "population": 2000,
                },
                {
                    "name": "海口",
                    "latitude": 20.04,
                    "longitude": 110.32,
                    "country": "中国",
                    "country_code": "CN",
                    "admin1": "海南",
                    "feature_code": "PPLA",
                    "population": 2_800_000,
                },
            ]
        },
        weather.FORECAST_URL: {
            "current": {},
            "daily": {},
        },
    }
    monkeypatch.setattr(weather, "_request_json", lambda url, params: responses[url])

    result = weather.run(context=_context({"city": "海口"}))

    assert result.status == SKILL_STATUS_SUCCESS
    assert result.observation["location"]["admin1"] == "海南"
    assert "20, 110.3" in result.response_text


def test_weather_skill_requires_city_for_province_name():
    result = weather.run(context=_context({"city": "海南"}))

    assert result.status == SKILL_STATUS_ERROR
    assert "具体城市" in result.response_text


def test_weather_skill_retries_city_suffix_when_short_name_only_hits_villages(monkeypatch):
    def fake_request(url, params):
        if url == weather.FORECAST_URL:
            return {"current": {}, "daily": {}}
        name = params["name"]
        if name == "西昌":
            return {
                "results": [
                    {
                        "name": "西昌",
                        "latitude": 36.6753,
                        "longitude": 103.531,
                        "country": "中国",
                        "country_code": "CN",
                        "admin1": "甘肃",
                        "feature_code": "PPL",
                    },
                    {
                        "name": "西昌",
                        "latitude": 25.38289,
                        "longitude": 118.13477,
                        "country": "中国",
                        "country_code": "CN",
                        "admin1": "福建省",
                        "feature_code": "PPL",
                    },
                ]
            }
        if name == "西昌市":
            return {
                "results": [
                    {
                        "name": "西昌市",
                        "latitude": 27.89642,
                        "longitude": 102.26341,
                        "country": "中国",
                        "country_code": "CN",
                        "admin1": "四川",
                        "admin2": "凉山彝族自治州",
                        "feature_code": "PPLA2",
                        "population": 481796,
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(weather, "_request_json", fake_request)

    result = weather.run(context=_context({"city": "西昌"}))

    assert result.status == SKILL_STATUS_SUCCESS
    assert result.observation["location"]["admin1"] == "四川"
    assert "27.9, 102.3" in result.response_text


def test_weather_skill_parses_province_prefixed_city_name(monkeypatch):
    searched_names: list[str] = []

    def fake_request(url, params):
        if url == weather.FORECAST_URL:
            return {"current": {}, "daily": {}}
        searched_names.append(params["name"])
        if params["name"] in {"西昌市", "西昌"}:
            return {
                "results": [
                    {
                        "name": "西昌市",
                        "latitude": 27.89642,
                        "longitude": 102.26341,
                        "country": "中国",
                        "country_code": "CN",
                        "admin1": "四川",
                        "feature_code": "PPLA2",
                        "population": 481796,
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(weather, "_request_json", fake_request)

    result = weather.run(context=_context({"city": "四川省西昌市"}))

    assert result.status == SKILL_STATUS_SUCCESS
    assert "四川省西昌市" not in searched_names
    assert result.observation["location"]["admin1"] == "四川"


def test_weather_skill_prefers_prominent_english_city_over_same_pinyin_village(monkeypatch):
    def fake_request(url, params):
        if url == weather.FORECAST_URL:
            return {"current": {}, "daily": {}}
        assert params["language"] == "en"
        return {
            "results": [
                {
                    "name": "Chengdu",
                    "latitude": 30.66667,
                    "longitude": 104.06667,
                    "country": "China",
                    "country_code": "CN",
                    "admin1": "Sichuan",
                    "feature_code": "PPLA",
                    "population": 20_937_757,
                },
                {
                    "name": "Chengdu",
                    "latitude": 26.36828,
                    "longitude": 115.34289,
                    "country": "China",
                    "country_code": "CN",
                    "admin1": "Jiangxi",
                    "feature_code": "PPL",
                },
            ]
        }

    monkeypatch.setattr(weather, "_request_json", fake_request)

    result = weather.run(context=_context({"city": "Chengdu"}))

    assert result.status == SKILL_STATUS_SUCCESS
    assert result.observation["location"]["admin1"] == "Sichuan"
    assert "30.7, 104.1" in result.response_text


def test_weather_skill_uses_nominatim_when_open_meteo_misses_chinese_city(monkeypatch):
    monkeypatch.setattr(weather, "_request_json", lambda url, params: {"results": []} if url == weather.GEOCODING_URL else {"current": {}, "daily": {}})
    monkeypatch.setattr(
        weather,
        "_search_nominatim",
        lambda place: {
            "name": "都江堰市",
            "latitude": 30.9965254,
            "longitude": 103.6142723,
            "country": "中国",
            "country_code": "CN",
            "admin1": "四川省",
            "admin2": "成都市",
        },
    )

    result = weather.run(context=_context({"city": "都江堰"}))

    assert result.status == SKILL_STATUS_SUCCESS
    assert result.observation["location"]["name"] == "都江堰市"
    assert "31, 103.6" in result.response_text


def test_weather_skill_keeps_searching_when_short_name_hits_county_seat(monkeypatch):
    def fake_request(url, params):
        if url == weather.FORECAST_URL:
            return {"current": {}, "daily": {}}
        if params["name"] == "海口":
            return {
                "results": [
                    {
                        "name": "海口",
                        "latitude": 24.77985,
                        "longitude": 102.57548,
                        "country": "中国",
                        "country_code": "CN",
                        "admin1": "云南",
                        "admin2": "昆明市",
                        "feature_code": "PPLA4",
                        "population": 112644,
                    }
                ]
            }
        if params["name"] == "海口市":
            return {
                "results": [
                    {
                        "name": "海口市",
                        "latitude": 20.03421,
                        "longitude": 110.34651,
                        "country": "中国",
                        "country_code": "CN",
                        "admin1": "海南",
                        "feature_code": "PPLA",
                        "population": 3_001_600,
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(weather, "_request_json", fake_request)

    result = weather.run(context=_context({"city": "海口"}))

    assert result.status == SKILL_STATUS_SUCCESS
    assert result.observation["location"]["admin1"] == "海南"


def test_weather_skill_retries_apostrophe_pinyin_for_yaan(monkeypatch):
    def fake_request(url, params):
        if url == weather.FORECAST_URL:
            return {"current": {}, "daily": {}}
        if params["name"] == "Yaan":
            return {
                "results": [
                    {
                        "name": "Yaan",
                        "latitude": 7.38798,
                        "longitude": 8.5625,
                        "country": "Nigeria",
                        "country_code": "NG",
                        "admin1": "Benue State",
                        "feature_code": "PPL",
                    }
                ]
            }
        if params["name"] == "Ya'an":
            return {
                "results": [
                    {
                        "name": "Ya'an",
                        "latitude": 29.98521,
                        "longitude": 102.999,
                        "country": "China",
                        "country_code": "CN",
                        "admin1": "Sichuan",
                        "feature_code": "PPLA2",
                        "population": 612056,
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(weather, "_request_json", fake_request)

    result = weather.run(context=_context({"city": "Yaan"}))

    assert result.status == SKILL_STATUS_SUCCESS
    assert result.observation["location"]["admin1"] == "Sichuan"


def test_parse_place_query_extracts_province_and_city():
    place = weather._parse_place_query("四川省凉山州西昌市")

    assert place.city == "西昌市"
    assert place.admin_hints == ("四川", "凉山州")


@pytest.mark.parametrize(
    ("query", "city", "hints"),
    [
        ("北京市", "北京市", ()),
        ("吉林市", "吉林市", ()),
        ("杭州市", "杭州市", ()),
        ("广州市", "广州市", ()),
        ("海南州", "海南州", ()),
        ("吉林省", "吉林省", ()),
        ("四川省西昌市", "西昌市", ("四川",)),
    ],
)
def test_parse_place_query_keeps_city_names_with_admin_suffixes(query, city, hints):
    place = weather._parse_place_query(query)

    assert place.city == city
    assert place.admin_hints == hints


def test_normalize_place_name_does_not_strip_zhou_from_city_names():
    assert weather._normalize_place_name("杭州") == "杭州"
    assert weather._normalize_place_name("广州") == "广州"
    assert weather._normalize_place_name("贵州") == "贵州"
    assert weather._open_meteo_search_names(weather._parse_place_query("杭州")) == ["杭州", "杭州市", "杭州县"]


def test_weather_skill_resolves_beijing_shi_without_nominatim(monkeypatch):
    searched_names: list[str] = []

    def fake_request(url, params):
        if url == weather.FORECAST_URL:
            return {"current": {}, "daily": {}}
        searched_names.append(params["name"])
        if params["name"] in {"北京市", "北京"}:
            return {
                "results": [
                    {
                        "name": "北京市",
                        "latitude": 39.9042,
                        "longitude": 116.4074,
                        "country": "中国",
                        "country_code": "CN",
                        "admin1": "北京",
                        "feature_code": "PPLC",
                        "population": 21_000_000,
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(weather, "_request_json", fake_request)

    result = weather.run(context=_context({"city": "北京市"}))

    assert result.status == SKILL_STATUS_SUCCESS
    assert "北京市" in searched_names
    assert "市" not in searched_names
    assert result.observation["location"]["name"] == "北京市"


def test_weather_skill_allows_hong_kong(monkeypatch):
    def fake_request(url, params):
        if url == weather.FORECAST_URL:
            return {"current": {}, "daily": {}}
        if params["name"] in {"香港", "香港市", "香港县"}:
            return {
                "results": [
                    {
                        "name": "香港",
                        "latitude": 22.2783,
                        "longitude": 114.1747,
                        "country": "香港",
                        "country_code": "HK",
                        "feature_code": "PPLC",
                        "population": 7_000_000,
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(weather, "_request_json", fake_request)

    result = weather.run(context=_context({"city": "香港"}))

    assert result.status == SKILL_STATUS_SUCCESS
    assert result.observation["location"]["name"] == "香港"


def test_weather_skill_requires_city_for_guizhou_province():
    result = weather.run(context=_context({"city": "贵州"}))

    assert result.status == SKILL_STATUS_ERROR
    assert "具体城市" in result.response_text


def test_weather_skill_does_not_treat_jilin_city_as_province(monkeypatch):
    def fake_request(url, params):
        if url == weather.FORECAST_URL:
            return {"current": {}, "daily": {}}
        if params["name"] in {"吉林市", "吉林"}:
            return {
                "results": [
                    {
                        "name": "吉林市",
                        "latitude": 43.8378,
                        "longitude": 126.5494,
                        "country": "中国",
                        "country_code": "CN",
                        "admin1": "吉林",
                        "feature_code": "PPLA2",
                        "population": 4_000_000,
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(weather, "_request_json", fake_request)

    result = weather.run(context=_context({"city": "吉林市"}))

    assert result.status == SKILL_STATUS_SUCCESS
    assert result.observation["location"]["name"] == "吉林市"


def test_shaanxi_alias_does_not_claim_shanxi():
    assert "shanxi" not in weather.PROVINCE_ALIASES["陕西"]
    assert "shanxi" in weather.PROVINCE_ALIASES["山西"]

"""实时天气查询 skill handler。"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

from daily_agent.errors import DailyAgentError
from daily_agent.skill_runtime import (
    SKILL_STATUS_ERROR,
    SKILL_STATUS_SUCCESS,
    SkillExecutionContext,
    SkillRunResult,
)

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
DEFAULT_FORECAST_DAYS = 1
MAX_FORECAST_DAYS = 7
GEOCODING_COUNT = 10
REQUEST_TIMEOUT_SECONDS = 15.0
REQUEST_RETRY_COUNT = 2
NOMINATIM_MIN_INTERVAL_SECONDS = 1.0
USER_AGENT = "SB-Agent/0.1 weather-tool"
PROVINCE_ONLY_NAMES = {
    "海南", "河南", "河北", "湖南", "湖北", "吉林", "辽宁", "山东", "山西", "陕西",
    "四川", "云南", "贵州", "广东", "广西", "浙江", "江苏", "安徽", "福建", "江西",
    "青海", "甘肃", "内蒙古", "新疆", "西藏", "宁夏",
}
PROVINCE_ALIASES = {
    "北京": ("北京", "北京市", "beijing"),
    "天津": ("天津", "天津市", "tianjin"),
    "上海": ("上海", "上海市", "shanghai"),
    "重庆": ("重庆", "重庆市", "chongqing"),
    "河北": ("河北", "河北省", "hebei"),
    "山西": ("山西", "山西省", "shanxi"),
    "辽宁": ("辽宁", "辽宁省", "liaoning"),
    "吉林": ("吉林", "吉林省", "jilin"),
    "黑龙江": ("黑龙江", "黑龙江省", "heilongjiang"),
    "江苏": ("江苏", "江苏省", "jiangsu"),
    "浙江": ("浙江", "浙江省", "zhejiang"),
    "安徽": ("安徽", "安徽省", "anhui"),
    "福建": ("福建", "福建省", "fujian"),
    "江西": ("江西", "江西省", "jiangxi"),
    "山东": ("山东", "山东省", "shandong"),
    "河南": ("河南", "河南省", "henan"),
    "湖北": ("湖北", "湖北省", "hubei"),
    "湖南": ("湖南", "湖南省", "hunan"),
    "广东": ("广东", "广东省", "guangdong"),
    "海南": ("海南", "海南省", "hainan"),
    "四川": ("四川", "四川省", "sichuan"),
    "贵州": ("贵州", "贵州省", "guizhou"),
    "云南": ("云南", "云南省", "yunnan"),
    "陕西": ("陕西", "陕西省", "shaanxi"),
    "甘肃": ("甘肃", "甘肃省", "gansu"),
    "青海": ("青海", "青海省", "qinghai"),
    "台湾": ("台湾", "台湾省", "taiwan"),
    "内蒙古": ("内蒙古", "内蒙古自治区", "inner mongolia", "nei mongol"),
    "广西": ("广西", "广西壮族自治区", "guangxi"),
    "西藏": ("西藏", "西藏自治区", "tibet", "xizang"),
    "宁夏": ("宁夏", "宁夏回族自治区", "ningxia"),
    "新疆": ("新疆", "新疆维吾尔自治区", "xinjiang"),
    "香港": ("香港", "香港特别行政区", "hong kong"),
    "澳门": ("澳门", "澳门特别行政区", "macao", "macau"),
}
PROVINCE_PREFIXES = tuple(
    sorted(
        {
            alias
            for aliases in PROVINCE_ALIASES.values()
            for alias in aliases
            if any("\u4e00" <= character <= "\u9fff" for character in alias)
        },
        key=len,
        reverse=True,
    )
)
PLACE_NAME_SUFFIXES = ("特别行政区", "自治区", "自治州", "地区", "省", "市", "县", "区")
ADMIN_NAME_SUFFIXES = PLACE_NAME_SUFFIXES + ("州", "盟")
ADMIN_ONLY_REMAINDERS = frozenset({"省", "市", "县", "区", "州", "盟", "自治区", "特别行政区", "自治州", "地区"})
PROMINENT_FEATURE_CODES = {"PPLC", "PPLA", "PPLA2", "PPLA3", "MT"}
NOMINATIM_PREFERRED_TYPES = {
    "city", "town", "county", "municipality", "administrative", "region", "state",
    "village", "suburb", "national_park", "mountain_range", "peak",
}
CHINA_COUNTRY_CODES = {"CN", "HK", "MO", "TW"}
CHINA_COUNTRY_NAMES = {"中国", "China", "中华人民共和国", "香港", "澳门", "台湾", "Hong Kong", "Macao", "Taiwan"}

WEATHER_CODE_LABELS = {
    0: "晴",
    1: "大部晴朗",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "雾凇",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "较强毛毛雨",
    56: "轻微冻毛毛雨",
    57: "冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "轻微冻雨",
    67: "冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "小阵雨",
    81: "阵雨",
    82: "强阵雨",
    85: "小阵雪",
    86: "强阵雪",
    95: "雷雨",
    96: "雷雨伴小冰雹",
    99: "雷雨伴强冰雹",
}

_nominatim_lock = threading.Lock()
_nominatim_last_request_at = 0.0


@dataclass(frozen=True)
class PlaceQuery:
    raw: str
    city: str
    admin_hints: tuple[str, ...]


def run(*, context: SkillExecutionContext) -> SkillRunResult:
    """根据城市名查询当前天气和未来几天预报。"""
    inputs = dict(context.inputs)
    city = str(inputs.get("city") or "").strip()
    if not city:
        return SkillRunResult(
            status=SKILL_STATUS_ERROR,
            response_text="请告诉我要查询哪个城市的天气。",
            stop_reason="缺少城市名称",
            inputs=inputs,
            clear_session=True,
        )

    try:
        forecast_days = _normalize_forecast_days(inputs.get("forecast_days"))
        location = _search_location(city)
        forecast = _fetch_forecast(location, forecast_days)
        response = _render_response(location, forecast)
        normalized_inputs = {"city": city, "forecast_days": forecast_days}
        return SkillRunResult(
            status=SKILL_STATUS_SUCCESS,
            response_text=response,
            stop_reason="天气查询完成",
            inputs=normalized_inputs,
            output_text=response,
            observation={
                "provider": "open-meteo",
                "location": location,
                "current": forecast.get("current") or {},
                "daily": forecast.get("daily") or {},
            },
            clear_session=True,
        )
    except httpx.TimeoutException as exc:
        return SkillRunResult(
            status=SKILL_STATUS_ERROR,
            response_text="天气查询失败：天气服务超时，请稍后重试。",
            stop_reason="天气服务调用失败",
            inputs=inputs,
            observation={"error": str(exc), "provider": "open-meteo"},
            clear_session=True,
        )
    except (DailyAgentError, httpx.HTTPError, ValueError, TypeError) as exc:
        return SkillRunResult(
            status=SKILL_STATUS_ERROR,
            response_text=f"天气查询失败：{exc}",
            stop_reason="天气服务调用失败",
            inputs=inputs,
            observation={"error": str(exc), "provider": "open-meteo"},
            clear_session=True,
        )


def _normalize_forecast_days(raw_value: Any) -> int:
    if raw_value in (None, ""):
        return DEFAULT_FORECAST_DAYS
    try:
        value = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise DailyAgentError("预报天数必须是整数。") from exc
    if value < 1 or value > MAX_FORECAST_DAYS:
        raise DailyAgentError(f"预报天数只能是 1 到 {MAX_FORECAST_DAYS} 天。")
    return value


def _search_location(city: str) -> dict[str, Any]:
    place = _parse_place_query(city)
    province_name = _province_only_key(place.city)
    if not place.admin_hints and province_name in PROVINCE_ONLY_NAMES:
        raise DailyAgentError(f"“{city}”是省级地区，请提供具体城市，避免静默匹配到同名乡镇。")

    open_meteo_candidates = _collect_open_meteo_candidates(place)
    location = _pick_open_meteo_location(place, open_meteo_candidates)
    if location is not None:
        return location

    nominatim_location = _search_nominatim(place)
    if nominatim_location is not None:
        return nominatim_location

    if open_meteo_candidates:
        ranked = sorted(
            open_meteo_candidates,
            key=lambda item: _location_score(place.city, item),
            reverse=True,
        )
        if len(ranked) > 1 and _locations_are_ambiguous(place.city, ranked[0], ranked[1]):
            first = _location_name(ranked[0])
            second = _location_name(ranked[1])
            raise DailyAgentError(f"地点“{city}”存在歧义：{first}、{second}。请补充省份或国家。")
    raise DailyAgentError(f"没有找到城市“{city}”，请换一个更完整的地名。")


def _parse_place_query(raw_city: str) -> PlaceQuery:
    text = str(raw_city or "").strip()
    text = re.sub(r"^(中国|中华人民共和国)[\s,，/]*", "", text)
    parts = [part.strip() for part in re.split(r"[,，/|]", text) if part.strip()]
    if len(parts) >= 2:
        return PlaceQuery(raw=raw_city.strip(), city=parts[0], admin_hints=tuple(parts[1:]))

    hints: list[str] = []
    remainder = text
    for prefix in PROVINCE_PREFIXES:
        if remainder.lower().startswith(prefix.lower()) and len(remainder) > len(prefix):
            rest = remainder[len(prefix):].lstrip(" ·-")
            # 北京市 / 吉林市 / 吉林省 / 海南州 不能拆成「北京 + 市」这种残片。
            if not rest or rest in ADMIN_ONLY_REMAINDERS:
                break
            hints.append(_canonical_province(prefix))
            remainder = rest
            break
    prefecture_match = re.match(r"([\u4e00-\u9fff]{1,12}(?:自治州|州|地区|盟))(.+)$", remainder)
    if prefecture_match:
        rest = prefecture_match.group(2).lstrip(" ·-")
        # 杭州市 / 广州市 是城市名本身，不是「杭州 + 市」。
        if rest and rest not in ADMIN_ONLY_REMAINDERS:
            hints.append(prefecture_match.group(1))
            remainder = rest
    city_match = re.search(r"([\u4e00-\u9fff]{1,12}(?:市|县|区))$", remainder)
    city = city_match.group(1) if city_match else remainder
    return PlaceQuery(raw=raw_city.strip(), city=city or text, admin_hints=tuple(hints))


def _canonical_province(value: str) -> str:
    needle = value.strip().lower()
    for canonical, aliases in PROVINCE_ALIASES.items():
        if needle == canonical.lower() or needle in {alias.lower() for alias in aliases}:
            return canonical
    return value.strip()


def _collect_open_meteo_candidates(place: PlaceQuery) -> list[dict[str, Any]]:
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for name in _open_meteo_search_names(place):
        language = "zh" if _contains_chinese(name) else "en"
        for item in _search_open_meteo(name, language=language):
            key = (
                item.get("id"),
                item.get("latitude"),
                item.get("longitude"),
                item.get("name"),
            )
            merged[key] = item
        if _pick_open_meteo_location(
            place,
            list(merged.values()),
            raise_on_ambiguity=False,
            allow_weak_unique=False,
        ) is not None:
            break
    return list(merged.values())


def _open_meteo_search_names(place: PlaceQuery) -> list[str]:
    names: list[str] = []
    city = place.city.strip()
    stripped = _strip_place_suffix(city)
    for candidate in (city, stripped):
        if candidate and candidate not in names:
            names.append(candidate)
    if _contains_chinese(stripped) and stripped and not city.endswith(("市", "县")):
        names.append(f"{stripped}市")
        names.append(f"{stripped}县")
    if not _contains_chinese(stripped):
        apostrophe_name = _ascii_apostrophe_variant(stripped)
        if apostrophe_name:
            names.append(apostrophe_name)
    return names


def _ascii_apostrophe_variant(name: str) -> str:
    compact = re.sub(r"[^A-Za-z]", "", name)
    if "'" in name or "’" in name or len(compact) < 4:
        return ""
    if compact.lower().endswith("an"):
        return f"{compact[:-2]}'an"
    return ""


def _search_open_meteo(name: str, *, language: str) -> list[dict[str, Any]]:
    payload = _request_json(
        GEOCODING_URL,
        params={"name": name, "count": GEOCODING_COUNT, "language": language, "format": "json"},
    )
    results = payload.get("results")
    if not isinstance(results, list):
        return []
    return [item for item in results if isinstance(item, dict)]


def _pick_open_meteo_location(
    place: PlaceQuery,
    candidates: list[dict[str, Any]],
    *,
    raise_on_ambiguity: bool = True,
    allow_weak_unique: bool = True,
) -> dict[str, Any] | None:
    usable = [
        item
        for item in candidates
        if item.get("latitude") is not None
        and item.get("longitude") is not None
        and _candidate_matches_place(place, item)
    ]
    if place.admin_hints:
        hinted = [item for item in usable if _location_matches_admin_hints(item, place.admin_hints)]
        if hinted:
            usable = hinted
        elif usable:
            return None
    if not usable:
        return None

    usable.sort(key=lambda item: _location_score(place.city, item), reverse=True)
    prominent = [item for item in usable if _is_prominent_location(item)]
    pool = prominent or (_unique_exact_matches(place.city, usable) if allow_weak_unique else [])
    if not pool:
        return None
    pool.sort(key=lambda item: _location_score(place.city, item), reverse=True)
    if (
        raise_on_ambiguity
        and len(pool) > 1
        and _locations_are_ambiguous(place.city, pool[0], pool[1])
    ):
        first = _location_name(pool[0])
        second = _location_name(pool[1])
        raise DailyAgentError(f"地点“{place.raw}”存在歧义：{first}、{second}。请补充省份或国家。")
    return pool[0]


def _unique_exact_matches(city: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    exact = [item for item in candidates if _names_equal(city, str(item.get("name") or ""))]
    if len(exact) == 1:
        return exact
    return []


def _candidate_matches_place(place: PlaceQuery, location: dict[str, Any]) -> bool:
    if _contains_chinese(place.raw) and not _is_china_location(location):
        return False
    return _names_equal(place.city, str(location.get("name") or "")) or _is_prominent_location(location) and (
        _normalize_place_name(place.city) in _normalize_place_name(str(location.get("name") or ""))
        or _normalize_place_name(str(location.get("name") or "")) in _normalize_place_name(place.city)
    )


def _is_china_location(location: dict[str, Any]) -> bool:
    country_code = str(location.get("country_code") or "").upper()
    if country_code:
        return country_code in CHINA_COUNTRY_CODES
    country = str(location.get("country") or "").strip()
    return not country or country in CHINA_COUNTRY_NAMES


def _is_prominent_location(location: dict[str, Any]) -> bool:
    feature_code = str(location.get("feature_code") or "").upper()
    if feature_code in PROMINENT_FEATURE_CODES:
        return True
    return _safe_int(location.get("population")) >= 500_000


def _location_matches_admin_hints(location: dict[str, Any], admin_hints: tuple[str, ...]) -> bool:
    haystacks = [
        str(location.get("admin1") or ""),
        str(location.get("admin2") or ""),
        str(location.get("admin3") or ""),
        str(location.get("country") or ""),
        str(location.get("name") or ""),
    ]
    normalized_haystacks = [_normalize_admin_text(item) for item in haystacks if item]
    for hint in admin_hints:
        aliases = _admin_hint_aliases(hint)
        if not any(alias and alias in haystack for alias in aliases for haystack in normalized_haystacks):
            return False
    return True


def _admin_hint_aliases(hint: str) -> set[str]:
    canonical = _canonical_province(hint)
    aliases = {canonical, hint, *PROVINCE_ALIASES.get(canonical, ())}
    return {_normalize_admin_text(alias) for alias in aliases if alias}


def _normalize_admin_text(value: str) -> str:
    text = str(value or "").strip().lower()
    for suffix in ADMIN_NAME_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)]
            break
    return text.replace("'", "").replace("’", "").replace(" ", "")


def _search_nominatim(place: PlaceQuery) -> dict[str, Any] | None:
    queries = [place.raw]
    composed = "".join([*place.admin_hints, place.city])
    if composed and composed not in queries:
        queries.append(composed)
    if place.city not in queries:
        queries.append(place.city)

    for query in queries:
        results = _request_nominatim(query)
        location = _pick_nominatim_location(place, results)
        if location is not None:
            return location
    return None


def _request_nominatim(query: str) -> list[dict[str, Any]]:
    global _nominatim_last_request_at
    with _nominatim_lock:
        wait_seconds = NOMINATIM_MIN_INTERVAL_SECONDS - (time.monotonic() - _nominatim_last_request_at)
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        payload = _request_payload(
            NOMINATIM_URL,
            params={
                "q": query,
                "format": "json",
                "limit": 5,
                "accept-language": "zh",
                "addressdetails": 1,
            },
        )
        _nominatim_last_request_at = time.monotonic()
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def _pick_nominatim_location(place: PlaceQuery, results: list[dict[str, Any]]) -> dict[str, Any] | None:
    ranked: list[tuple[int, dict[str, Any]]] = []
    for item in results:
        location = _nominatim_to_location(item)
        if location is None:
            continue
        if _contains_chinese(place.raw) and not _is_china_location(location):
            continue
        if place.admin_hints and not _location_matches_admin_hints(location, place.admin_hints):
            display_name = _normalize_admin_text(str(item.get("display_name") or ""))
            if not any(alias in display_name for hint in place.admin_hints for alias in _admin_hint_aliases(hint)):
                continue
        score = 0
        addresstype = str(item.get("addresstype") or item.get("type") or "").lower()
        if addresstype in NOMINATIM_PREFERRED_TYPES:
            score += 20
        if addresstype in {"city", "county", "administrative", "region"}:
            score += 15
        if _names_equal(place.city, str(location.get("name") or "")):
            score += 30
        ranked.append((score, location))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked[0][1]


def _nominatim_to_location(item: dict[str, Any]) -> dict[str, Any] | None:
    try:
        latitude = float(item.get("lat"))
        longitude = float(item.get("lon"))
    except (TypeError, ValueError):
        return None
    address = item.get("address") if isinstance(item.get("address"), dict) else {}
    country_code = str(address.get("country_code") or "").upper()
    return {
        "name": str(item.get("name") or address.get("city") or address.get("town") or address.get("county") or "").strip(),
        "latitude": latitude,
        "longitude": longitude,
        "country": address.get("country") or "",
        "country_code": country_code,
        "admin1": address.get("state") or address.get("region") or "",
        "admin2": address.get("city") or address.get("county") or address.get("town") or "",
        "feature_code": str(item.get("addresstype") or item.get("type") or "").upper(),
        "population": 0,
        "provider": "nominatim",
    }


def _location_score(city: str, location: dict[str, Any]) -> tuple[int, int]:
    query = _normalize_place_name(city)
    name = _normalize_place_name(str(location.get("name") or ""))
    score = 0
    if name == query:
        score += 100
    elif query and (query in name or name in query):
        score += 20
    if _is_china_location(location) and _contains_chinese(city):
        score += 25
    feature_code = str(location.get("feature_code") or "").upper()
    if feature_code in {"PPLC", "PPLA"}:
        score += 30
    elif feature_code.startswith("PPLA"):
        score += 25
    elif feature_code.startswith("PPL"):
        score += 10
    elif feature_code == "MT":
        score += 20
    population = _safe_int(location.get("population"))
    if population >= 1_000_000:
        score += 20
    elif population >= 100_000:
        score += 10
    return score, population


def _locations_are_ambiguous(city: str, first: dict[str, Any], second: dict[str, Any]) -> bool:
    first_score = _location_score(city, first)[0]
    second_score = _location_score(city, second)[0]
    if first_score - second_score >= 20:
        return False
    first_region = (first.get("country_code"), first.get("admin1"), first.get("admin2"))
    second_region = (second.get("country_code"), second.get("admin1"), second.get("admin2"))
    return first_region != second_region


def _names_equal(left: str, right: str) -> bool:
    return bool(_normalize_place_name(left)) and _normalize_place_name(left) == _normalize_place_name(right)


def _normalize_place_name(value: str) -> str:
    text = _strip_place_suffix(str(value or "").strip()).lower()
    return text.replace("'", "").replace("’", "")


def _province_only_key(value: str) -> str:
    text = str(value or "").strip()
    for suffix in ("特别行政区", "自治区", "省"):
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


def _strip_place_suffix(value: str) -> str:
    text = str(value or "").strip()
    for suffix in PLACE_NAME_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


def _contains_chinese(value: str) -> bool:
    return any("\u4e00" <= character <= "\u9fff" for character in value)


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _fetch_forecast(location: dict[str, Any], forecast_days: int) -> dict[str, Any]:
    return _request_json(
        FORECAST_URL,
        params={
            "latitude": location["latitude"],
            "longitude": location["longitude"],
            "current": ",".join(
                [
                    "temperature_2m",
                    "apparent_temperature",
                    "relative_humidity_2m",
                    "precipitation",
                    "weather_code",
                    "wind_speed_10m",
                ]
            ),
            "daily": ",".join(
                [
                    "weather_code",
                    "temperature_2m_max",
                    "temperature_2m_min",
                    "precipitation_probability_max",
                ]
            ),
            "timezone": "auto",
            "forecast_days": forecast_days,
        },
    )


def _request_json(url: str, *, params: dict[str, Any]) -> dict[str, Any]:
    payload = _request_payload(url, params=params)
    if not isinstance(payload, dict):
        raise DailyAgentError("天气服务返回了无法识别的数据。")
    if payload.get("error"):
        raise DailyAgentError(str(payload.get("reason") or "天气服务返回错误。"))
    return payload


def _request_payload(url: str, *, params: dict[str, Any]) -> Any:
    # 统一设置短超时，避免第三方天气服务异常时拖住整个 Agent 循环。
    last_error: Exception | None = None
    for attempt in range(REQUEST_RETRY_COUNT):
        try:
            with httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=True) as client:
                response = client.get(url, params=params, headers={"User-Agent": USER_AGENT})
                response.raise_for_status()
                return response.json()
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            last_error = exc
            if attempt + 1 >= REQUEST_RETRY_COUNT:
                raise
    if last_error is not None:
        raise last_error
    raise DailyAgentError("天气服务返回了无法识别的数据。")


def _render_response(location: dict[str, Any], forecast: dict[str, Any]) -> str:
    current = forecast.get("current") if isinstance(forecast.get("current"), dict) else {}
    daily = forecast.get("daily") if isinstance(forecast.get("daily"), dict) else {}
    location_name = _location_name(location)
    current_label = _weather_label(current.get("weather_code"))

    lines = [
        f"### {location_name}天气",
        "",
        (
            f"当前 **{current_label}，{_number(current.get('temperature_2m'))}°C**，"
            f"体感 {_number(current.get('apparent_temperature'))}°C，"
            f"湿度 {_number(current.get('relative_humidity_2m'))}%，"
            f"风速 {_number(current.get('wind_speed_10m'))} km/h。"
        ),
    ]

    dates = _as_list(daily.get("time"))
    codes = _as_list(daily.get("weather_code"))
    maximums = _as_list(daily.get("temperature_2m_max"))
    minimums = _as_list(daily.get("temperature_2m_min"))
    rain_probabilities = _as_list(daily.get("precipitation_probability_max"))
    if dates:
        lines.extend(["", "#### 预报"])
        for index, date in enumerate(dates):
            lines.append(
                f"- {date}：{_weather_label(_item(codes, index))}，"
                f"{_number(_item(minimums, index))}～{_number(_item(maximums, index))}°C，"
                f"最高降水概率 {_number(_item(rain_probabilities, index))}%"
            )
    lines.extend(
        [
            "",
            f"解析坐标：{_number(location.get('latitude'))}, {_number(location.get('longitude'))}",
            "数据来源：Open-Meteo，天气会随模型更新而变化。",
        ]
    )
    return "\n".join(lines)


def _location_name(location: dict[str, Any]) -> str:
    names = [location.get("country"), location.get("admin1"), location.get("name")]
    compact = [str(item).strip() for item in names if str(item or "").strip()]
    # 城市名有时和省级行政区同名，去重后显示更自然。
    return " · ".join(dict.fromkeys(compact)) or "所选城市"


def _weather_label(raw_code: Any) -> str:
    try:
        code = int(raw_code)
    except (TypeError, ValueError):
        return "天气状况未知"
    return WEATHER_CODE_LABELS.get(code, f"天气代码 {code}")


def _number(value: Any) -> str:
    if value is None:
        return "--"
    if isinstance(value, float):
        return f"{value:.1f}".rstrip("0").rstrip(".")
    return str(value)


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _item(values: list[Any], index: int) -> Any:
    return values[index] if index < len(values) else None

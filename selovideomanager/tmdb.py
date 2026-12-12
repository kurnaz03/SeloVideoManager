import json
import time

from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import get_db


class TMDBError(Exception):
    pass


DEFAULT_LANGUAGE = "tr-TR"
_LANGUAGE_OPTIONS_CACHE = {"loaded_at": 0.0, "display_language": "", "options": []}


def get_tmdb_api_key():
    row = get_db().execute(
        "SELECT value FROM app_setting WHERE key = ?", ("tmdb_api_key",)
    ).fetchone()
    return row["value"] if row else ""


def get_tmdb_language():
    row = get_db().execute(
        "SELECT value FROM app_setting WHERE key = ?", ("tmdb_language",)
    ).fetchone()
    return row["value"] if row and row["value"] else DEFAULT_LANGUAGE


def tmdb_request(path, params=None, api_key=None):
    key = api_key or get_tmdb_api_key()
    if not key:
        raise TMDBError("Önce Ayarlar sayfasına TMDB API anahtarını kaydedin.")

    query = dict(params or {})
    normalized_path = path.strip("/")
    if normalized_path != "configuration" and not normalized_path.startswith("configuration/"):
        query["language"] = get_tmdb_language()
    query["api_key"] = key
    url = "https://api.themoviedb.org/3/" + normalized_path + "?" + urlencode(query)
    req = Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "SeloVideoManager/1.2.0"},
    )
    try:
        with urlopen(req, timeout=12) as response:
            return json.loads(response.read(2 * 1024 * 1024).decode("utf-8"))
    except HTTPError as error:
        if error.code == 401:
            raise TMDBError("TMDB API anahtarı geçersiz veya yetkisiz.") from error
        if error.code == 404:
            raise TMDBError("TMDB'de istenen dizi bulunamadı.") from error
        raise TMDBError(f"TMDB isteği başarısız oldu (HTTP {error.code}).") from error
    except (URLError, TimeoutError, json.JSONDecodeError) as error:
        raise TMDBError("TMDB'ye bağlanılamadı. Sunucu internet bağlantısını kontrol edin.") from error


def get_tmdb_language_options(api_key=None):
    key = api_key or get_tmdb_api_key()
    if not key:
        return []

    display_language = get_tmdb_language()
    now = time.monotonic()
    cached = _LANGUAGE_OPTIONS_CACHE
    if (
        cached["options"]
        and cached["display_language"] == display_language
        and now - cached["loaded_at"] < 3600
    ):
        return list(cached["options"])

    locales = tmdb_request("configuration/primary_translations", api_key=key)
    languages = tmdb_request(
        "configuration/languages",
        {"language": display_language},
        api_key=key,
    )
    countries = tmdb_request(
        "configuration/countries",
        {"language": display_language},
        api_key=key,
    )

    language_map = {
        item.get("iso_639_1"): item
        for item in languages
        if item.get("iso_639_1")
    }
    country_map = {
        item.get("iso_3166_1"): item
        for item in countries
        if item.get("iso_3166_1")
    }
    options = []
    for locale in locales if isinstance(locales, list) else []:
        if not isinstance(locale, str) or "-" not in locale:
            continue
        language_code, country_code = locale.split("-", 1)
        language = language_map.get(language_code, {})
        country = country_map.get(country_code, {})
        language_name = language.get("name") or language.get("english_name") or language_code
        country_name = country.get("native_name") or country.get("english_name") or country_code
        options.append({
            "code": locale,
            "label": f"{language_name} — {country_name} ({locale})",
        })
    options.sort(key=lambda item: (item["label"].casefold(), item["code"]))
    if not options:
        raise TMDBError("TMDB desteklenen dil listesi boş döndü.")

    _LANGUAGE_OPTIONS_CACHE.update({
        "loaded_at": now,
        "display_language": display_language,
        "options": options,
    })
    return list(options)

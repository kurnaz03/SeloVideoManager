import json

from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import get_db


class TMDBError(Exception):
    pass


def get_tmdb_api_key():
    row = get_db().execute(
        "SELECT value FROM app_setting WHERE key = ?", ("tmdb_api_key",)
    ).fetchone()
    return row["value"] if row else ""


def tmdb_request(path, params=None, api_key=None):
    key = api_key or get_tmdb_api_key()
    if not key:
        raise TMDBError("Önce Ayarlar sayfasına TMDB API anahtarını kaydedin.")

    query = dict(params or {})
    query["api_key"] = key
    url = "https://api.themoviedb.org/3/" + path.lstrip("/") + "?" + urlencode(query)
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

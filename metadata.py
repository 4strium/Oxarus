import logging

import httpx
from fastapi import HTTPException

log = logging.getLogger(__name__)
_tmdb_cache: dict[str, dict[str, str]] = {}
_TMDB_API_BASE = "https://api.themoviedb.org/3"


async def _tmdb_request(
    endpoint: str,
    params: dict[str, str],
    api_key: str,
) -> httpx.Response:
    if not api_key:
        raise HTTPException(
            500,
            "tmdb_api_key is missing — set the TMDB_API_KEY environment variable",
        )

    headers: dict[str, str] = {}
    request_params = dict(params)
    if len(api_key) > 40:
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        request_params["api_key"] = api_key

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{_TMDB_API_BASE}/{endpoint}",
                params=request_params,
                headers=headers,
            )
    except httpx.HTTPError as exc:
        log.warning(
            "TMDB GET /3/%s failed error_type=%s",
            endpoint,
            type(exc).__name__,
        )
        raise HTTPException(502, "TMDB is unreachable") from None

    log.info("TMDB GET /3/%s status=%d", endpoint, response.status_code)
    return response


async def tmdb_lookup(
    tmdb_id: str, ctype: str, tmdb_api_key: str, tmdb_language: str
) -> dict[str, str]:
    """Return title and IMDb ID for a TMDB movie or series ID."""
    ctype = "movie" if ctype == "movie" else "tv"
    cache_key = f"{ctype}:{tmdb_id}"
    if cache_key in _tmdb_cache:
        return _tmdb_cache[cache_key]

    response = await _tmdb_request(
        f"{ctype}/{tmdb_id}",
        {"append_to_response": "external_ids", "language": tmdb_language},
        tmdb_api_key,
    )
    if response.status_code == 404:
        raise HTTPException(404, f"TMDB {ctype} {tmdb_id} was not found")
    if response.status_code >= 400:
        raise HTTPException(502, f"TMDB returned {response.status_code}")

    data = response.json()
    imdb_id = data.get("imdb_id") or (data.get("external_ids") or {}).get("imdb_id")
    if not imdb_id:
        raise HTTPException(404, f"No IMDb ID for TMDB {ctype} {tmdb_id}")

    title = data.get("title") or data.get("name") or imdb_id
    date = data.get("release_date") or data.get("first_air_date") or ""
    if date[:4].isdigit():
        title = f"{title} ({date[:4]})"

    result = {"imdb_id": imdb_id, "title": title}
    _tmdb_cache[cache_key] = result
    return result


async def tmdb_lookup_by_imdb(
    imdb_id: str, ctype: str, tmdb_api_key: str, tmdb_language: str
) -> dict[str, str]:
    """Return title and TMDB ID for an IMDb movie or series ID."""
    ctype = "tv" if ctype in ("tv", "series", "show") else "movie"
    cache_key = f"{ctype}:imdb:{imdb_id}"
    if cache_key in _tmdb_cache:
        return _tmdb_cache[cache_key]

    response = await _tmdb_request(
        f"find/{imdb_id}",
        {"external_source": "imdb_id", "language": tmdb_language},
        tmdb_api_key,
    )
    if response.status_code >= 400:
        raise HTTPException(502, f"TMDB returned {response.status_code}")

    data = response.json()
    results = data.get("movie_results") if ctype == "movie" else data.get("tv_results")
    if not results or not results[0].get("id"):
        raise HTTPException(404, f"No TMDB {ctype} for IMDb ID {imdb_id}")

    first = results[0]
    title = first.get("title") or first.get("name") or imdb_id
    result = {"tmdb_id": str(first["id"]), "title": title}
    _tmdb_cache[cache_key] = result
    return result


import httpx
from fastapi import HTTPException

_tmdb_cache: dict[str, dict] = {}

async def tmdb_lookup(tmdb_id: str, ctype: str, tmdb_api_key: str, tmdb_language: str) -> dict:
    """Return {"imdb_id", "title"} for a TMDB ID (movie or series)."""
    cache_key = f"{ctype}:{tmdb_id}"
    if cache_key in _tmdb_cache:
        return _tmdb_cache[cache_key]

    if not tmdb_api_key:
        raise HTTPException(500, "tmdb_api_key is missing — set the TMDB_API_KEY environment variable")

    headers: dict[str, str] = {}
    params = {"append_to_response": "external_ids", "language": tmdb_language}
    if len(tmdb_api_key) > 40:  # v4 token (Bearer)
        headers["Authorization"] = f"Bearer {tmdb_api_key}"
    else:  # v3 key
        params["api_key"] = tmdb_api_key

    url = f"https://api.themoviedb.org/3/{'movie' if ctype == 'movie' else 'tv'}/{tmdb_id}"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(url, params=params, headers=headers)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"TMDB is unreachable: {e}") from e

    if r.status_code == 404:
        raise HTTPException(404, f"TMDB {ctype} {tmdb_id} was not found")
    if r.status_code >= 400:
        raise HTTPException(502, f"TMDB returned {r.status_code}")

    data = r.json()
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


async def tmdb_lookup_by_imdb(imdb_id: str, ctype: str, tmdb_api_key: str, tmdb_language: str) -> dict:
    """Return {"tmdb_id", "title"} for an IMDb ID (movie or series)."""
    ctype = "tv" if ctype in ("tv", "series", "show") else "movie"
    cache_key = f"{ctype}:imdb:{imdb_id}"
    if cache_key in _tmdb_cache:
        return _tmdb_cache[cache_key]
    if not tmdb_api_key:
        raise HTTPException(500, "tmdb_api_key is missing — set the TMDB_API_KEY environment variable")
    headers: dict[str, str] = {}
    params: dict[str, str] = {"external_source": "imdb_id", "language": tmdb_language}
    if len(tmdb_api_key) > 40:
        headers["Authorization"] = f"Bearer {tmdb_api_key}"
    else:
        params["api_key"] = tmdb_api_key
    url = f"https://api.themoviedb.org/3/find/{imdb_id}"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(url, params=params, headers=headers)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"TMDB is unreachable: {e}") from e
    if r.status_code >= 400:
        raise HTTPException(502, f"TMDB returned {r.status_code}")
    data = r.json()
    results = data.get("movie_results") if ctype == "movie" else data.get("tv_results")
    if not results:
        raise HTTPException(404, f"No TMDB {ctype} for IMDb ID {imdb_id}")
    first = results[0]
    if not first.get("id"):
        raise HTTPException(404, f"No TMDB {ctype} for IMDb ID {imdb_id}")
    title = first.get("title") or first.get("name") or imdb_id
    result = {"tmdb_id": str(first["id"]), "title": title}
    _tmdb_cache[cache_key] = result
    return result
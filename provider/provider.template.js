/**
 * Oxarus per-provider plugin for Nuvio.
 *
 * File generated dynamically by server.py from config.json
 * (the __XXX__ values are injected per provider).
 *
 * Written as Promise chains only because Hermes does not support the
 * newer function syntax in dynamically loaded plugin code.
 *
 * Flow: getStreams() only checks availability through the server's
 * per-provider endpoint. The server captures an HLS playlist (capture only,
 * no download) and returns a pending stream pointing at /play/... ;
 * capturing or downloading from this provider starts only when the user
 * selects that stream.
 */

var BASE_URL = __BASE_URL__;
var API_KEY = __API_KEY__;
var PROVIDER_ID = __PROVIDER_ID__;
var PROVIDER_NAME = __PROVIDER_NAME__;
var AVAILABILITY_ENDPOINT = __AVAILABILITY_ENDPOINT__;
var TAG = "[Oxarus:" + PROVIDER_ID + "]";

function isSeries(mediaType) {
    return mediaType === "tv" || mediaType === "series";
}

function buildUrl(tmdbId, mediaType, season, episode) {
    var url = BASE_URL + AVAILABILITY_ENDPOINT +
        "?tmdb_id=" + encodeURIComponent(String(tmdbId)) +
        "&type=" + (isSeries(mediaType) ? "tv" : "movie");

    if (isSeries(mediaType)) {
        url += "&season=" + encodeURIComponent(String(season)) +
               "&episode=" + encodeURIComponent(String(episode));
    }
    if (API_KEY) {
        url += "&key=" + encodeURIComponent(API_KEY);
    }
    return url;
}

function fetchJson(url) {
    return fetch(url, { headers: { "Accept": "application/json" } })
        .then(function (res) {
            if (!res.ok) {
                return res.text().then(function (body) {
                    throw new Error("HTTP " + res.status + " " + String(body).slice(0, 200));
                });
            }
            return res.json();
        });
}

/**
 * Entry point called by Nuvio.
 * @param {string} tmdbId
 * @param {string} mediaType - "movie" | "tv"
 * @param {number} season
 * @param {number} episode
 */
function getStreams(tmdbId, mediaType, season, episode) {
    console.log(TAG + " Request: " + mediaType + " " + tmdbId +
        (isSeries(mediaType) ? " S" + season + "E" + episode : ""));

    if (!tmdbId) {
        return Promise.resolve([]);
    }
    if (isSeries(mediaType) && (season == null || episode == null)) {
        return Promise.resolve([]);
    }

    return fetchJson(buildUrl(tmdbId, mediaType, season, episode))
        .then(function (data) {
            if (!data || data.available !== true) {
                return [];
            }
            return data.streams || [];
        })
        .catch(function (error) {
            console.error(TAG + " Error: " + error.message);
            return [];
        });
}

module.exports = { getStreams: getStreams };

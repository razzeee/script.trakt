import json
import re
import sys
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest


class WindowXMLDialog:
    pass


xbmc_mock = mock.Mock()
sys.modules["xbmc"] = xbmc_mock
xbmcgui_mock = mock.Mock()
xbmcgui_mock.WindowXMLDialog = WindowXMLDialog
sys.modules["xbmcgui"] = xbmcgui_mock
xbmcaddon_mock = mock.Mock()
xbmcaddon_mock.Addon.return_value.getAddonInfo.return_value = "3.8.2"
sys.modules["xbmcaddon"] = xbmcaddon_mock

from resources.lib import kodiUtilities, traktapi, utilities
from resources.lib.sync import Sync
from resources.lib.traktapi import TraktClient, TraktObject, TraktSeason, traktAPI


@pytest.fixture
def episode_sync(monkeypatch):
    monkeypatch.setattr(utilities, "tzlocal", utilities.tzutc)
    settings = {
        "trakt_episode_playcount": "true",
        "sync_on_update": "true",
        "show_sync_notifications": "true",
    }
    strings = (
        Path(__file__).resolve().parents[1]
        / "resources/language/resource.language.en_us/strings.po"
    ).read_text(encoding="utf-8")
    localized = dict(
        re.findall(r'^msgctxt "#(\d+)"\nmsgid "([^"\n]*)"$', strings, re.MULTILINE)
    )
    monkeypatch.setattr(
        kodiUtilities,
        "__addon__",
        SimpleNamespace(
            getSetting=lambda key: settings.get(key, ""),
            getLocalizedString=lambda key: (
                "" if key in (32192, 32193) else localized[str(key)]
            ),
        ),
    )
    notifications = []
    monkeypatch.setattr(
        kodiUtilities,
        "xbmcgui",
        SimpleNamespace(
            Dialog=lambda: SimpleNamespace(
                notification=lambda title, message, *_: notifications.append(
                    (title, message)
                )
            ),
            Window=lambda _: SimpleNamespace(getProperty=lambda _: ""),
        ),
    )

    def kodi_rpc(raw):
        request = json.loads(raw)
        if request["method"] == "VideoLibrary.GetTVShows":
            result = {
                "limits": {"total": 53},
                "tvshows": [
                    {
                        "label": f"Show {number}",
                        "title": f"Show {number}",
                        "year": 2025,
                        "tvshowid": number,
                        "uniqueid": {"tvdb": str(number)},
                    }
                    for number in range(1, 54)
                ],
            }
        else:
            assert request["method"] == "VideoLibrary.GetEpisodes"
            number = request["params"]["tvshowid"]
            result = {
                "episodes": [
                    {
                        "label": "Episode 1",
                        "season": 1,
                        "episode": 1,
                        "episodeid": number,
                        "playcount": int(number != 53),
                        "lastplayed": "2026-12-09 12:00:00" if number != 53 else "",
                        "file": f"/library/Show {number}/S01E01.mkv",
                    }
                ],
            }
        return json.dumps({"result": result})

    monkeypatch.setattr(kodiUtilities, "xbmc", SimpleNamespace(executeJSONRPC=kodi_rpc))
    return settings, notifications


@pytest.fixture
def trakt_server(monkeypatch):
    clock = 0.0

    def sleep(seconds):
        nonlocal clock
        clock += seconds

    monkeypatch.setattr(
        traktapi, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep)
    )

    requests = []
    responses = {}

    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length)) if length else None
            requests.append((self.command, self.path, payload, clock))
            available = responses.get(self.path, [])
            status, headers, data = available.pop(0) if available else (404, {}, None)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        do_GET = respond
        do_POST = respond

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        thread.start()
        try:
            api = traktAPI.__new__(traktAPI)
            api.client = TraktClient("id", "secret", "ua")
            api.client.api_url = f"http://127.0.0.1:{server.server_port}"
            api.authorization = {"access_token": "example"}
            yield api, requests, responses
        finally:
            server.shutdown()
            thread.join()


def test_episode_sync_batches_missing_watches_and_honors_retry_after(
    episode_sync, trakt_server
):
    settings, notifications = episode_sync
    settings["add_episodes_to_trakt"] = "true"
    api, requests, responses = trakt_server
    responses.update(
        {
            "/sync/collection/shows?page=1&limit=100": [(200, {}, [])],
            "/sync/watched/shows?page=1&limit=100&extended=progress": [
                (
                    200,
                    {},
                    [
                        {
                            "show": {
                                "title": "Show 1",
                                "ids": {"tvdb": 1},
                                "year": 2025,
                            },
                            "seasons": [
                                {"number": 1, "episodes": [{"number": 1, "plays": 1}]}
                            ],
                        }
                    ],
                )
            ],
            "/sync/collection": [
                (201, {}, {"added": {"episodes": 50}}),
                (201, {}, {"added": {"episodes": 3}}),
            ],
            "/sync/history": [
                (429, {"Retry-After": "3"}, {}),
                (201, {}, {"added": {"episodes": 50}}),
                (201, {}, {"added": {"episodes": 1}}),
            ],
        }
    )

    Sync(api=api, library="episodes").sync()

    writes = [
        (path, payload, sent_at)
        for method, path, payload, sent_at in requests
        if method == "POST"
    ]
    assert [path for path, _, _ in writes] == ["/sync/collection"] * 2 + [
        "/sync/history"
    ] * 3
    assert writes[2][1] == writes[3][1]
    assert [sent_at for _, _, sent_at in writes] == [0, 1, 2, 5, 6]
    batches = [payload["shows"] for _, payload, _ in writes[3:]]
    assert [len(batch) for batch in batches] == [50, 1]
    assert {int(show["ids"]["tvdb"]) for batch in batches for show in batch} == set(
        range(2, 53)
    )
    for batch in batches:
        for show in batch:
            (season,) = show["seasons"]
            (episode,) = season["episodes"]
            assert (season["number"], episode["number"]) == (1, 1)
            assert episode["watched_at"] == "2026-12-09 12:00:00+00:00"
    assert [message for _, message in notifications] == [
        "Sync started",
        "Sync complete",
    ]


def test_episode_sync_stops_when_a_later_watched_page_fails(episode_sync, trakt_server):
    settings, notifications = episode_sync
    settings["add_episodes_to_trakt"] = "true"
    api, requests, responses = trakt_server
    responses.update(
        {
            "/sync/collection/shows?page=1&limit=100": [(200, {}, [])],
            "/sync/watched/shows?page=1&limit=100&extended=progress": [
                (200, {"X-Pagination-Page-Count": "2"}, [])
            ],
            "/sync/watched/shows?page=2&limit=100&extended=progress": [
                (429, {}, {}),
                (429, {}, {}),
            ],
        }
    )

    Sync(api=api, library="episodes").sync()

    assert [(method, path) for method, path, _, _ in requests] == [
        ("GET", "/sync/collection/shows?page=1&limit=100"),
        ("GET", "/sync/watched/shows?page=1&limit=100&extended=progress"),
        ("GET", "/sync/watched/shows?page=2&limit=100&extended=progress"),
        ("GET", "/sync/watched/shows?page=2&limit=100&extended=progress"),
    ]
    assert requests[-1][3] > requests[-2][3]
    assert notifications[-1] == (
        "Trakt rate limit (HTTP 429)",
        "Reading episode watch history failed. Try again later.",
    )
    assert len(notifications) == 2


def test_episode_sync_reports_a_retry_after_longer_than_the_automatic_wait(
    episode_sync, trakt_server
):
    _, notifications = episode_sync
    api, requests, responses = trakt_server
    path = "/sync/collection/shows?page=1&limit=100"
    responses[path] = [(429, {"Retry-After": "381"}, {})]

    Sync(api=api, library="episodes").sync()

    assert [(method, target) for method, target, _, _ in requests] == [
        ("GET", path),
    ]
    assert notifications[-1] == (
        "Trakt rate limit (HTTP 429)",
        "Reading the TV collection failed. Try again in 6m 21s.",
    )


@pytest.mark.parametrize(
    ("status", "attempts", "title", "guidance"),
    [
        (429, 2, "Trakt rate limit (HTTP 429)", "Try again later."),
        (500, 1, "Trakt sync failed (HTTP 500)", "Check the Kodi log for details."),
    ],
)
def test_episode_sync_stops_after_a_failed_history_batch(
    episode_sync, trakt_server, status, attempts, title, guidance
):
    _, notifications = episode_sync
    api, requests, responses = trakt_server
    responses.update(
        {
            "/sync/collection/shows?page=1&limit=100": [(200, {}, [])],
            "/sync/watched/shows?page=1&limit=100&extended=progress": [(200, {}, [])],
            "/sync/history": [(status, {}, {})] * attempts,
        }
    )

    Sync(api=api, library="episodes").sync()

    writes = [
        (path, payload) for method, path, payload, _ in requests if method == "POST"
    ]
    assert len(writes) == attempts
    assert all(
        path == "/sync/history" and payload == writes[0][1] for path, payload in writes
    )
    assert notifications[-1] == (title, f"Uploading watch history failed. {guidance}")
    assert len(notifications) == 2


def test_trakt_object_exposes_legacy_contract():
    item = TraktObject(
        {
            "title": "Example Show",
            "ids": {"trakt": 1, "tvdb": 2},
            "seasons": [
                {
                    "number": 1,
                    "episodes": [{"number": 2, "title": "Episode"}],
                }
            ],
        }
    )

    assert item.title == "Example Show"
    assert dict(item.keys) == {"trakt": 1, "tvdb": 2}
    assert item.to_dict()["title"] == "Example Show"
    assert item.episodes[2].title == "Episode"
    assert item.episodes[2].season == 1


def test_merge_movie_sync_payloads_preserves_object_shape():
    api = traktAPI.__new__(traktAPI)
    store = {}

    api._merge_object(
        store,
        {
            "collected_at": "2024-01-01",
            "movie": {"title": "Movie", "ids": {"trakt": 1}},
        },
        "movie",
        ("collected_at",),
    )
    api._merge_object(
        store,
        {"plays": 2, "movie": {"title": "Movie", "ids": {"trakt": 1}}},
        "movie",
        ("plays",),
    )

    movie = store[1]
    assert movie.to_dict()["collected_at"] == "2024-01-01"
    assert movie.to_dict()["plays"] == 2


def test_merge_movie_collection_payload_preserves_legacy_defaults():
    api = traktAPI.__new__(traktAPI)
    store = {}

    api._merge_object(
        store,
        {
            "collected_at": "2024-01-01",
            "movie": {"title": "Movie", "year": 2024, "ids": {"trakt": 1}},
        },
        "movie",
        ("collected_at",),
    )

    movie = store[1].to_dict()
    assert movie["collected"] == 1
    assert movie["watched"] == 0
    assert movie["plays"] == 0
    assert movie["in_watchlist"] == 0
    assert movie["progress"] is None
    assert movie["last_watched_at"] is None
    assert movie["paused_at"] is None


def test_merge_movie_watched_payload_preserves_legacy_defaults():
    api = traktAPI.__new__(traktAPI)
    store = {}

    api._merge_object(
        store,
        {"plays": 2, "movie": {"title": "Movie", "ids": {"trakt": 1}}},
        "movie",
        ("plays",),
    )

    movie = store[1].to_dict()
    assert movie["watched"] == 1
    assert movie["collected"] == 0
    assert movie["plays"] == 2
    assert movie["in_watchlist"] == 0
    assert movie["progress"] is None
    assert movie["collected_at"] is None
    assert movie["paused_at"] is None


def test_collected_only_trakt_movie_does_not_break_watched_compare():
    api = traktAPI.__new__(traktAPI)
    store = {}

    api._merge_object(
        store,
        {
            "collected_at": "2024-01-01",
            "movie": {"title": "Movie", "year": 2024, "ids": {"trakt": 1}},
        },
        "movie",
        ("collected_at",),
    )

    kodi_movies = [
        {
            "title": "Movie",
            "year": 2024,
            "ids": {"trakt": 1},
            "watched": 1,
            "plays": 1,
            "movieid": 10,
        }
    ]
    trakt_movies = [movie.to_dict() for movie in store.values()]

    assert (
        utilities.compareMovies(kodi_movies, trakt_movies, True, watched=True)
        == kodi_movies
    )


def test_merge_show_payloads_merges_nested_episodes():
    api = traktAPI.__new__(traktAPI)
    store = {}

    api._merge_show(
        store,
        {
            "show": {"title": "Show", "ids": {"trakt": 1}},
            "seasons": [
                {"number": 1, "episodes": [{"number": 2, "collected_at": "now"}]}
            ],
        },
        (),
    )
    api._merge_show(
        store,
        {
            "show": {"title": "Show", "ids": {"trakt": 1}},
            "seasons": [{"number": 1, "episodes": [{"number": 2, "plays": 3}]}],
        },
        (),
    )

    episode = store[1].to_dict()["seasons"][0]["episodes"][0]
    assert episode["collected_at"] == "now"
    assert episode["plays"] == 3


def test_merge_show_collection_payload_preserves_legacy_episode_defaults():
    api = traktAPI.__new__(traktAPI)
    store = {}

    api._merge_show(
        store,
        {
            "show": {"title": "Show", "ids": {"trakt": 1}},
            "seasons": [
                {
                    "number": 1,
                    "episodes": [{"number": 2, "collected_at": "now"}],
                }
            ],
        },
        ("collected_at",),
    )

    episode = store[1].to_dict()["seasons"][0]["episodes"][0]
    assert episode["collected"] == 1
    assert episode["watched"] == 0
    assert episode["plays"] == 0
    assert episode["in_watchlist"] == 0
    assert episode["progress"] is None
    assert episode["last_watched_at"] is None
    assert episode["paused_at"] is None


def test_merge_show_watched_payload_preserves_legacy_episode_defaults():
    api = traktAPI.__new__(traktAPI)
    store = {}

    api._merge_show(
        store,
        {
            "show": {"title": "Show", "ids": {"trakt": 1}},
            "seasons": [{"number": 1, "episodes": [{"number": 2, "plays": 3}]}],
        },
        ("plays",),
    )

    episode = store[1].to_dict()["seasons"][0]["episodes"][0]
    assert episode["watched"] == 1
    assert episode["collected"] == 0
    assert episode["plays"] == 3
    assert episode["in_watchlist"] == 0
    assert episode["progress"] is None
    assert episode["collected_at"] is None
    assert episode["paused_at"] is None


def test_merge_show_preserves_episode_flags_across_collection_and_watched_payloads():
    api = traktAPI.__new__(traktAPI)
    store = {}

    api._merge_show(
        store,
        {
            "show": {"title": "Show", "ids": {"trakt": 1}},
            "seasons": [
                {
                    "number": 1,
                    "episodes": [{"number": 2, "collected_at": "now"}],
                }
            ],
        },
        ("collected_at",),
    )
    api._merge_show(
        store,
        {
            "show": {"title": "Show", "ids": {"trakt": 1}},
            "seasons": [{"number": 1, "episodes": [{"number": 2, "plays": 3}]}],
        },
        ("plays",),
    )

    episode = store[1].to_dict()["seasons"][0]["episodes"][0]
    assert episode["collected"] == 1
    assert episode["watched"] == 1
    assert episode["plays"] == 3


def test_merge_episode_rating_payload_attaches_rating_to_episode():
    api = traktAPI.__new__(traktAPI)
    store = {}

    api._merge_show(
        store,
        {
            "rated_at": "2024-01-01",
            "rating": 8,
            "show": {"title": "Show", "ids": {"trakt": 1}},
            "episode": {"season": 1, "number": 2, "title": "Episode"},
        },
        ("rated_at", "rating"),
    )

    show = store[1].to_dict()
    episode = show["seasons"][0]["episodes"][0]
    assert "rating" not in show
    assert episode["rating"] == 8
    assert episode["rated_at"] == "2024-01-01"


def test_show_summary_defaults_seasons_for_rating_compatibility():
    api = traktAPI.__new__(traktAPI)
    api._get = mock.Mock(return_value={"title": "Show", "ids": {"trakt": 1}})

    show = api.getShowSummary("1").to_dict()

    assert show["seasons"] == []


def test_wrap_search_episode_result_exposes_show_and_pk():
    api = traktAPI.__new__(traktAPI)

    result = api._wrap_search_results(
        [
            {
                "show": {"title": "Show", "ids": {"trakt": 1}},
                "episode": {"season": 4, "number": 5, "title": "Episode"},
            }
        ]
    )

    assert result[0].show.title == "Show"
    assert result[0].pk == (4, 5)
    assert result[0].title == "Episode"


def test_text_query_skips_episode_search_not_in_current_contract():
    api = traktAPI.__new__(traktAPI)
    api.client = TraktClient("id", "secret", "ua")
    api._get_all_pages = mock.Mock(return_value=[])

    assert api.getTextQuery("Episode", "episode", None) is None
    api._get_all_pages.assert_not_called()


def test_text_query_skips_unknown_search_type_not_in_openapi_enum():
    api = traktAPI.__new__(traktAPI)
    api.client = TraktClient("id", "secret", "ua")
    api._get_all_pages = mock.Mock(return_value=[])

    assert api.getTextQuery("List", "list", None) is None
    api._get_all_pages.assert_not_called()


def test_show_season_episode_keys_preserve_legacy_season_episode_pair():
    season = TraktSeason({"number": 3, "episodes": [{"number": 7, "title": "Episode"}]})

    assert season.episodes[7].keys[0] == (3, 7)


def test_client_build_path_omits_empty_params():
    client = TraktClient("id", "secret", "ua")

    assert (
        client.build_path("/search/show", {"query": "Batman", "years": None})
        == "/search/show?query=Batman"
    )


def test_client_build_path_appends_to_existing_query():
    client = TraktClient("id", "secret", "ua")

    assert (
        client.build_path("/search/show?query=Batman", {"page": 2, "limit": 100})
        == "/search/show?query=Batman&page=2&limit=100"
    )


def test_get_all_pages_follows_pagination_headers():
    api = traktAPI.__new__(traktAPI)
    api.client = TraktClient("id", "secret", "ua")
    api._get = mock.Mock(
        side_effect=[
            ([{"title": "One"}], {"X-Pagination-Page-Count": "2"}),
            ([{"title": "Two"}], {"X-Pagination-Page-Count": "2"}),
        ]
    )

    result = api._get_all_pages("/sync/collection/movies", authorized=True)

    assert result == [{"title": "One"}, {"title": "Two"}]
    api._get.assert_has_calls(
        [
            mock.call(
                "/sync/collection/movies?page=1&limit=100",
                authorized=True,
                timeout=90,
                include_headers=True,
                raise_sync_error=False,
            ),
            mock.call(
                "/sync/collection/movies?page=2&limit=100",
                authorized=True,
                timeout=90,
                include_headers=True,
                raise_sync_error=False,
            ),
        ]
    )


def test_get_all_pages_merges_extra_params_into_query():
    api = traktAPI.__new__(traktAPI)
    api.client = TraktClient("id", "secret", "ua")
    api._get = mock.Mock(return_value=([{"title": "One"}], {}))

    api._get_all_pages(
        "/sync/watched/shows", authorized=True, params={"extended": "progress"}
    )

    api._get.assert_called_once_with(
        "/sync/watched/shows?page=1&limit=100&extended=progress",
        authorized=True,
        timeout=90,
        include_headers=True,
        raise_sync_error=False,
    )


def test_get_all_ratings_fetches_current_rating_bucket_endpoints():
    api = traktAPI.__new__(traktAPI)
    api._get_all_pages = mock.Mock(return_value=[])

    api._get_all_ratings("movies")

    assert api._get_all_pages.call_args_list[0] == mock.call(
        "/sync/ratings/movies/1", authorized=True, timeout=90
    )
    assert api._get_all_pages.call_args_list[-1] == mock.call(
        "/sync/ratings/movies/10", authorized=True, timeout=90
    )
    assert api._get_all_pages.call_count == 10


def test_movie_playback_progress_uses_pagination():
    api = traktAPI.__new__(traktAPI)
    api._get_all_pages = mock.Mock(
        return_value=[
            {"progress": 50, "movie": {"title": "Movie", "ids": {"trakt": 1}}}
        ]
    )

    result = api.getMoviePlaybackProgress()

    api._get_all_pages.assert_called_once_with(
        "/sync/playback/movies", authorized=True, timeout=90
    )
    assert result[0].to_dict()["progress"] == 50


def test_episode_playback_progress_uses_pagination():
    api = traktAPI.__new__(traktAPI)
    api._get_all_pages = mock.Mock(
        return_value=[
            {
                "progress": 50,
                "show": {"title": "Show", "ids": {"trakt": 1}},
                "episode": {"season": 1, "number": 2, "title": "Episode"},
            }
        ]
    )

    result = api.getEpisodePlaybackProgress()

    api._get_all_pages.assert_called_once_with(
        "/sync/playback/episodes", authorized=True, timeout=90
    )
    episode = result[0].to_dict()["seasons"][0]["episodes"][0]
    assert episode["progress"] == 50


def test_get_shows_watched_requests_progress_and_paginates():
    api = traktAPI.__new__(traktAPI)
    api._get_all_pages = mock.Mock(
        return_value=[
            {
                "plays": 3,
                "last_watched_at": "2026-01-01T00:00:00.000Z",
                "show": {"title": "Show", "ids": {"trakt": 1}},
                "seasons": [{"number": 1, "episodes": [{"number": 1, "plays": 1}]}],
            }
        ]
    )

    result = api.getShowsWatched({})

    # extended=progress is what restores the season/episode breakdown (Trakt 2026
    # API change); without it episode watched-state can't be synced.
    api._get_all_pages.assert_called_once_with(
        "/sync/watched/shows",
        authorized=True,
        timeout=90,
        params={"extended": "progress"},
        require_complete=True,
    )
    episode = result[1].to_dict()["seasons"][0]["episodes"][0]
    assert episode["plays"] == 1


def test_get_shows_collected_paginates():
    api = traktAPI.__new__(traktAPI)
    api._get_all_pages = mock.Mock(return_value=[])

    api.getShowsCollected({})

    api._get_all_pages.assert_called_once_with(
        "/sync/collection/shows", authorized=True, timeout=90, require_complete=True
    )


def test_get_movies_watched_paginates():
    api = traktAPI.__new__(traktAPI)
    api._get_all_pages = mock.Mock(return_value=[])

    api.getMoviesWatched({})

    api._get_all_pages.assert_called_once_with(
        "/sync/watched/movies", authorized=True, timeout=90, require_complete=True
    )


def test_client_retries_once_after_rate_limit_retry_after():
    client = TraktClient("id", "secret", "ua")
    rate_limit = urllib.error.HTTPError(
        "https://api.trakt.tv/search/movie",
        429,
        "Too Many Requests",
        {"Retry-After": "1"},
        None,
    )
    response = mock.Mock()
    response.__enter__ = mock.Mock(return_value=response)
    response.__exit__ = mock.Mock(return_value=None)
    response.read.return_value = b'{"ok": true}'
    opener = mock.Mock()
    opener.open = mock.Mock(side_effect=[rate_limit, response])

    with (
        mock.patch(
            "resources.lib.traktapi.urllib.request.build_opener", return_value=opener
        ),
        mock.patch("resources.lib.traktapi.time.sleep") as sleep,
    ):
        result = client.request("GET", "/search/movie")

    assert result == {"ok": True}
    sleep.assert_called_once_with(1)
    assert opener.open.call_count == 2


def test_add_to_history_disables_automatic_retry():
    api = traktAPI.__new__(traktAPI)
    api._request = mock.Mock(return_value={})

    api.addToHistory({"movies": []})

    api._request.assert_called_once_with(
        "POST",
        "/sync/history",
        body={"movies": []},
        authorized=True,
        timeout=30,
        retry=False,
    )


def test_request_refreshes_token_but_does_not_replay_when_retry_disabled():
    api = traktAPI.__new__(traktAPI)
    api.authorization = {"access_token": "expired", "refresh_token": "refresh"}
    api.client = mock.Mock()
    api.client.client_id = "id"
    api.client.client_secret = "secret"
    unauthorized = urllib.error.HTTPError(
        "https://api.trakt.tv/sync/history", 401, "Unauthorized", {}, None
    )
    api.client.request = mock.Mock(
        side_effect=[unauthorized, {"access_token": "new", "refresh_token": "next"}]
    )
    api.on_token_refreshed = mock.Mock()

    result = api._request(
        "POST",
        "/sync/history",
        body={"movies": []},
        authorized=True,
        retry=False,
    )

    assert result is None
    api.on_token_refreshed.assert_called_once_with(
        {"access_token": "new", "refresh_token": "next"}
    )
    assert api.client.request.call_count == 2


def test_client_returns_none_on_transport_error():
    client = TraktClient("id", "secret", "ua")
    opener = mock.Mock()
    opener.open = mock.Mock(side_effect=urllib.error.URLError("offline"))

    with mock.patch(
        "resources.lib.traktapi.urllib.request.build_opener", return_value=opener
    ):
        result = client.request("GET", "/users/settings")

    assert result is None


def test_device_poll_continues_on_pending_then_authenticates():
    api = traktAPI.__new__(traktAPI)
    api.client = mock.Mock()
    api.client.client_id = "id"
    api.client.client_secret = "secret"
    api.client.request = mock.Mock(
        side_effect=[
            (None, 400),
            ({"access_token": "token", "refresh_token": "refresh"}, None),
        ]
    )
    api.on_authenticated = mock.Mock()
    api.on_expired = mock.Mock()

    with mock.patch("resources.lib.traktapi.time.sleep"):
        api._poll_device_token(
            {"device_code": "device", "expires_in": 30, "interval": 5}
        )

    api.on_authenticated.assert_called_once_with(
        {"access_token": "token", "refresh_token": "refresh"}
    )
    api.on_expired.assert_not_called()


def test_device_poll_stops_on_denied_status():
    api = traktAPI.__new__(traktAPI)
    api.client = mock.Mock()
    api.client.client_id = "id"
    api.client.client_secret = "secret"
    api.client.request = mock.Mock(return_value=(None, 418))
    api.on_authenticated = mock.Mock()
    api.on_expired = mock.Mock()

    api._poll_device_token({"device_code": "device", "expires_in": 30, "interval": 5})

    api.on_authenticated.assert_not_called()
    api.on_expired.assert_called_once_with()


def test_device_poll_slows_down_on_rate_limit_status():
    api = traktAPI.__new__(traktAPI)
    api.client = mock.Mock()
    api.client.client_id = "id"
    api.client.client_secret = "secret"
    api.client.request = mock.Mock(
        side_effect=[
            (None, 429),
            ({"access_token": "token", "refresh_token": "refresh"}, None),
        ]
    )
    api.on_authenticated = mock.Mock()
    api.on_expired = mock.Mock()

    with mock.patch("resources.lib.traktapi.time.sleep") as sleep:
        api._poll_device_token(
            {"device_code": "device", "expires_in": 30, "interval": 5}
        )

    sleep.assert_called_once_with(6)
    api.on_authenticated.assert_called_once_with(
        {"access_token": "token", "refresh_token": "refresh"}
    )

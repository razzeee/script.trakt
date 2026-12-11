import json
from types import SimpleNamespace
from unittest import mock

import pytest

from resources.lib import kodiUtilities, utilities
from resources.lib.sync import ResumeSyncResult, Sync


@pytest.fixture
def playback_sync(monkeypatch):
    sync = Sync(api=mock.Mock())
    sync.UpdateProgress = mock.Mock()
    sync.IsCanceled = mock.Mock(return_value=False)
    execute_json_rpc = mock.Mock()
    monkeypatch.setattr(
        kodiUtilities, "xbmc", SimpleNamespace(executeJSONRPC=execute_json_rpc)
    )
    monkeypatch.setattr(kodiUtilities, "getSettingAsBool", lambda _: True)
    strings = {
        32117: "Sync movie playback progress to Kodi",
        32126: "%i movies to update",
        32127: "Updating %i of %i movies",
        32128: "Updated %i movies",
        32130: "Updating %i of %i episodes",
        32131: "Updated %i episodes",
    }
    monkeypatch.setattr(kodiUtilities, "getString", strings.__getitem__)
    return sync, execute_json_rpc


def test_get_show_as_string_formats_season_and_episodes():
    show = {
        "title": "Test Show",
        "ids": {"tvdb": "123"},
        "seasons": [{"number": 1, "episodes": [{"number": 1}, {"number": 2}]}],
    }
    assert utilities.formatShowEpisodes(show, short=True) == (
        "Test Show [tvdb: 123] - S01E01, S01E02"
    )
    assert utilities.formatShowEpisodes(show) == (
        "Test Show [tvdb: 123] - Season: 1, Episodes: 1, 2"
    )


def test_movie_progress_counts_only_successful_updates(playback_sync):
    sync, execute_json_rpc = playback_sync
    trakt_movies = {
        "movies": [
            {"ids": {"tmdb": number, "trakt": number}, "progress": 50}
            for number in (1, 2, 3)
        ]
    }
    kodi_movies = [
        {"ids": {"tmdb": 1}, "movieid": 11},
        {"ids": {"tmdb": 2}, "movieid": 12, "runtime": 120},
        {"ids": {"tmdb": 3}, "movieid": 13, "runtime": None},
    ]
    sync.traktapi.getMovieSummary.side_effect = [
        SimpleNamespace(runtime=None),
        SimpleNamespace(runtime=2),
    ]
    execute_json_rpc.return_value = json.dumps(
        [
            {"jsonrpc": "2.0", "id": 1, "result": "OK"},
            {"jsonrpc": "2.0", "id": 0, "error": {"code": -32602}},
        ]
    )

    result = sync.syncPlaybackProgress("movie", trakt_movies, kodi_movies, 10, 20)

    assert result == ResumeSyncResult(candidates=3, attempted=2, confirmed=1)
    assert sync.traktapi.getMovieSummary.call_args_list == [
        mock.call(1, extended="full"),
        mock.call(3, extended="full"),
    ]
    execute_json_rpc.assert_called_once()
    requests = json.loads(execute_json_rpc.call_args.args[0])
    assert requests == [
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "VideoLibrary.SetMovieDetails",
            "params": {"movieid": movie_id, "resume": {"position": 60, "total": 120}},
        }
        for request_id, movie_id in enumerate((12, 13))
    ]
    assert sync.UpdateProgress.call_args_list == [
        mock.call(10, line1="", line2="Sync movie playback progress to Kodi"),
        mock.call(10, line2="2 movies to update"),
        mock.call(20, line2="Updating 2 of 2 movies"),
        mock.call(20, line2="Updated 1 movies"),
    ]


@pytest.mark.parametrize("runtime", [None, 42])
def test_episode_progress_uses_trakt_runtime_when_kodi_runtime_is_missing(
    playback_sync, runtime
):
    sync, execute_json_rpc = playback_sync
    show = {"title": "Test Show", "year": 2020, "ids": {"tvdb": 1, "trakt": 12}}
    trakt_shows = {
        "shows": [
            {
                **show,
                "seasons": [{"number": 1, "episodes": [{"number": 2, "progress": 25}]}],
            }
        ]
    }
    kodi_shows = {
        "shows": [
            {
                **show,
                "seasons": [
                    {"number": 1, "episodes": [{"number": 2, "ids": {"episodeid": 4}}]}
                ],
            }
        ]
    }
    sync.traktapi.getEpisodeSummary.return_value = (
        SimpleNamespace() if runtime is None else SimpleNamespace(runtime=runtime)
    )
    execute_json_rpc.return_value = '[{"jsonrpc":"2.0","id":0,"result":"OK"}]'

    result = sync.syncPlaybackProgress("episode", trakt_shows, kodi_shows, 10, 20)

    sync.traktapi.getEpisodeSummary.assert_called_once_with(12, 1, 2, extended="full")
    if runtime is None:
        assert result == ResumeSyncResult(candidates=1)
        execute_json_rpc.assert_not_called()
        sync.UpdateProgress.assert_called_once_with(20, line2="Updated 0 episodes")
    else:
        assert result == ResumeSyncResult(candidates=1, attempted=1, confirmed=1)
        execute_json_rpc.assert_called_once()
        assert json.loads(execute_json_rpc.call_args.args[0]) == [
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "VideoLibrary.SetEpisodeDetails",
                "params": {"episodeid": 4, "resume": {"position": 630, "total": 2520}},
            }
        ]
        sync.UpdateProgress.assert_called_with(20, line2="Updated 1 episodes")


@pytest.mark.parametrize("cancel_after_first_batch", [False, True])
def test_movie_progress_reports_writes_across_batches(
    playback_sync, cancel_after_first_batch
):
    sync, execute_json_rpc = playback_sync
    trakt_movies = {
        "movies": [{"ids": {"tmdb": number}, "progress": 25} for number in range(1, 53)]
    }
    kodi_movies = [
        {"ids": {"tmdb": number}, "movieid": number, "runtime": 120}
        for number in range(1, 53)
    ]

    def respond_to_batch(payload):
        requests = json.loads(payload)
        return json.dumps(
            [{"id": request["id"], "result": "OK"} for request in reversed(requests)]
        )

    execute_json_rpc.side_effect = respond_to_batch
    sync.IsCanceled.side_effect = lambda: (
        cancel_after_first_batch and execute_json_rpc.called
    )

    result = sync.syncPlaybackProgress("movie", trakt_movies, kodi_movies, 10, 20)

    attempted = 50 if cancel_after_first_batch else 52
    assert result == ResumeSyncResult(
        candidates=52,
        attempted=attempted,
        confirmed=attempted,
        canceled=cancel_after_first_batch,
    )
    batches = [json.loads(call.args[0]) for call in execute_json_rpc.call_args_list]
    assert [len(batch) for batch in batches] == (
        [50] if cancel_after_first_batch else [50, 2]
    )
    assert [request["id"] for batch in batches for request in batch] == list(
        range(attempted)
    )
    if cancel_after_first_batch:
        assert (
            sync.UpdateProgress.call_args.kwargs["line2"] == "Updating 50 of 52 movies"
        )
    else:
        sync.UpdateProgress.assert_called_with(20, line2="Updated 52 movies")

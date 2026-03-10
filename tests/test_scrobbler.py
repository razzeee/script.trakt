from unittest import mock

import pytest

from resources.lib import scrobbler
from resources.lib.traktapi import TraktObject


@pytest.fixture
def kodi_playback(monkeypatch):
    xbmc = mock.Mock()
    xbmc.Player.return_value.isPlayingVideo.return_value = True
    xbmc.Player.return_value.getPlayingFile.return_value = "/videos/test.mkv"
    xbmc.Player.return_value.getTime.return_value = 15
    xbmc.Player.return_value.getTotalTime.return_value = 120
    xbmc.getCondVisibility.return_value = False
    monkeypatch.setattr(scrobbler, "xbmc", xbmc)


@pytest.mark.parametrize("movie_info", [None, {"ids": {"imdb": "tt123"}}])
def test_playbackStarted_skips_rating_prefetch_without_metadata(
    kodi_playback, movie_info
):
    api = mock.Mock()
    api.getMovieSummary.return_value = TraktObject()
    player = scrobbler.Scrobbler(api)
    with (
        mock.patch(
            "resources.lib.kodiUtilities.getSettingAsBool",
            side_effect=lambda setting: setting == "rate_movie",
        ),
        mock.patch(
            "resources.lib.kodiUtilities.getMovieDetailsFromKodi",
            return_value=movie_info,
        ) as get_details,
        mock.patch(
            "resources.lib.kodiUtilities.kodiRpcToTraktMediaObject",
            return_value=movie_info,
        ),
    ):
        player.playbackStarted({"type": "movie", "id": 1})

    get_details.assert_called_once()
    assert player.isPlaying
    assert player.curVideoInfo == movie_info
    if movie_info is None:
        api.getMovieSummary.assert_not_called()
    else:
        api.getMovieSummary.assert_called_once_with("tt123")
    api.getMovieRatingForUser.assert_not_called()
    api.scrobbleMovie.assert_not_called()


@pytest.mark.parametrize("media_type", ["movie", "episode"])
@pytest.mark.parametrize("ids", [None, {}, {"trakt": None}, {"unsupported": 12}])
def test_playbackStarted_skips_rating_lookup_without_usable_ids(
    kodi_playback, media_type, ids
):
    api = mock.Mock()
    player = scrobbler.Scrobbler(api)
    with mock.patch(
        "resources.lib.kodiUtilities.getSettingAsBool",
        side_effect=lambda setting: setting == f"rate_{media_type}",
    ):
        player.playbackStarted(
            {"type": media_type, "video_ids": ids, "season": 1, "episode": 2}
        )

    assert player.isPlaying
    api.getMovieSummary.assert_not_called()
    api.getShowSummary.assert_not_called()
    api.getEpisodeSummary.assert_not_called()


def test_playbackEnded_clears_state_without_video_info():
    api = mock.Mock()
    player = scrobbler.Scrobbler(api)
    player.curVideo = {"type": "movie"}
    player.isPlaying = True
    player.isPaused = True
    player.pausedAt = 123
    player.watchedTime = 100
    player.videoDuration = 1000
    player.playlistIndex = 3
    player.isMultiPartEpisode = True
    player.curMPEpisode = 1
    player.lastMPCheck = 123

    with mock.patch.object(scrobbler, "ratingCheck") as rating_check:
        player.playbackEnded()

    assert not player.isPlaying
    assert not player.isPaused
    assert player.pausedAt == 0
    assert player.watchedTime == 0
    assert player.playlistIndex == 0
    assert not player.isMultiPartEpisode
    assert player.curMPEpisode == 0
    assert player.lastMPCheck == 0
    assert player.curVideo is None
    assert player.curVideoInfo is None
    assert player.videosToRate == []
    rating_check.assert_not_called()
    api.scrobbleMovie.assert_not_called()


def test_playbackStarted_scrobbles_first_part_without_a_previous_stop(kodi_playback):
    api = mock.Mock()
    api.scrobbleEpisode.return_value = None
    player = scrobbler.Scrobbler(api)
    player.isPlaying = True
    player.isMultiPartEpisode = True
    player.curMPEpisode = 1
    player.lastMPCheck = 123
    with mock.patch(
        "resources.lib.kodiUtilities.getSettingAsBool",
        side_effect=lambda setting: setting == "scrobble_episode",
    ):
        player.playbackStarted(
            {
                "type": "episode",
                "video_ids": {"trakt": 12},
                "season": 1,
                "episode": 1,
                "multi_episode_count": 2,
            }
        )

    api.scrobbleEpisode.assert_called_once_with(
        {"ids": {"trakt": 12}}, {"season": 1, "number": 1}, 25, "start"
    )
    assert player.curMPEpisode == 0
    assert player.lastMPCheck == 0


def test_playbackEnded_scrobbles_and_rates_once():
    api = mock.Mock()
    api.scrobbleMovie.return_value = None
    player = scrobbler.Scrobbler(api)
    movie = {"title": "Test"}
    player.curVideo = {"type": "movie"}
    player.curVideoInfo = movie
    player.isPlaying = True
    player.watchedTime = 90
    player.videoDuration = 100

    with (
        mock.patch.object(scrobbler, "ratingCheck") as rating_check,
        mock.patch(
            "resources.lib.kodiUtilities.getSettingAsBool",
            side_effect=lambda setting: setting == "scrobble_movie",
        ),
    ):
        player.playbackEnded()
        player.playbackEnded()

    api.scrobbleMovie.assert_called_once_with(movie, 90, "stop")
    rating_check.assert_called_once_with("movie", [movie], 90, 100)
    assert player.videosToRate == []


@pytest.mark.parametrize(("duration", "expected_percent"), [(0, 0), (1, 0), (120, 25)])
def test_scrobble_multipart_episode_progress(duration, expected_percent):
    api = mock.Mock()
    api.scrobbleEpisode.return_value = None
    player = scrobbler.Scrobbler(api)
    player.curVideo = {"type": "episode", "multi_episode_count": 2}
    player.videoDuration = duration
    player.curVideoInfo = {"title": "Test"}
    player.traktShowSummary = {"title": "Test Show"}
    player.isMultiPartEpisode = True
    player.watchedTime = 15

    with mock.patch(
        "resources.lib.kodiUtilities.getSettingAsBool",
        side_effect=lambda setting: setting == "scrobble_episode",
    ):
        player._Scrobbler__scrobble("start")

    api.scrobbleEpisode.assert_called_once_with(
        player.traktShowSummary, player.curVideoInfo, expected_percent, "start"
    )

from unittest import mock

import pytest

from resources.lib import rating


@pytest.mark.parametrize(
    "incomplete_item",
    [
        None,
        {},
        {"title": "Incomplete"},
        {"user": None},
        {"user": {}},
        {"user": {"ratings": {"rated_at": "2026-03-10"}}},
        {"user": {"ratings": {"rating": None}}},
        {"user": {"ratings": {"rating": False}}},
        {"user": {"ratings": {"rating": True}}},
    ],
)
def test_rateMedia_skips_incomplete_items(incomplete_item):
    movie = {"title": "Test", "user": {"ratings": {"rating": 5}}}

    with (
        mock.patch("resources.lib.utilities.isValidMediaType", return_value=True),
        mock.patch("resources.lib.utilities.getFormattedItemName", return_value="Test"),
        mock.patch("resources.lib.kodiUtilities.getSettingAsBool", return_value=True),
        mock.patch("resources.lib.rating.RatingDialog") as mock_dialog,
    ):
        mock_dialog.return_value.rating = None
        rating.rateMedia("movie", [incomplete_item, movie])
        assert mock_dialog.call_args.args[3] == movie
        mock_dialog.assert_called_once()


def test_rateMedia_rates_next_unrated_episode_when_rerating_is_disabled():
    rated_episode = {"title": "Rated", "user": {"ratings": {"rating": 5}}}
    unrated_episode = {"title": "Unrated", "user": {"ratings": {}}}
    with (
        mock.patch("resources.lib.utilities.getFormattedItemName", return_value="Test"),
        mock.patch("resources.lib.kodiUtilities.getSettingAsBool", return_value=False),
        mock.patch("resources.lib.kodiUtilities.notification"),
        mock.patch.object(rating, "RatingDialog") as dialog,
    ):
        dialog.return_value.rating = None
        rating.rateMedia("episode", [rated_episode, unrated_episode])
        assert dialog.call_args.args[3] == unrated_episode
        dialog.assert_called_once()


def test_ratingCheck_skips_zero_duration():
    with (
        mock.patch("resources.lib.kodiUtilities.getSettingAsBool", return_value=True),
        mock.patch.object(rating, "rateMedia") as rate_media,
    ):
        rating.ratingCheck("movie", [{"title": "Test"}], 10, 0)
    rate_media.assert_not_called()

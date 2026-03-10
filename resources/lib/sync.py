import logging
from typing import Any, Literal

import xbmc
import xbmcgui

from resources.lib import kodiUtilities, syncEpisodes, syncMovies, utilities
from resources.lib.kodiUtilities import getSettingAsBool

progress = xbmcgui.DialogProgress()
logger = logging.getLogger(__name__)


class Sync:
    traktapi: Any = None
    show_progress: bool = False
    run_silent: bool = False
    library: str = "all"
    sync_on_update: bool = False
    notify: bool = False
    notify_during_playback: bool = False

    def __init__(
        self,
        show_progress: bool = False,
        run_silent: bool = False,
        library: str = "all",
        api: Any = None,
    ) -> None:
        self.traktapi = api
        self.show_progress = show_progress
        self.run_silent = run_silent
        self.library = library
        if self.show_progress and self.run_silent:
            logger.debug("Sync is being run silently.")
        self.sync_on_update = getSettingAsBool("sync_on_update")
        self.notify = getSettingAsBool("show_sync_notifications")
        self.notify_during_playback = not getSettingAsBool(
            "hide_notifications_playback"
        )

    def __syncCheck(self, media_type: str) -> bool:
        return (
            self.__syncCollectionCheck(media_type)
            or self.__syncWatchedCheck(media_type)
            or self.__syncPlaybackCheck(media_type)
            or self.__syncRatingsCheck()
        )

    def __syncPlaybackCheck(self, media_type: str) -> bool:
        if media_type == "movies":
            return getSettingAsBool("trakt_movie_playback")
        else:
            return getSettingAsBool("trakt_episode_playback")

    def buildKodiPlaybackRequest(
        self,
        media_type: Literal["movie", "episode"],
        kodi_id: int,
        runtime_seconds: float | None,
        progress_percent: float,
        trakt_id: int | str | None,
        *,
        season_and_episode: tuple[int, int] | None = None,
    ) -> dict | None:
        if (media_type == "episode") != (season_and_episode is not None):
            raise ValueError("Only episode requests require season and episode numbers")

        if (runtime_seconds is None or runtime_seconds <= 0) and trakt_id:
            if season_and_episode is None:
                summary = self.traktapi.getMovieSummary(trakt_id, extended="full")
            else:
                summary = self.traktapi.getEpisodeSummary(
                    trakt_id, *season_and_episode, extended="full"
                )
            runtime_minutes = getattr(summary, "runtime", None)
            runtime_seconds = (runtime_minutes or 0) * 60
        if runtime_seconds is None or runtime_seconds <= 0:
            return None

        return {
            "jsonrpc": "2.0",
            "method": f"VideoLibrary.Set{media_type.title()}Details",
            "params": {
                f"{media_type}id": kodi_id,
                "resume": {
                    "position": runtime_seconds / 100 * progress_percent,
                    "total": runtime_seconds,
                },
            },
        }

    def writeKodiPlaybackProgress(
        self,
        media_type: Literal["movie", "episode"],
        candidates: list[dict | None],
        from_percent: int,
        to_percent: int,
    ) -> None:
        requests = [request for request in candidates if request is not None]
        updating_string, updated_string = {
            "movie": (32127, 32128),
            "episode": (32130, 32131),
        }[media_type]
        if media_type == "movie":
            self.UpdateProgress(
                from_percent, line2=kodiUtilities.getString(32126) % len(requests)
            )

        for request_id, request in enumerate(requests):
            request["id"] = request_id

        updated = 0
        attempted = 0
        total = len(requests)
        for batch in utilities.chunks(requests, 50):
            if self.IsCanceled():
                return
            attempted += len(batch)
            percent = from_percent + (attempted / total) * (to_percent - from_percent)
            self.UpdateProgress(
                int(percent),
                line2=kodiUtilities.getString(updating_string) % (attempted, total),
            )
            responses = kodiUtilities.kodiJsonRequest(batch) or []
            batch_ids = {request["id"] for request in batch}
            successful_ids = {
                response.get("id")
                for response in responses
                if isinstance(response, dict)
                and "result" in response
                and isinstance(response.get("id"), int)
            }
            updated += len(batch_ids & successful_ids)

        self.UpdateProgress(
            to_percent, line2=kodiUtilities.getString(updated_string) % updated
        )

    def __syncCollectionCheck(self, media_type: str) -> bool:
        if media_type == "movies":
            return getSettingAsBool("add_movies_to_trakt") or getSettingAsBool(
                "clean_trakt_movies"
            )
        else:
            return getSettingAsBool("add_episodes_to_trakt") or getSettingAsBool(
                "clean_trakt_episodes"
            )

    def __syncRatingsCheck(self) -> bool:
        return getSettingAsBool("trakt_sync_ratings")

    def __syncWatchedCheck(self, media_type: str) -> bool:
        if media_type == "movies":
            return getSettingAsBool("trakt_movie_playcount") or getSettingAsBool(
                "kodi_movie_playcount"
            )
        else:
            return getSettingAsBool("trakt_episode_playcount") or getSettingAsBool(
                "kodi_episode_playcount"
            )

    @property
    def show_notification(self) -> bool:
        return (
            not self.show_progress
            and self.sync_on_update
            and self.notify
            and (self.notify_during_playback or not xbmc.Player().isPlayingVideo())
        )

    def sync(self) -> None:
        logger.debug("Starting synchronization with Trakt.tv")

        if self.__syncCheck("movies"):
            if self.library in ["all", "movies"]:
                syncMovies.SyncMovies(self, progress)
            else:
                logger.debug("Movie sync is being skipped for this manual sync.")
        else:
            logger.debug("Movie sync is disabled, skipping.")

        if self.__syncCheck("episodes"):
            if self.library in ["all", "episodes"]:
                if not (self.__syncCheck("movies") and self.IsCanceled()):
                    syncEpisodes.SyncEpisodes(self, progress)
                else:
                    logger.debug(
                        "Episode sync is being skipped because movie sync was canceled."
                    )
            else:
                logger.debug("Episode sync is being skipped for this manual sync.")
        else:
            logger.debug("Episode sync is disabled, skipping.")

        logger.debug("[Sync] Finished synchronization with Trakt.tv")

    def IsCanceled(self) -> bool:
        if self.show_progress and not self.run_silent and progress.iscanceled():
            logger.debug("Sync was canceled by user.")
            return True
        else:
            return False

    def UpdateProgress(self, *args: Any, **kwargs: Any) -> None:
        if self.show_progress and not self.run_silent:
            line1 = ""
            line2 = ""
            line3 = ""

            if "line1" in kwargs:
                line1 = kwargs["line1"]

            if "line2" in kwargs:
                line2 = kwargs["line2"]

            if "line3" in kwargs:
                line3 = kwargs["line3"]

            percent = args[0]
            message = f"{line1}\n{line2}\n{line3}"
            progress.update(percent, message)

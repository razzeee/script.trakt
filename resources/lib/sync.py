import logging
from collections.abc import Callable
from typing import Any

import xbmc
import xbmcgui

from resources.lib import syncEpisodes, syncMovies, utilities
from resources.lib.kodiUtilities import getSettingAsBool, getString, notification
from resources.lib.traktapi import SYNC_MESSAGES, TraktSyncError

progress = xbmcgui.DialogProgress()
logger = logging.getLogger(__name__)

BATCH_SIZES = {"shows": 50, "movies": 200}


def notify_sync_failure(error: TraktSyncError) -> None:
    title = getString(32209)
    if error.status == 429:
        title = getString(32210)
    elif error.status is not None:
        title = getString(32211) % error.status

    path = error.path or ""
    operation = SYNC_MESSAGES.get(path)
    if path.startswith(("/movies/", "/shows/")):
        operation = 32219
    message = getString(operation or 32212)
    if error.retry_after is not None:
        minutes, seconds = divmod(error.retry_after, 60)
        guidance = (
            getString(32213) % (minutes, seconds)
            if minutes
            else getString(32214) % seconds
        )
    elif error.status == 429:
        guidance = getString(32215)
    else:
        guidance = getString(32216)
    notification(title, f"{message} {guidance}", time=9000)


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

        try:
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
        except TraktSyncError as exc:
            logger.warning(f"[Sync] Trakt sync stopped: {exc}")
            manual = self.show_progress and not self.run_silent
            if manual:
                progress.close()
            if manual or self.show_notification:
                notify_sync_failure(exc)
            return

        logger.debug("[Sync] Finished synchronization with Trakt.tv")

    def upload_batches(
        self,
        write: Callable[[dict], None],
        media_type: str,
        items: list,
        start: int,
        end: int,
        message_id: int,
    ) -> bool:
        total = len(items)
        sent = 0
        message = getString(message_id)
        for batch in utilities.chunks(items, BATCH_SIZES[media_type]):
            if self.IsCanceled():
                return False
            write({media_type: batch})
            sent += len(batch)
            self.UpdateProgress(
                int(start + sent / total * (end - start)),
                line2=message % (sent, total),
            )
        return True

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

import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from json import JSONDecodeError, dumps, loads
from math import ceil
from random import uniform
from typing import Any, NamedTuple, Optional

import xbmcaddon

from resources.lib import deviceAuthDialog
from resources.lib.kodiUtilities import (
    checkAndConfigureProxy,
    getSetting,
    getSettingAsInt,
    getString,
    notification,
    setSetting,
)
from resources.lib.obfuscation import deobfuscate
from resources.lib.utilities import (
    findEpisodeMatchInList,
    findMovieMatchInList,
    findSeasonMatchInList,
    findShowMatchInList,
)

# read settings
__addon__ = xbmcaddon.Addon("script.trakt")
__addonversion__ = __addon__.getAddonInfo("version")

logger = logging.getLogger(__name__)

MOVIE_COLLECTION = "/sync/collection/movies"
SHOW_COLLECTION = "/sync/collection/shows"
MOVIE_HISTORY = "/sync/watched/movies"
SHOW_HISTORY = "/sync/watched/shows"
MOVIE_PLAYBACK = "/sync/playback/movies"
EPISODE_PLAYBACK = "/sync/playback/episodes"
COLLECTION = "/sync/collection"
REMOVE_COLLECTION = "/sync/collection/remove"
HISTORY = "/sync/history"
RATINGS = "/sync/ratings"
TOKEN = "/oauth/token"
BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")


class SyncRead(NamedTuple):
    operation: str
    media_type: str
    message_id: int
    rating: int | None = None


def rating_paths(media_type: str) -> Iterable[tuple[int, str]]:
    for rating in range(1, 11):
        yield rating, f"{RATINGS}/{media_type}/{rating}"


SYNC_READS = {
    MOVIE_COLLECTION: SyncRead("collection", "movies", 32200),
    SHOW_COLLECTION: SyncRead("collection", "shows", 32201),
    MOVIE_HISTORY: SyncRead("watched", "movies", 32202),
    SHOW_HISTORY: SyncRead("watched", "shows", 32203),
    MOVIE_PLAYBACK: SyncRead("playback", "movies", 32217),
    EPISODE_PLAYBACK: SyncRead("playback", "episodes", 32217),
    **{
        path: SyncRead("ratings", media, 32208, rating)
        for media in ("movies", "shows", "episodes")
        for rating, path in rating_paths(media)
    },
}

SYNC_MESSAGES = {
    **{path: read.message_id for path, read in SYNC_READS.items()},
    COLLECTION: 32204,
    REMOVE_COLLECTION: 32205,
    HISTORY: 32206,
    RATINGS: 32207,
    TOKEN: 32218,
}


class TraktSyncError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        path: str | None = None,
        status: int | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.path = path.partition("?")[0] if path else None
        self.status = status
        self.retry_after = retry_after

    @classmethod
    def from_http(
        cls, method: str, path: str, exc: urllib.error.HTTPError
    ) -> "TraktSyncError":
        return cls(
            f"{method} {path} returned HTTP {exc.code}",
            path=path,
            status=exc.code,
            retry_after=retry_delay(exc.headers.get("Retry-After")),
        )


class SyncResponse(NamedTuple):
    path: str
    status: int
    headers: Any
    data: Any

    def error(self, reason: str) -> TraktSyncError:
        return TraktSyncError(
            f"{reason}: {self.path}",
            path=self.path,
            status=self.status,
            retry_after=retry_delay(self.headers.get("Retry-After")),
        )


def retry_delay(value: str | None, *, allow_date: bool = True) -> int | None:
    if not value:
        return None
    try:
        seconds = int(value)
    except ValueError:
        if not allow_date:
            return None
        try:
            return max(0, ceil(parsedate_to_datetime(value).timestamp() - time.time()))
        except (ValueError, TypeError, OverflowError, OSError):
            return None
    return seconds if seconds >= 0 else None


def valid_sync_item(read: SyncRead, item: dict) -> bool:
    if not isinstance(item, dict):
        return False
    operation, media_type = read.operation, read.media_type
    media = item.get("movie" if media_type == "movies" else "show")
    if not isinstance(media, dict):
        return False
    ids = media.get("ids")
    if (
        not isinstance(ids, dict)
        or not any(ids.values())
        or any(
            value is not None and type(value) not in (int, str)
            for value in ids.values()
        )
    ):
        return False
    if not isinstance(media.get("title"), str) or not media["title"].strip():
        return False
    if media_type != "movies" and "year" not in media:
        return False
    if read.rating is not None and (
        type(item.get("rating")) is not int
        or item["rating"] != read.rating
        or "seasons" in media
        or "seasons" in item
    ):
        return False
    if operation == "playback" and (
        not ids.get("trakt")
        or type(item.get("progress")) not in (int, float)
        or not 0 <= item["progress"] <= 100
    ):
        return False
    if media_type != "movies" and (
        "season" in item
        or (media_type != "episodes" and "episode" in item)
        or ("seasons" in media and not valid_seasons(media["seasons"], operation))
        or ("seasons" in item and not valid_seasons(item["seasons"], operation))
    ):
        return False
    if media_type == "episodes":
        episode = item.get("episode")
        return valid_episode(episode, operation) and type(episode.get("season")) is int
    if media_type == "movies":
        return (
            "seasons" not in media
            and type(media.get("plays", 0)) is int
            and (operation != "watched" or type(item.get("plays")) is int)
        )
    return (
        operation not in ("collection", "watched")
        or "seasons" in item
        or "seasons" in media
    )


def valid_episode(episode: dict, operation: str) -> bool:
    return (
        isinstance(episode, dict)
        and type(episode.get("number")) is int
        and "seasons" not in episode
        and type(episode.get("plays", None if operation == "watched" else 0)) is int
    )


def valid_seasons(seasons: list, operation: str) -> bool:
    if not isinstance(seasons, list):
        return False
    for season in seasons:
        if not isinstance(season, dict) or type(season.get("number")) is not int:
            return False
        episodes = season.get("episodes")
        if not isinstance(episodes, list) or not all(
            valid_episode(episode, operation) for episode in episodes
        ):
            return False
    return True


class TraktObject:
    def __init__(
        self,
        data: dict | None = None,
        show: Optional["TraktObject"] = None,
        keys: list | None = None,
    ) -> None:
        self._data = data or {}
        self._keys = keys
        self.show = show
        self.pk = (self._data.get("season"), self._data.get("number"))
        self.episodes = self._build_episodes()

    def _build_episodes(self) -> dict:
        episodes = {}
        for season in self._data.get("seasons", []) or []:
            for episode in season.get("episodes", []) or []:
                item = dict(episode)
                item.setdefault("season", season.get("number"))
                episodes[item.get("number")] = TraktObject(item, show=self)
        return episodes

    def __getattr__(self, name: str) -> Any:
        try:
            return self._data[name]
        except KeyError:
            raise AttributeError(name)

    @property
    def keys(self) -> list:
        if self._keys is not None:
            return self._keys
        return list((self._data.get("ids") or {}).items())

    def to_dict(self) -> dict:
        return dict(self._data)

    def __repr__(self) -> str:
        return repr(self._data)


class TraktSeason:
    def __init__(self, data: dict) -> None:
        self._data = data
        self.number = data.get("number")
        self.episodes = {}
        for episode in data.get("episodes", []) or []:
            item = dict(episode)
            item.setdefault("season", self.number)
            self.episodes[item.get("number")] = TraktObject(
                item, keys=[(self.number, item.get("number"))]
            )

    def __repr__(self) -> str:
        return repr(self._data)


class TraktClient:
    api_url = "https://api.trakt.tv"
    auth_url = "https://auth.trakt.tv"
    max_retry_after = 60

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        user_agent: str,
        proxy_url: str | None = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.user_agent = user_agent
        self.proxy_url = proxy_url
        self._write_lock = threading.Lock()
        self._next_write = 0.0

    def _wait_for_write_slot(self) -> None:
        with self._write_lock:
            delay = self._next_write - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self._next_write = time.monotonic() + 1

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        authorization: dict | None = None,
        timeout: int = 30,
        retry: bool = True,
        include_headers: bool = False,
        include_error_code: bool = False,
        base_url: str | None = None,
        sync_response: bool = False,
    ) -> Any:
        url = (base_url or self.api_url) + path
        data = dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Content-Type": "application/json",
            "trakt-api-version": "2",
            "trakt-api-key": self.client_id,
            "User-Agent": self.user_agent,
        }
        if authorization and authorization.get("access_token"):
            headers["Authorization"] = "Bearer {}".format(authorization["access_token"])

        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = urllib.request.build_opener()
        if self.proxy_url:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler(
                    {"http": self.proxy_url, "https": self.proxy_url}
                )
            )

        response = None
        try:
            if "Authorization" in headers and method in ("POST", "PUT", "DELETE"):
                self._wait_for_write_slot()
            with opener.open(request, timeout=timeout) as response:
                if sync_response and response.status == 206:
                    raise SyncResponse(
                        path, response.status, response.headers, None
                    ).error("Partial Trakt response")
                raw = response.read().decode("utf-8")
                data = loads(raw) if raw else None
                if sync_response:
                    return SyncResponse(path, response.status, response.headers, data)
                if include_error_code:
                    return data, None
                if include_headers:
                    return data, response.headers
                return data
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and retry:
                delay = retry_delay(
                    exc.headers.get("Retry-After"), allow_date=sync_response
                )
                if (
                    delay is None
                    and sync_response
                    and authorization
                    and exc.headers.get("Retry-After") is None
                ):
                    delay = uniform(1, 2)
                if delay is not None and delay <= self.max_retry_after:
                    logger.debug(
                        f"Trakt rate limit reached: retrying {method} {path} after {delay} seconds"
                    )
                    time.sleep(delay)
                    return self.request(
                        method,
                        path,
                        body,
                        authorization=authorization,
                        timeout=timeout,
                        retry=False,
                        include_headers=include_headers,
                        include_error_code=include_error_code,
                        base_url=base_url,
                        sync_response=sync_response,
                    )
            if exc.code == 401 and authorization and authorization.get("refresh_token"):
                raise
            logger.debug(f"Trakt request failed: {method} {path} -> {exc.code}")
            if sync_response:
                raise TraktSyncError.from_http(method, path, exc) from exc
            if include_error_code:
                return None, exc.code
            return None
        except (OSError, HTTPException, UnicodeDecodeError, JSONDecodeError) as exc:
            if sync_response:
                if response is not None:
                    raise SyncResponse(
                        path, response.status, response.headers, None
                    ).error(f"Invalid {method} response: {exc}") from exc
                raise TraktSyncError(
                    f"{method} {path} failed: {exc}", path=path
                ) from exc
            if not isinstance(exc, (urllib.error.URLError, TimeoutError)):
                raise
            logger.debug(f"Trakt request failed: {method} {path} -> {exc}")
            if include_error_code:
                return None, None
            return None

    def build_path(self, path: str, params: dict | None = None) -> str:
        if not params:
            return path
        clean_params = {k: v for k, v in params.items() if v is not None}
        if not clean_params:
            return path
        separator = "&" if "?" in path else "?"
        return f"{path}{separator}{urllib.parse.urlencode(clean_params)}"


class traktAPI:
    # Placeholders for build-time injection
    __client_id: str = "TRAKT_CLIENT_ID_PLACEHOLDER"
    __client_secret: str = "TRAKT_CLIENT_SECRET_PLACEHOLDER"
    authorization: dict | None = None
    authDialog: deviceAuthDialog.DeviceAuthDialog | None = None
    client: TraktClient | None = None

    def __init__(self, force: bool = False) -> None:
        logger.debug("Initializing.")

        proxyURL = checkAndConfigureProxy()

        # Configure
        client_id = os.environ.get("TRAKT_CLIENT_ID")
        client_secret = os.environ.get("TRAKT_CLIENT_SECRET")

        if not client_id or not client_secret:
            client_id = deobfuscate(self.__client_id)
            client_secret = deobfuscate(self.__client_secret)

        user_agent = f"Kodi script.trakt/{__addonversion__}"
        self.client = TraktClient(client_id, client_secret, user_agent, proxyURL)

        if getSetting("authorization") and not force:
            self.authorization = loads(getSetting("authorization"))
        else:
            last_reminder = getSettingAsInt("last_reminder")
            now = int(time.time())
            if last_reminder >= 0 and last_reminder < now - (24 * 60 * 60) or force:
                self.login()

    def login(self) -> None:
        # Request new device code
        if not self.client:
            return

        code = self.client.request(
            "POST",
            "/oauth/device/code",
            {"client_id": self.client.client_id},
            timeout=90,
            base_url=self.client.auth_url,
        )

        if not code:
            logger.debug("Error can not reach trakt")
            notification(getString(32024), getString(32023))
            return

        logger.debug(
            'Enter the code "{}" at {} to authenticate your account'.format(
                code.get("user_code"), code.get("verification_url")
            )
        )

        self.authDialog = deviceAuthDialog.DeviceAuthDialog(
            "script-trakt-DeviceAuthDialog.xml",
            __addon__.getAddonInfo("path"),
            code=code.get("user_code"),
            url=code.get("verification_url"),
        )
        poller = threading.Thread(target=self._poll_device_token, args=(code,))
        poller.daemon = True
        poller.start()

        self.authDialog.doModal()

        del self.authDialog

    def _poll_device_token(self, code: dict) -> None:
        if not self.client:
            return
        started_at = int(time.time())
        expires_in = code.get("expires_in", 600)
        interval = code.get("interval", 5)
        while int(time.time()) - started_at < expires_in:
            token, error_code = self.client.request(
                "POST",
                "/oauth/device/token",
                {
                    "code": code.get("device_code"),
                    "client_id": self.client.client_id,
                    "client_secret": self.client.client_secret,
                },
                timeout=90,
                include_error_code=True,
                base_url=self.client.auth_url,
            )
            if token and token.get("access_token"):
                self.on_authenticated(token)
                return
            if error_code == 400:
                time.sleep(interval)
                continue
            if error_code == 429:
                interval += 1
                time.sleep(interval)
                continue
            if error_code in (404, 409, 410, 418):
                logger.debug(f"Device authentication stopped with status {error_code}")
                self.on_expired()
                return
            time.sleep(interval)
        self.on_expired()

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        authorized: bool = False,
        timeout: int = 30,
        include_headers: bool = False,
        retry: bool = True,
        sync_response: bool = False,
    ) -> Any:
        if not self.client:
            if sync_response:
                raise TraktSyncError("No Trakt client", path=path)
            return None

        def send(allow_retry: bool) -> Any:
            return self.client.request(
                method,
                path,
                body,
                authorization=self.authorization if authorized else None,
                timeout=timeout,
                retry=allow_retry,
                include_headers=include_headers,
                sync_response=sync_response,
            )

        try:
            return send(retry)
        except urllib.error.HTTPError as exc:
            if (
                exc.code == 401
                and authorized
                and self.authorization
                and self.authorization.get("refresh_token")
            ):
                refreshed = self.client.request(
                    "POST",
                    TOKEN,
                    {
                        "refresh_token": self.authorization.get("refresh_token"),
                        "client_id": self.client.client_id,
                        "client_secret": self.client.client_secret,
                        "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
                        "grant_type": "refresh_token",
                    },
                    timeout=90,
                    retry=False,
                    sync_response=sync_response,
                )
                if sync_response:
                    tokens = refreshed.data
                    if (
                        not isinstance(tokens, dict)
                        or not isinstance(tokens.get("access_token"), str)
                        or not BEARER_TOKEN.fullmatch(tokens["access_token"])
                        or not isinstance(tokens.get("refresh_token"), str)
                        or not tokens["refresh_token"].strip()
                        or not tokens["refresh_token"].isprintable()
                    ):
                        raise refreshed.error("Invalid Trakt token response")
                    refreshed = tokens
                if refreshed:
                    self.on_token_refreshed(refreshed)
                    if not retry:
                        return None
                    try:
                        return send(False)
                    except urllib.error.HTTPError as replay_error:
                        if not sync_response:
                            raise
                        raise TraktSyncError.from_http(
                            method, path, replay_error
                        ) from replay_error
            logger.debug(f"Trakt request failed: {method} {path} -> {exc.code}")
            if sync_response:
                raise TraktSyncError.from_http(method, path, exc) from exc
            return None

    def _get(
        self,
        path: str,
        authorized: bool = False,
        timeout: int = 30,
        include_headers: bool = False,
        retry: bool = True,
        sync_response: bool = False,
    ) -> Any:
        return self._request(
            "GET",
            path,
            authorized=authorized,
            timeout=timeout,
            include_headers=include_headers,
            retry=retry,
            sync_response=sync_response,
        )

    def _post(
        self,
        path: str,
        body: dict,
        authorized: bool = True,
        timeout: int = 30,
        retry: bool = True,
    ) -> Any:
        return self._request(
            "POST",
            path,
            body=body,
            authorized=authorized,
            timeout=timeout,
            retry=retry,
        )

    def _get_all_pages(
        self,
        path: str,
        authorized: bool = False,
        timeout: int = 90,
        limit: int = 100,
        params: dict | None = None,
        require_complete: bool = False,
    ) -> list:
        if not self.client:
            if require_complete:
                raise TraktSyncError(f"Could not read {path} from Trakt", path=path)
            return []

        results = []
        page = 1
        page_count = 1
        item_count = None
        while page <= page_count:
            query = {"page": page, "limit": limit}
            if params:
                query.update(params)
            page_path = self.client.build_path(path, query)
            response = self._get(
                page_path,
                authorized=authorized,
                timeout=timeout,
                include_headers=True,
                sync_response=require_complete,
            )
            if not response:
                if require_complete:
                    raise TraktSyncError(
                        f"Could not read page {page} of {path} from Trakt", path=path
                    )
                break

            if require_complete:
                data, headers = response.data, response.headers
            else:
                data, headers = response
            if require_complete and (
                not isinstance(data, list)
                or not all(valid_sync_item(SYNC_READS[path], item) for item in data)
            ):
                raise response.error(f"Invalid page {page}")
            if data:
                if isinstance(data, list):
                    results.extend(data)
                else:
                    results.append(data)

            try:
                if require_complete and "X-Pagination-Item-Count" in headers:
                    count = int(headers["X-Pagination-Item-Count"])
                    if item_count is not None and count != item_count:
                        raise response.error("Item count changed")
                    item_count = count
                reported_page_count = int(
                    headers.get("X-Pagination-Page-Count", page_count)
                )
                if require_complete and (
                    reported_page_count < 0
                    or (not data and reported_page_count > 1)
                    or (reported_page_count == 0 and data)
                    or (page > 1 and reported_page_count != page_count)
                    or int(headers.get("X-Pagination-Page", page)) != page
                ):
                    raise response.error("Pagination changed")
                page_count = reported_page_count
            except (TypeError, ValueError):
                if require_complete:
                    raise response.error("Invalid pagination") from None
                page_count = page
            page += 1

        if item_count is not None and len(results) != item_count:
            raise response.error("Incomplete results")
        return results

    def _get_all_ratings(
        self, media_type: str, *, require_complete: bool = False
    ) -> list:
        results = []
        for _, path in rating_paths(media_type):
            entries = self._get_all_pages(
                path, authorized=True, timeout=90, require_complete=require_complete
            )
            results.extend(entries)
        return results

    def _merge_object(
        self, store: dict, item: dict, media_key: str, metadata_keys: Iterable[str]
    ) -> None:
        media = item.get(media_key) or item
        metadata = {field: item[field] for field in metadata_keys if field in item}
        ids = media.get("ids") or {}
        key = ids.get("trakt") or media.get("title") or len(store)
        existing = store.get(key)
        merged = existing.to_dict() if existing else {}
        for field in ("title", "year"):
            if field in media:
                merged.setdefault(field, media[field])
        merged["ids"] = {
            **ids,
            **{name: value for name, value in merged.get("ids", {}).items() if value},
        }
        merged.update(metadata)
        if media_key == "movie":
            self._normalize_video(merged, metadata)
        store[key] = TraktObject(merged)

    def _normalize_video(self, merged: dict, incoming: dict) -> None:
        if "plays" in incoming:
            merged["watched"] = 1 if incoming["plays"] > 0 else 0
        elif "watched" not in merged:
            merged["watched"] = 1 if merged.get("plays", 0) > 0 else 0
        if "plays" not in merged:
            merged["plays"] = 0
        if "collected_at" in incoming:
            merged["collected"] = 1
        elif "collected" not in merged:
            merged["collected"] = 1 if merged.get("collected_at") else 0
        merged.setdefault("in_watchlist", 0)
        merged.setdefault("progress", None)
        merged.setdefault("last_watched_at", None)
        merged.setdefault("collected_at", None)
        merged.setdefault("paused_at", None)

    def _merge_show(
        self, store: dict, item: dict, metadata_keys: Iterable[str]
    ) -> None:
        show = dict(item.get("show") or item)
        incoming_seasons = item.get("seasons", show.get("seasons", []))
        if item.get("season"):
            season = dict(item["season"])
            for key in metadata_keys:
                if key in item:
                    season[key] = item[key]
            incoming_seasons = [season]
        elif item.get("episode"):
            episode = dict(item["episode"])
            for key in metadata_keys:
                if key in item:
                    episode[key] = item[key]
            incoming_seasons = [
                {"number": episode.get("season"), "episodes": [episode]}
            ]
        else:
            for key in metadata_keys:
                if key in item:
                    show[key] = item[key]
        ids = show.get("ids") or {}
        key = ids.get("trakt") or show.get("title") or len(store)
        existing = store.get(key)
        merged = existing.to_dict() if existing else {}
        merged.update(show)
        merged["seasons"] = self._merge_seasons(
            merged.get("seasons", []), incoming_seasons
        )
        store[key] = TraktObject(merged)

    def _merge_seasons(self, existing: list, incoming: list) -> list:
        seasons = {season.get("number"): dict(season) for season in existing or []}
        for season in incoming or []:
            number = season.get("number")
            merged = seasons.get(number, {"number": number})
            merged["episodes"] = self._merge_episodes(
                merged.get("episodes", []), season.get("episodes", [])
            )
            for key, value in season.items():
                if key != "episodes":
                    merged[key] = value
            seasons[number] = merged
        return list(seasons.values())

    def _merge_episodes(self, existing: list, incoming: list) -> list:
        episodes = {episode.get("number"): dict(episode) for episode in existing or []}
        for episode in incoming or []:
            number = episode.get("number")
            merged = episodes.get(number, {"number": number})
            merged.update(episode)
            self._normalize_video(merged, episode)
            episodes[number] = merged
        return list(episodes.values())

    def on_aborted(self) -> None:
        """Triggered when device authentication was aborted (either with `DeviceOAuthPoller.stop()`
        or via the "poll" event)"""

        logger.debug("Authentication aborted")
        if self.authDialog:
            self.authDialog.close()

    def on_authenticated(self, token: dict) -> None:
        """Triggered when device authentication has been completed

        :param token: Authentication token details
        :type token: dict
        """
        self.authorization = token
        setSetting("authorization", dumps(self.authorization))
        logger.debug(f"Authentication complete: {token!r}")
        if self.authDialog:
            self.authDialog.close()
        notification(getString(32157), getString(32152), 3000)
        self.updateUser()

    def on_expired(self) -> None:
        """Triggered when the device authentication code has expired"""

        logger.debug("Authentication expired")
        if self.authDialog:
            self.authDialog.close()

    def on_poll(self, callback: Any) -> None:
        """Triggered before each poll

        :param callback: Call with `True` to continue polling, or `False` to abort polling
        :type callback: func
        """

        # Continue polling
        callback(True)

    def on_token_refreshed(self, response: dict) -> None:
        # OAuth token refreshed, save token for future calls
        self.authorization = response
        setSetting("authorization", dumps(self.authorization))

        logger.debug("Token refreshed")

    def updateUser(self) -> None:
        user = self.getUser()
        if user and "user" in user:
            setSetting("user", user["user"]["username"])
        else:
            setSetting("user", "")

    def scrobbleEpisode(
        self, show: dict, episode: dict, percent: float, status: str
    ) -> dict | None:
        if status not in ("start", "pause", "stop"):
            logger.debug("scrobble() Bad scrobble status")
            return None
        return self._post(
            f"/scrobble/{status}",
            {"show": show, "episode": episode, "progress": percent},
        )

    def scrobbleMovie(self, movie: dict, percent: float, status: str) -> dict | None:
        if status not in ("start", "pause", "stop"):
            logger.debug("scrobble() Bad scrobble status")
            return None
        return self._post(f"/scrobble/{status}", {"movie": movie, "progress": percent})

    def getShowsCollected(self, shows: dict) -> dict:
        for item in self._get_all_pages(
            SHOW_COLLECTION, authorized=True, timeout=90, require_complete=True
        ):
            self._merge_show(shows, item, ("collected_at",))
        return shows

    def getMoviesCollected(self, movies: dict) -> dict:
        for item in self._get_all_pages(
            MOVIE_COLLECTION,
            authorized=True,
            timeout=90,
            require_complete=True,
        ):
            self._merge_object(movies, item, "movie", ("collected_at",))
        return movies

    def getShowsWatched(self, shows: dict) -> dict:
        # extended=progress is required for the season/episode breakdown; without
        # it Trakt returns show-level plays only and episode watched-state can't
        # be synced. All sync endpoints are also paginated, so page through them.
        for item in self._get_all_pages(
            SHOW_HISTORY,
            authorized=True,
            timeout=90,
            params={"extended": "progress"},
            require_complete=True,
        ):
            self._merge_show(
                shows, item, ("plays", "last_watched_at", "last_updated_at", "reset_at")
            )
        return shows

    def getMoviesWatched(self, movies: dict) -> dict:
        for item in self._get_all_pages(
            MOVIE_HISTORY, authorized=True, timeout=90, require_complete=True
        ):
            self._merge_object(
                movies, item, "movie", ("plays", "last_watched_at", "last_updated_at")
            )
        return movies

    def getShowsRated(self, shows: dict, *, require_complete: bool = False) -> dict:
        for item in self._get_all_ratings("shows", require_complete=require_complete):
            self._merge_show(shows, item, ("rated_at", "rating"))
        return shows

    def getEpisodesRated(self, shows: dict, *, require_complete: bool = False) -> dict:
        for item in self._get_all_ratings(
            "episodes", require_complete=require_complete
        ):
            self._merge_show(shows, item, ("rated_at", "rating"))
        return shows

    def getMoviesRated(self, movies: dict, *, require_complete: bool = False) -> dict:
        for item in self._get_all_ratings("movies", require_complete=require_complete):
            self._merge_object(movies, item, "movie", ("rated_at", "rating"))
        return movies

    def _sync_write(self, path: str, media: dict, *, expected: str = "added") -> None:
        response = self._request(
            "POST", path, body=media, authorized=True, sync_response=True
        )
        result = response.data
        if not isinstance(result, dict) or not isinstance(result.get(expected), dict):
            raise response.error("Invalid write response")
        unmatched = result.get("not_found")
        if not isinstance(unmatched, dict) or any(
            items != [] for items in unmatched.values()
        ):
            raise response.error("Trakt could not match all items")
        if "movies" in media:
            kind, submitted = "movies", len(media["movies"])
        elif path == RATINGS and all("rating" in show for show in media["shows"]):
            kind, submitted = "shows", len(media["shows"])
        else:
            kind = "episodes"
            submitted = sum(
                len(season["episodes"])
                for show in media["shows"]
                for season in show["seasons"]
            )
        count = result[expected].get(kind)
        if (
            type(count) is not int
            or not 0 <= count <= submitted
            or (path == HISTORY and count != submitted)
        ):
            raise response.error(f"Invalid {expected} count for {kind}")

    def addRatingBatch(self, media: dict) -> None:
        self._sync_write(RATINGS, media)

    def addToCollection(self, mediaObject: dict) -> None:
        self._sync_write(COLLECTION, mediaObject)

    def removeFromCollection(self, mediaObject: dict) -> None:
        self._sync_write(REMOVE_COLLECTION, mediaObject, expected="deleted")

    def addHistoryBatch(self, media: dict) -> None:
        self._sync_write(HISTORY, media)

    def addToHistory(self, mediaObject: dict) -> dict | None:
        # don't retry this call; it may cause multiple watches
        return self._request(
            "POST",
            HISTORY,
            body=mediaObject,
            authorized=True,
            timeout=30,
            retry=False,
        )

    def addToWatchlist(self, mediaObject: dict) -> dict | None:
        return self._post("/sync/watchlist", mediaObject)

    def getShowRatingForUser(self, showId: str, idType: str = "tvdb") -> dict:
        ratings = {}
        self.getShowsRated(ratings)
        return findShowMatchInList(showId, ratings, idType)

    def getSeasonRatingForUser(
        self, showId: str, season: int, idType: str = "tvdb"
    ) -> dict:
        ratings = {}
        for item in self._get_all_ratings("seasons"):
            self._merge_show(ratings, item, ("rated_at", "rating"))
        return findSeasonMatchInList(showId, season, ratings, idType)

    def getEpisodeRatingForUser(
        self, showId: str, season: int, episode: int, idType: str = "tvdb"
    ) -> dict:
        ratings = {}
        self.getEpisodesRated(ratings)
        return findEpisodeMatchInList(showId, season, episode, ratings, idType)

    def getMovieRatingForUser(self, movieId: str, idType: str = "imdb") -> dict:
        ratings = {}
        self.getMoviesRated(ratings)
        return findMovieMatchInList(movieId, ratings, idType)

    # Send a rating to Trakt as mediaObject so we can add the rating
    def addRating(self, mediaObject: dict) -> dict | None:
        return self._post(RATINGS, mediaObject)

    # Send a rating to Trakt as mediaObject so we can remove the rating
    def removeRating(self, mediaObject: dict) -> dict | None:
        return self._post("/sync/ratings/remove", mediaObject)

    def getMoviePlaybackProgress(self) -> list[TraktObject]:
        progressMovies = []
        for item in self._get_all_pages(
            MOVIE_PLAYBACK, authorized=True, timeout=90, require_complete=True
        ):
            movie = dict(item.get("movie") or {})
            for key in ("progress", "paused_at", "id"):
                if key in item:
                    movie[key] = item[key]
            progressMovies.append(TraktObject(movie))

        return progressMovies

    def getEpisodePlaybackProgress(self) -> list[TraktObject]:
        progressEpisodes = []
        for item in self._get_all_pages(
            EPISODE_PLAYBACK,
            authorized=True,
            timeout=90,
            require_complete=True,
        ):
            show = dict(item.get("show") or {})
            episode = dict(item.get("episode") or {})
            for key in ("progress", "paused_at", "id"):
                if key in item:
                    episode[key] = item[key]
            episode.setdefault("season", episode.get("season") or item.get("season"))
            show["seasons"] = self._merge_seasons(
                show.get("seasons", []),
                [{"number": episode.get("season"), "episodes": [episode]}],
            )
            progressEpisodes.append(TraktObject(show))

        return progressEpisodes

    def getRuntimeSeconds(
        self, trakt_id: str | int, episode: tuple[int, int] | None = None
    ) -> float | None:
        if episode is None:
            path = self._movie_path(trakt_id)
        else:
            path = self._episode_path(trakt_id, *episode)
        response = self._get(f"{path}?extended=full", sync_response=True)
        result = response.data
        if not isinstance(result, dict):
            raise response.error("Invalid runtime response")
        runtime = result.get("runtime")
        if runtime is None:
            return None
        if type(runtime) not in (int, float):
            raise response.error("Invalid runtime")
        return runtime * 60 if runtime > 0 else None

    @staticmethod
    def _movie_path(movie_id: str | int) -> str:
        return "/movies/{}".format(urllib.parse.quote(str(movie_id), safe=""))

    def getMovieSummary(
        self,
        movieId: str,
        extended: str | None = None,
    ) -> TraktObject:
        path = self._movie_path(movieId)
        if self.client:
            path = self.client.build_path(path, {"extended": extended})
        result = self._get(path)
        if result is not None:
            result.setdefault("watched", False)
        return TraktObject(result or {})

    def getShowSummary(self, showId: str) -> TraktObject:
        result = self._get("/shows/{}".format(urllib.parse.quote(str(showId), safe="")))
        if result is not None:
            result.setdefault("seasons", [])
        return TraktObject(result or {})

    def getShowWithAllEpisodesList(self, showId: str) -> list:
        result = self._get(
            "/shows/{}/seasons?extended=episodes".format(
                urllib.parse.quote(str(showId), safe="")
            ),
            timeout=90,
        )
        return [TraktSeason(season) for season in result or []]

    @staticmethod
    def _episode_path(showId: str | int, season: int, episode: int) -> str:
        return "/shows/{}/seasons/{}/episodes/{}".format(
            urllib.parse.quote(str(showId), safe=""),
            season,
            episode,
        )

    def getEpisodeSummary(
        self, showId: str, season: int, episode: int, extended: str | None = None
    ) -> Any:
        path = self._episode_path(showId, season, episode)
        if self.client:
            path = self.client.build_path(path, {"extended": extended})
        result = self._get(path)
        if result is not None:
            result.setdefault("season", season)
        return TraktObject(result or {})

    def getIdLookup(self, id: str, id_type: str) -> list | None:
        result = self._get_all_pages(
            "/search/{}/{}".format(
                urllib.parse.quote(str(id_type), safe=""),
                urllib.parse.quote(str(id), safe=""),
            ),
            timeout=90,
        )
        return self._wrap_search_results(result)

    def getTextQuery(self, query: str, type: str, year: int | None) -> list | None:
        if not self.client:
            return None
        if type not in ("movie", "show", "person"):
            logger.debug(
                f"Skipping {type} text search; current Trakt API contract only exposes movie, show, and person search"
            )
            return None
        path = self.client.build_path(
            "/search/{}".format(urllib.parse.quote(str(type), safe="")),
            {"query": query, "years": year},
        )
        return self._wrap_search_results(self._get_all_pages(path, timeout=90))

    def getUser(self) -> dict | None:
        return self._get("/users/settings", authorized=True)

    def _wrap_search_results(self, result: Any) -> list | None:
        if not result:
            return None
        if not isinstance(result, list):
            result = [result]
        wrapped = []
        for item in result:
            if "episode" in item:
                show = TraktObject(item.get("show") or {})
                episode = dict(item.get("episode") or {})
                episode.setdefault("season", episode.get("season"))
                wrapped.append(TraktObject(episode, show=show))
            elif "show" in item:
                wrapped.append(TraktObject(item.get("show") or {}))
            elif "movie" in item:
                wrapped.append(TraktObject(item.get("movie") or {}))
            else:
                wrapped.append(TraktObject(item))
        return wrapped

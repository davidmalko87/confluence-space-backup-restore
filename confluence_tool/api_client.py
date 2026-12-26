# api_client.py — HTTP client for the Confluence REST API
# Author: David Malko
# Date: 2026-12-26
# Version: 1.0.4

"""ConfluenceClient wraps a requests.Session with exponential backoff, 429
rate-limit handling (Retry-After), cursor pagination (v2) and offset pagination
(v1 fallback), streaming downloads, and multipart uploads.
"""

import logging
import os
import re
import time
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

import requests
from requests.exceptions import (
    ChunkedEncodingError,
    ConnectionError,
    ContentDecodingError,
    ReadTimeout,
    RequestException,
)

from confluence_tool.config import ConfluenceConfig
from confluence_tool.utils import _replace_file

logger = logging.getLogger("confluence_tool")

# Transient HTTP status codes worth retrying.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}

# The answer got lost on the way, or only a part of it arrived.
LOST_ANSWER = (ChunkedEncodingError, ConnectionError, ContentDecodingError, ReadTimeout)


class ConfluenceApiError(Exception):
    """Raised when the Confluence API returns a non-retryable error.

    The truncated body aids debugging but may contain space content, so it must
    only ever reach the gitignored DEBUG log, never a committed artifact.
    """

    def __init__(self, status_code: int, url: str, body: str) -> None:
        self.status_code = status_code
        self.url = url
        self.body = body
        super().__init__(f"HTTP {status_code} from {url}: {body[:300]}")


# What a request can end in: an error answer, or none that is of any use.
REQUEST_ERRORS = (ConfluenceApiError, RequestException)


class ConfluenceClient:
    """HTTP client for the Confluence Cloud REST API.

    Paths passed to the methods are relative to the configured ``/wiki`` base,
    e.g. ``/api/v2/spaces`` (v2) or ``/rest/api/space`` (v1 fallback).
    """

    def __init__(
        self,
        session: requests.Session,
        base_url: str,
        config: ConfluenceConfig,
    ) -> None:
        self.session = session
        self.base_url = base_url.rstrip("/")
        self.config = config
        # Scheme://host with no path, for resolving site-root-relative links
        # (some download links already include the /wiki context path).
        parsed = urlparse(self.base_url)
        self.origin = f"{parsed.scheme}://{parsed.netloc}"

    # ------------------------------------------------------------------
    # Core HTTP verbs
    # ------------------------------------------------------------------

    def get(self, path: str, params: dict | None = None) -> dict:
        """GET with retry and rate-limit handling. Returns parsed JSON."""
        try:
            return self._request("GET", path, params=params)
        except ConfluenceApiError as exc:
            if exc.status_code < 400:  # a success without any data
                self.check_connection()
            raise

    def post(self, path: str, body: Any = None, *, once: bool = False) -> dict:
        """POST JSON (dict or list) with retry and rate-limit handling.

        ``once`` is for something that must not be created twice: if Confluence may
        have done it already, because the answer got lost or is a 5xx, the error is
        raised at once and the caller has to look before trying again.
        """
        return self._confirmed(self._request("POST", path, json_body=body, once=once))

    def put(self, path: str, body: Any = None) -> dict:
        """PUT JSON (dict or list) with retry and rate-limit handling."""
        return self._confirmed(self._request("PUT", path, json_body=body))

    def delete(self, path: str, params: dict | None = None) -> dict:
        """DELETE with retry and rate-limit handling."""
        return self._confirmed(self._request("DELETE", path, params=params))

    def check_connection(self) -> None:
        """Raise a connection error if it is not Confluence that answers.

        For use after a request went wrong: it tells one bad request from a dead line,
        on which every further request would be waited for in vain. A proxy that wants a
        new sign-in is a dead line, too: it answers everything with a web page and
        status 200.
        """
        try:
            self._request("GET", "/rest/api/user/current")
        except ConfluenceApiError as exc:
            # An error is an answer, too. A success without any data is none.
            if exc.status_code < 400:
                raise ConnectionError(f"this is no answer from Confluence: {exc}") from exc

    def _confirmed(self, answer: dict) -> dict:
        """Return the answer to a write, once it is sure that Confluence has sent it.

        An odd body is fine. But the page of a proxy has the status of a success, too, and
        a restore would record what never arrived as done, for good.
        """
        if not answer:
            self.check_connection()
        return answer

    # ------------------------------------------------------------------
    # Pagination
    # ------------------------------------------------------------------

    def paginate_iter(
        self,
        path: str,
        params: dict | None = None,
        result_key: str = "results",
        page_size: int | None = None,
    ) -> Iterator[dict]:
        """Yield items from a cursor-paginated v2 endpoint, one at a time.

        Confluence v2 returns an opaque cursor in ``_links.next``; the correct
        approach is to extract that cursor query param and resend it (never
        build cursors by hand). Yielding instead of accumulating keeps memory
        flat on large spaces.

        Args:
            path: API path (e.g. /api/v2/spaces/{id}/pages).
            params: Base query params (limit/cursor are managed here).
            result_key: JSON key holding the page of items (v2 uses "results").
            page_size: Override page size for this call.

        Yields:
            Each item dict across all pages.
        """
        size = page_size or self.config.page_size
        query = dict(params or {})
        query["limit"] = size

        while True:
            data = self.get(path, params=query)
            items = data.get(result_key) or []
            for item in items:
                yield item

            # Only a missing cursor ends the list: a page of results can be
            # empty and still point to more.
            next_href = (data.get("_links") or {}).get("next")
            cursor = _extract_query_param(next_href, "cursor") if next_href else None
            if cursor and cursor == query.get("cursor"):
                # A repeated cursor would loop. After a full page the rest is missing:
                # https://jira.atlassian.com/browse/CONFCLOUD-81834
                if len(items) >= size:
                    raise ConfluenceApiError(
                        200, f"{self.base_url}{path}", "the list repeats itself before its end")
                break
            if not cursor:
                break
            query["cursor"] = cursor

    def paginate(
        self,
        path: str,
        params: dict | None = None,
        result_key: str = "results",
        page_size: int | None = None,
    ) -> list[dict]:
        """Collect all items from a cursor-paginated v2 endpoint into a list.

        Convenience for small collections (spaces, labels, permissions). For
        large collections (pages, comments, attachments) prefer paginate_iter
        and stream to disk.
        """
        return list(self.paginate_iter(path, params, result_key, page_size))

    def paginate_offset(
        self,
        path: str,
        params: dict | None = None,
        result_key: str = "results",
        page_size: int | None = None,
    ) -> list[dict]:
        """Collect all items from an offset-paginated v1 endpoint (start/limit).

        Used for v1-only data (page restrictions, templates) that has no v2
        equivalent.
        """
        all_items: list[dict] = []
        start = 0
        size = page_size or self.config.page_size
        base = dict(params or {})

        while True:
            page = {**base, "start": start, "limit": size}
            data = self.get(path, params=page)
            items = data.get(result_key) or []
            all_items.extend(items)
            if len(items) < size or not items:
                break
            start += size

        return all_items

    # ------------------------------------------------------------------
    # Binary transfer
    # ------------------------------------------------------------------

    def download_file(self, url: str, dest_path: str, size: int | None = None) -> bool:
        """Stream a file (e.g. an attachment) to disk, following redirects.

        Attachment download links usually 302-redirect to a pre-signed media
        URL; requests follows redirects and carries auth. A link may be absolute,
        already include the /wiki context path, or be relative to /wiki — all
        three are resolved here.

        The file gets its name only once it is whole. ``size`` is the number of
        bytes it must have, if that is known: a proxy can send its sign-in page
        instead, and without a length in the answer a cut-off file looks finished.

        Returns True on success and False if the file can't be had. Raises the
        connection error if the last attempt got lost on the way.
        """
        if url.startswith("http"):
            pass
        elif url.startswith("/wiki/"):
            url = self.origin + url
        elif url.startswith("/"):
            url = self.base_url + url

        # Binary endpoints 302-redirect to a presigned media.atlassian.com URL.
        # requests follows it and strips the Authorization header on the
        # cross-host hop (correct — the media URL is presigned). Override Accept
        # so a content-negotiating endpoint streams bytes, not a JSON error.
        dl_headers = {"Accept": "*/*"}
        folder = os.path.dirname(dest_path) or "."
        # Not dest_path plus a suffix: the restore takes any file that starts with the
        # attachment's id, and Windows limits the length of a path.
        part_path = os.path.join(folder, "download.part")

        for attempt in range(1, self.config.max_retries + 1):
            resp: requests.Response | None = None
            try:
                with self.session.get(
                    url, stream=True, timeout=(10, 600), headers=dl_headers,
                ) as resp:
                    if resp.status_code != 200:
                        logger.warning(
                            "Download HTTP %d attempt %d/%d: %s",
                            resp.status_code, attempt, self.config.max_retries, url,
                        )
                        if resp.status_code not in RETRYABLE_STATUS:
                            return False
                    else:
                        os.makedirs(folder, exist_ok=True)
                        written = 0
                        with open(part_path, "wb") as f:
                            for chunk in resp.iter_content(chunk_size=self.config.chunk_size):
                                written += f.write(chunk)
                        if not size or written == size:
                            _replace_file(part_path, dest_path)
                            logger.debug("Downloaded: %s", dest_path)
                            return True
                        logger.warning(
                            "Download %d/%d has %d bytes instead of %d: %s",
                            attempt, self.config.max_retries, written, size, url,
                        )
            # Before OSError, because every error of requests is one, too.
            except RequestException as exc:
                logger.warning(
                    "Download error %d/%d: %s: %s",
                    attempt, self.config.max_retries, url, exc,
                )
                if attempt == self.config.max_retries:
                    raise
            except OSError as exc:
                logger.error("Can't save %s: %s", dest_path, exc)
                return False
            finally:
                try:
                    os.remove(part_path)
                except OSError:
                    pass  # normally there is none left
            self.wait_before_retry(attempt, resp)

        return False

    def upload_file(
        self,
        path: str,
        file_path: str,
        filename: str | None = None,
        extra_fields: dict | None = None,
    ) -> dict:
        """Upload a file as multipart form data (v1 attachment endpoint).

        Uses **PUT**, which is idempotent: it adds the attachment or, if one with
        the same filename already exists, stores a new version. (POST creates
        only and 400s on a duplicate name, which breaks re-runnable restores.)

        Confluence requires the ``X-Atlassian-Token: no-check`` header for
        multipart uploads; the session sets it globally and we reassert it here.
        The session's non-browser User-Agent is essential — a browser-like UA
        makes the XSRF filter reject the no-check bypass (see auth.py).

        Args:
            path: API path (e.g. /rest/api/content/{id}/child/attachment).
            file_path: Local path to the file.
            filename: Filename sent to Confluence (default: basename).
            extra_fields: Additional form fields (e.g. {"minorEdit": "true"}).

        Returns:
            Parsed JSON response.

        Raises:
            ConfluenceApiError: On a non-retryable HTTP error or exhausted retries.
        """
        filename = _sendable(filename or os.path.basename(file_path))
        url = f"{self.base_url}{path}"
        headers = {"X-Atlassian-Token": "no-check"}
        problem = ConfluenceApiError(0, url, "Max retries exceeded for upload")

        for attempt in range(1, self.config.max_retries + 1):
            try:
                with open(file_path, "rb") as f:
                    files: dict[str, Any] = {"file": (filename, f)}
                    resp = self.session.put(
                        url, headers=headers, files=files, data=extra_fields or {},
                    )
                time.sleep(self.config.api_delay)

                if resp.status_code in (200, 201):
                    answer = _json_object(resp) or {}
                    break
                problem = ConfluenceApiError(resp.status_code, url, resp.text)
                if resp.status_code not in RETRYABLE_STATUS:
                    raise problem
                logger.warning(
                    "Upload retry %d/%d for %s: HTTP %d",
                    attempt, self.config.max_retries, filename, resp.status_code,
                )
                self.wait_before_retry(attempt, resp)

            except LOST_ANSWER as exc:
                logger.warning(
                    "Upload connection error %d/%d for %s: %s",
                    attempt, self.config.max_retries, filename, exc,
                )
                if attempt == self.config.max_retries:
                    raise
                self.wait_before_retry(attempt)
        else:
            raise problem
        return self._confirmed(answer)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        json_body: Any = None,
        once: bool = False,
    ) -> dict:
        """Execute an HTTP request with retry and rate-limit handling.

        A GET has to bring a JSON object. An empty answer, or the web page of a proxy,
        would read as "there is nothing here", so it is asked for again and then
        raised. A write is done when the status says so: an odd body must not stop a
        long restore (but see ``_confirmed``). For ``once`` see ``post``.
        """
        url = f"{self.base_url}{path}"
        params = {name: _sendable(value) for name, value in (params or {}).items()}
        problem = ConfluenceApiError(0, url, "Max retries exceeded")

        for attempt in range(1, self.config.max_retries + 1):
            try:
                resp = self.session.request(
                    method, url,
                    params=params,
                    json=json_body,
                    timeout=self.config.read_timeout or None,
                )
                time.sleep(self.config.api_delay)
                logger.debug("%s %s -> %d", method, path, resp.status_code)

                # 202 Accepted is returned by async operations (e.g. space delete).
                success = resp.status_code in (200, 201, 202, 204)
                if success:
                    data = _json_object(resp)
                    if data is not None:
                        return data
                    logger.debug("No JSON object from %s %s: %.120s", method, path, resp.text)
                    if method != "GET":
                        return {}
                problem = ConfluenceApiError(resp.status_code, url, resp.text)
                if not success and resp.status_code not in RETRYABLE_STATUS:
                    raise problem
                # A request that was turned away for the rate limit was not carried out.
                if once and resp.status_code != 429:
                    raise problem
                logger.warning(
                    "Retry %d/%d: %s %s -> %d%s",
                    attempt, self.config.max_retries, method, path, resp.status_code,
                    " without a JSON object" if success else "",
                )
                self.wait_before_retry(attempt, resp)

            except LOST_ANSWER as exc:
                logger.warning(
                    "Connection error %d/%d: %s %s: %s",
                    attempt, self.config.max_retries, method, path, exc,
                )
                if once or attempt == self.config.max_retries:
                    raise
                self.wait_before_retry(attempt)

        raise problem

    def wait_before_retry(self, attempt: int, resp: requests.Response | None = None) -> None:
        """Sleep until the next attempt; after the last one there is none to wait for.

        Confluence can ask for a pause with Retry-After, in seconds, on a 429 and on
        some 5xx: https://developer.atlassian.com/cloud/confluence/rate-limiting/
        Otherwise the pause doubles with every attempt.
        """
        if attempt >= self.config.max_retries:
            return
        limited = resp is not None and resp.status_code == 429
        wait = min(2 ** attempt, 60 if limited else 30)
        retry_after = resp.headers.get("Retry-After", "") if resp is not None else ""
        if retry_after.isdecimal():
            wait = int(retry_after)
        if limited or retry_after:
            logger.warning(
                "%s. Waiting %ds before retry %d/%d.",
                "Rate limited (429)" if limited else f"HTTP {resp.status_code} with Retry-After",
                wait, attempt, self.config.max_retries,
            )
        time.sleep(wait)


def _sendable(value: Any) -> Any:
    """Replace half an emoji (an unpaired surrogate) in a text.

    Neither a URL nor the file name of an upload can hold it. JSON can, as an escape.
    """
    return re.sub(r"[\ud800-\udfff]", "_", value) if isinstance(value, str) else value


def _json_object(resp: requests.Response) -> dict | None:
    """Return the JSON object in an answer, or None if it holds something else."""
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _extract_query_param(href: str, key: str) -> str | None:
    """Return a single query-parameter value from a URL or path, or None."""
    try:
        qs = parse_qs(urlparse(href).query)
    except ValueError:
        return None
    values = qs.get(key)
    return values[0] if values else None

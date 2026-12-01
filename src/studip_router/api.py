"""Minimal Stud.IP JSON:API client: pagination, retries, streaming downloads."""

from __future__ import annotations

import json
import logging
import math
import re
import ssl
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import __version__
from .models import Course, Folder, RemoteFile, Semester

log = logging.getLogger(__name__)
# httpx logs every request at INFO; keep our logs focused.
logging.getLogger("httpx").setLevel(logging.WARNING)

PAGE_LIMIT = 100
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_PAGES = 1000  # 100 000 records: far more than any course has
_sleep = time.sleep  # replaced in tests
RETRY_STATUS = {429, 500, 502, 503, 504}
# C0 controls except \t \n \r, DEL and C1 controls (ESC, CSI, OSC, ...). Text from
# Stud.IP is written by other people and must never drive the terminal. "\r" stays:
# it is part of the macOS system file name "Icon\r", which is recognised and skipped.
_TERMINAL_CONTROL = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)


def _clean(value: Any) -> Any:
    """Every string in a JSON answer without terminal control characters."""
    if isinstance(value, str):
        return _TERMINAL_CONTROL.sub("", value)
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    return value


class ApiError(Exception):
    def __init__(self, message: str = "", status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # HTTP status, when the server answered

    @property
    def no_access(self) -> bool:
        """403/404: this part of the course is switched off or closed to you."""
        return self.status in (403, 404)


class AuthFailed(ApiError):
    pass


class Unreachable(ApiError):
    """No answer at all: offline, DNS, VPN needed, server down (after the retries)."""


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.astimezone()


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


# Where a Stud.IP page path starts: everything from here on is not the base address.
_PAGE_MARKERS = ("/dispatch.php", "/index.php", "/plugins.php", "/jsonapi.php", "/api.php")


def normalize_base_url(text: str) -> str:
    """The base address from what people paste: a browser URL of any Stud.IP page.

    ``studip.uni.de/dispatch.php/start?x=1`` -> ``https://studip.uni.de``; a
    sub-path the installation lives under (``/studip``) is kept.
    """
    url = text.strip()
    if not url:
        return url
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    path = parts.path
    lowered = path.casefold()
    cut = min((i for m in _PAGE_MARKERS if (i := lowered.find(m)) >= 0), default=len(path))
    path = path[:cut].rstrip("/")
    if path.casefold().endswith("/public"):  # the web root some installs expose
        path = path[: -len("/public")]
    return f"{parts.scheme}://{parts.netloc}{path}"


def base_url_problem(url: str) -> str | None:
    """Why ``url`` must not receive the password, or None if it is fine.

    Basic Auth sends the password with every request, so plain HTTP is only
    allowed for a Stud.IP running on this machine.
    """
    try:
        parts = urlsplit(url)
        _ = parts.port  # reject malformed/out-of-range ports without an internal exception
    except ValueError:
        return "has an invalid hostname or port"
    if parts.username is not None or parts.password is not None:
        return "must not contain credentials; use the username field and OS keychain"
    if parts.query or parts.fragment:
        return "must not contain a query string or fragment"
    if parts.scheme == "https" and parts.hostname:
        return None
    if parts.scheme == "http" and parts.hostname in LOCAL_HOSTS:
        return None
    if parts.scheme == "http":
        return "must start with https:// (http:// would send your password unencrypted)"
    return "must start with https://"


def ssl_context() -> ssl.SSLContext | bool:
    """Use the operating system's certificate store (works with university CAs and
    TLS-inspecting proxies that are trusted by the OS but unknown to certifi)."""
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # pragma: no cover - fall back to httpx's certifi bundle
        return True


def _dict(value: Any) -> dict[str, Any]:
    """PHP's json_encode writes an empty object as []: treat anything else as {}."""
    return value if isinstance(value, dict) else {}


def _rel_id(relationships: Any, name: str) -> str | None:
    data = _dict(_dict(relationships).get(name)).get("data")
    return data.get("id") if isinstance(data, dict) else None


class StudipClient:
    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        timeout: float = 30.0,
        max_retries: int = 4,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        if problem := base_url_problem(base_url):
            raise ApiError(f"Stud.IP address {base_url!r} {problem}")
        self.api_url = base_url.rstrip("/") + "/jsonapi.php/v1"
        self._max_retries = max_retries
        self._sleep = sleep or (lambda seconds: _sleep(seconds))
        self._http = httpx.Client(
            auth=(username, password),
            verify=ssl_context(),
            timeout=httpx.Timeout(timeout, connect=10.0),
            headers={
                "Accept": "application/vnd.api+json",
                "User-Agent": f"studip-router/{__version__}",
            },
            follow_redirects=True,
            transport=transport,
            event_hooks={"request": [self._only_secure]},
        )
        self._semesters: dict[str, Semester] = {}
        self.warnings: list[str] = []  # records skipped because the API sent surprises

    def close(self) -> None:
        self._http.close()

    def _only_secure(self, request: httpx.Request) -> None:
        """Every request, redirects included, stays on https (http only for localhost):
        a redirect to plain http would let anyone on the network swap the file."""
        url = request.url
        if url.scheme == "https" or (url.scheme == "http" and url.host in LOCAL_HOSTS):
            return
        raise ApiError(f"refused to follow a redirect to {url.scheme}://{url.host}")

    def __enter__(self) -> StudipClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- low level ---------------------------------------------------------

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Send a request with retries; caller owns the response if streaming."""
        target, origin = httpx.URL(url), httpx.URL(self.api_url)
        if (target.scheme, target.host, target.port) != (origin.scheme, origin.host, origin.port):
            raise ApiError("refused a direct API request outside the configured Stud.IP origin")
        stream = kwargs.pop("stream", False)
        for attempt in range(self._max_retries + 1):
            try:
                request = self._http.build_request(method, url, **kwargs)
                response = self._http.send(request, stream=stream)
            except httpx.TransportError as exc:
                if attempt == self._max_retries:
                    raise Unreachable(f"network error for {url}: {exc}") from exc
                delay = 2**attempt
                log.warning("network error (%s), retrying in %ss", exc, delay)
                self._sleep(delay)
                continue
            except httpx.HTTPError as exc:
                raise ApiError(f"HTTP error for {url}: {exc}") from exc
            if response.status_code in RETRY_STATUS and attempt < self._max_retries:
                delay = self._retry_after(response) or 2**attempt
                response.close()
                log.warning("HTTP %s for %s, retrying in %ss", response.status_code, url, delay)
                self._sleep(delay)
                continue
            if response.status_code == 401:
                response.close()
                raise AuthFailed("authentication failed (HTTP 401): wrong username or password")
            if response.status_code >= 400:
                response.close()
                raise ApiError(f"HTTP {response.status_code} for {url}", response.status_code)
            return response
        raise AssertionError("unreachable")

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        value = response.headers.get("Retry-After")
        try:
            seconds = float(value) if value else None
        except ValueError:
            return None
        if seconds is None or math.isnan(seconds):
            return None
        return min(max(seconds, 0.0), 60.0)

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = path if path.startswith("http") else self.api_url + path
        for attempt in range(self._max_retries + 1):
            response = self._request("GET", url, params=params, stream=True)
            try:
                return self._read_json(response, url)
            except httpx.TransportError as exc:
                if attempt == self._max_retries:
                    raise Unreachable(
                        f"network error while reading JSON from {url}: {exc}"
                    ) from exc
                self._sleep(2**attempt)
            except httpx.HTTPError as exc:
                raise ApiError(f"HTTP error while reading JSON from {url}: {exc}") from exc
        raise AssertionError("unreachable")

    @staticmethod
    def _read_json(response: httpx.Response, url: str) -> dict[str, Any]:
        try:
            body = bytearray()
            for block in response.iter_bytes(65536):
                if len(body) + len(block) > MAX_JSON_BYTES:
                    raise ApiError(f"JSON response exceeds {MAX_JSON_BYTES // (1024**2)} MB")
                body.extend(block)
            doc = json.loads(body)
        except (ValueError, RecursionError):
            kind = response.headers.get("content-type", "").split(";")[0] or "no content type"
            raise ApiError(
                f"Stud.IP sent {kind} instead of JSON for {url} - a single sign-on (SSO) "
                "login page, a maintenance page, or the JSON:API is not enabled"
            ) from None
        finally:
            response.close()
        if not isinstance(doc, dict):
            raise ApiError(f"unexpected JSON from {url}")
        try:
            return _clean(doc)
        except RecursionError:
            raise ApiError("JSON response nesting is too deep") from None

    def _paginate(
        self, path: str, params: dict[str, Any] | None = None
    ) -> Iterator[tuple[dict[str, Any], list[dict[str, Any]]]]:
        """Yield (resource, included) for every item across all pages.

        Each id is yielded once. A server that ignores ``page[offset]`` (a page with
        nothing new) or never ends (more than MAX_PAGES) is stopped, not followed.
        """
        offset = 0
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            query = {**(params or {}), "page[offset]": offset, "page[limit]": PAGE_LIMIT}
            doc = self._get_json(path, query)
            data = doc.get("data") or []
            if not isinstance(data, list):
                raise ApiError(f"unexpected JSON from {path}: data is not a list")
            included = doc.get("included") or []
            new = 0
            for item in data:
                item_id = item.get("id") if isinstance(item, dict) else None
                if isinstance(item_id, str):
                    if item_id in seen:
                        continue
                    seen.add(item_id)
                new += 1
                yield item, included
            raw_total = _dict(_dict(doc.get("meta")).get("page")).get("total")
            try:
                total = int(raw_total) if raw_total is not None else None
            except (TypeError, ValueError):
                total = None
            offset += len(data)
            if not data or (total is not None and offset >= total):
                return
            if total is None and len(data) < PAGE_LIMIT:
                return
            if not new:
                self.warnings.append(f"{path}: the server repeated a page; stopped there")
                return
        raise ApiError(f"{path}: more than {MAX_PAGES} pages, stopped (server error?)")

    # -- resources ---------------------------------------------------------

    def me(self) -> dict[str, Any]:
        data = _dict(self._get_json("/users/me").get("data"))
        if not isinstance(data.get("id"), str):
            raise ApiError("unexpected answer from Stud.IP for /users/me (no user id)")
        return {"id": data["id"], "name": _dict(data.get("attributes")).get("formatted-name", "")}

    def semesters(self) -> list[Semester]:
        if not self._semesters:
            for item, _ in self._paginate("/semesters"):
                try:
                    sem = self._semester_from(item)
                except (KeyError, TypeError, ValueError, AttributeError) as exc:
                    self._skipped(item, exc)
                    continue
                self._semesters[sem.id] = sem
        return sorted(self._semesters.values(), key=lambda s: s.start)

    def current_semester(self, now: datetime | None = None) -> Semester:
        sems = self.semesters()
        moment = now or datetime.now().astimezone()
        for sem in sems:
            if sem.contains(moment):
                return sem
        raise ApiError("could not determine the current semester")

    @staticmethod
    def _semester_from(item: dict[str, Any]) -> Semester:
        attrs = item["attributes"]
        start, end = _parse_dt(attrs["start"]), _parse_dt(attrs["end"])
        if start is None or end is None:
            raise ValueError("semester without start or end")
        return Semester(id=item["id"], title=attrs["title"], start=start, end=end)

    def courses(self, user_id: str) -> list[Course]:
        self.semesters()  # fill cache so relationships resolve
        result = []
        for item, _ in self._paginate(f"/users/{user_id}/courses"):
            try:
                rel = _dict(item.get("relationships"))
                start = _rel_id(rel, "start-semester")
                end = _rel_id(rel, "end-semester")
                attrs = item["attributes"]
                result.append(
                    Course(
                        id=item["id"],
                        title=attrs["title"],
                        start_semester=self._semesters.get(start) if start else None,
                        end_semester=self._semesters.get(end) if end else None,
                        course_type=str(attrs.get("course-type") or ""),
                    )
                )
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                self._skipped(item, exc)
        return result

    def course_groups(self, user_id: str) -> dict[str, int]:
        """The colour group (0-8) of each of your courses, as in Stud.IP's
        "My courses" and timetable. Best effort: {} when the server has none."""
        groups: dict[str, int] = {}
        try:
            for item, _ in self._paginate(f"/users/{user_id}/course-memberships"):
                group = _dict(item.get("attributes")).get("group")
                course = _rel_id(_dict(item.get("relationships")), "course")
                if isinstance(group, int) and not isinstance(group, bool) and course:
                    groups[course] = group
        except ApiError as exc:
            if isinstance(exc, AuthFailed):
                raise
            log.info("no course colours from Stud.IP: %s", exc)
        return groups

    def folders(self, course_id: str) -> list[Folder]:
        result = []
        for item, _ in self._paginate(f"/courses/{course_id}/folders"):
            try:
                attrs = item.get("attributes") or {}
                parent = _rel_id(_dict(item.get("relationships")), "parent")
                result.append(
                    Folder(
                        id=item["id"],
                        name=attrs.get("name") or "",
                        parent_id=parent,
                        folder_type=attrs.get("folder-type") or "",
                    )
                )
            except (KeyError, TypeError, AttributeError) as exc:
                self._skipped(item, exc)
        return result

    def files(self, course_id: str) -> list[RemoteFile]:
        folders = {f.id: f for f in self.folders(course_id)}
        result = []
        for item, _ in self._paginate(f"/courses/{course_id}/file-refs"):
            try:
                attrs = item["attributes"]
                rel = _dict(item.get("relationships"))
                parent = _rel_id(rel, "parent")
                chdate = _parse_dt(attrs.get("chdate") or attrs.get("mkdate"))
                if chdate is None or not attrs.get("name"):
                    raise ValueError("missing name or date")
                result.append(
                    RemoteFile(
                        id=item["id"],
                        course_id=course_id,
                        name=attrs["name"],
                        folder_path=folder_path(folders, parent),
                        size=int(attrs.get("filesize") or 0),
                        chdate=chdate,
                        mime_type=attrs.get("mime-type") or "",
                        description=attrs.get("description") or "",
                        downloadable=bool(attrs.get("is-downloadable", True)),
                        content_id=_rel_id(rel, "file") or "",
                        folder_type=folders[parent].folder_type if parent in folders else "",
                    )
                )
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                self._skipped(item, exc)
        return result

    def courseware_files(self, course_id: str) -> list[RemoteFile]:
        """Files attached to Courseware blocks of a course (download, video, audio, ...).

        Uses ``include`` to load all pages, containers and blocks of a unit in two
        requests; only the file metadata needs one request per file.
        """
        try:
            units = [item for item, _ in self._paginate(f"/courses/{course_id}/courseware-units")]
        except AuthFailed:
            raise
        except ApiError as exc:
            if exc.no_access:
                return []
            raise
        file_ids: dict[str, str] = {}  # file-ref id -> page path
        for unit in units:
            if not isinstance(unit, dict):
                continue
            root = _rel_id(unit.get("relationships") or {}, "structural-element")
            if not root:
                continue
            elements: dict[str, dict] = {}
            included: list[dict] = []
            try:
                doc = self._get_json(
                    f"/courseware-structural-elements/{root}", {"include": "containers.blocks"}
                )
                root_data = doc.get("data")
                if not isinstance(root_data, dict):
                    continue
                elements[root] = root_data
                included += doc.get("included") or []
                last_inc: list[dict[str, Any]] | None = None
                for item, inc in self._paginate(
                    f"/courseware-structural-elements/{root}/descendants",
                    {"include": "containers.blocks"},
                ):
                    elements[item["id"]] = item
                    if inc is not last_inc:
                        included += inc
                        last_inc = inc
            except ApiError as exc:
                # One unit closed to you (403/404) must not close the whole course:
                # its normal files and the other units are still synced.
                if isinstance(exc, AuthFailed) or not exc.no_access:
                    raise
                self.warnings.append(f"{course_id}: a Courseware unit is closed to you, skipped")
                continue
            containers = {x["id"]: x for x in included if x.get("type") == "courseware-containers"}
            for block in (x for x in included if x.get("type") == "courseware-blocks"):
                container = containers.get(_rel_id(block.get("relationships") or {}, "container"))
                element_id = _rel_id(
                    (container or {}).get("relationships") or {}, "structural-element"
                )
                page = _page_path(elements, element_id, root)
                for fid in _payload_file_ids((block.get("attributes") or {}).get("payload")):
                    file_ids.setdefault(fid, page)
        result = []
        for fid, page in file_ids.items():
            try:
                item = self._get_json(f"/file-refs/{fid}")["data"]
                attrs = item["attributes"]
                chdate = _parse_dt(attrs.get("chdate") or attrs.get("mkdate"))
                if chdate is None or not attrs.get("name"):
                    raise ValueError("missing name or date")
                result.append(
                    RemoteFile(
                        id=item["id"],
                        course_id=course_id,
                        name=attrs["name"],
                        folder_path=f"Courseware/{page}".rstrip("/"),
                        size=int(attrs.get("filesize") or 0),
                        chdate=chdate,
                        mime_type=attrs.get("mime-type") or "",
                        description=attrs.get("description") or "",
                        downloadable=bool(attrs.get("is-downloadable", True)),
                        content_id=_rel_id(_dict(item.get("relationships")), "file") or "",
                        folder_type="Courseware",
                    )
                )
            except AuthFailed:
                raise
            except ApiError as exc:
                self.warnings.append(f"courseware file {fid}: {exc}")
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                self._skipped({"id": fid}, exc)
        return result

    def courseware_units(self, course_id: str) -> int:
        """Number of Courseware units (content there is not synced)."""
        try:
            doc = self._get_json(f"/courses/{course_id}/courseware-units", {"page[limit]": 1})
        except AuthFailed:
            raise
        except ApiError:
            return 0
        total = _dict(_dict(doc.get("meta")).get("page")).get("total")
        return int(total) if total is not None else len(doc.get("data") or [])

    def _skipped(self, item: Any, exc: Exception) -> None:
        item_id = item.get("id", "?") if isinstance(item, dict) else "?"
        message = f"skipped unexpected API record {item_id}: {exc!r}"
        log.warning(message)
        self.warnings.append(message)

    def download(self, file_id: str, sink: Callable[[bytes], None], chunk: int = 1 << 16) -> None:
        """Stream a file's content into ``sink`` chunk by chunk."""
        response = self._request("GET", f"{self.api_url}/file-refs/{file_id}/content", stream=True)
        try:
            for block in response.iter_bytes(chunk):
                sink(block)
        finally:
            response.close()


def _payload_file_ids(payload: Any) -> list[str]:
    """File-ref ids referenced by a Courseware block payload."""
    if not isinstance(payload, dict):
        return []
    ids: list[str] = []
    for key, value in payload.items():
        if key in ("file_id", "file_ref_id") and isinstance(value, str) and value:
            ids.append(value)
        elif key in ("file_ids", "files") and isinstance(value, list):
            ids += [
                v if isinstance(v, str) else v.get("id", "")
                for v in value
                if isinstance(v, (str, dict))
            ]
    return [i for i in ids if i]


def _page_path(elements: dict[str, dict], element_id: str | None, root: str) -> str:
    """Titles from the unit's first level down to the page, e.g. "Setup/Install"."""
    parts: list[str] = []
    seen: set[str] = set()
    while element_id and element_id in elements and element_id != root and element_id not in seen:
        seen.add(element_id)
        element = elements[element_id]
        parts.append(((element.get("attributes") or {}).get("title") or "").replace("/", "-"))
        element_id = _rel_id(element.get("relationships") or {}, "parent")
    return "/".join(reversed([p for p in parts if p]))


def folder_path(folders: dict[str, Folder], folder_id: str | None) -> str:
    """Path of a folder below the course root folder, e.g. "Übungen/Blatt 1"."""
    parts: list[str] = []
    seen: set[str] = set()
    while folder_id and folder_id in folders and folder_id not in seen:
        seen.add(folder_id)
        folder = folders[folder_id]
        if folder.parent_id is None:  # root folder carries the course name
            break
        parts.append(folder.name)
        folder_id = folder.parent_id
    return "/".join(reversed(parts))

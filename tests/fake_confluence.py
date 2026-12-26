# fake_confluence.py — In-memory Confluence Cloud stand-in for end-to-end tests
# Author: David Malko
# Date: 2026-12-26
# Version: 1.0.4

"""A small HTTP server that answers like the parts of Confluence Cloud this
tool uses.

It listens on 127.0.0.1, so the tests go through the real client: JSON bodies,
cursors, redirects, multipart uploads, retries and dropped connections, with no
network and no account. Only behaviour that a backup or a restore depends on is
modelled. Where Confluence's behaviour isn't obvious, the source is named next
to the rule. Names and limits of parameters follow Atlassian's description of the API:
https://dac-static.atlassian.com/cloud/confluence/openapi-v2.v3.json
"""

import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

ME = "acc-me"


@dataclass
class Failure:
    """One injected fault, used up after `times` matching requests."""

    method: str
    pattern: str
    status: int = 500
    body: Any = None
    times: int = 1
    contains: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    drop: bool = False  # close the connection instead of answering
    after: bool = False  # carry the request out first; only its answer goes wrong
    cut: int | None = None  # answer properly, but break off after this many bytes


def now() -> str:
    """Return the current time the way Confluence writes it."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class ConfluenceError(Exception):
    """An error answer, raised by a route and sent by the handler."""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.payload = {"errors": [{"status": status, "title": message, "detail": None}]}
        super().__init__(message)


class FakeConfluence:
    """Spaces, pages, blog posts, users and groups in memory, over HTTP."""

    def __init__(self) -> None:
        self.spaces: dict[str, dict] = {}
        self.content: dict[str, dict] = {}
        self.users = {ME: "Restore Robot"}
        self.groups: dict[str, str] = {}
        self.files: dict[str, bytes] = {}
        self.page_limit = 250
        # An answer can hold no items and still point to a next page.
        self.empty_first_page = False
        self.failures: list[Failure] = []
        self.calls: list[tuple[str, str]] = []
        self._next_id = 1000
        self._lock = threading.RLock()

        fake = self

        class Handler(BaseHTTPRequestHandler):
            """Bridges HTTP requests to `FakeConfluence.handle`."""

            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True  # saves 40 ms per request

            def _serve(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                fake.handle(self, self.rfile.read(size))

            do_GET = do_POST = do_PUT = _serve

            def log_message(self, *args: Any) -> None:
                """Keep the test output clean."""

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        # The poll interval is how long close() takes.
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self) -> None:
        """Stop the server."""
        self._server.shutdown()
        self._server.server_close()

    # ------------------------------------------------------------------
    # Test-side helpers
    # ------------------------------------------------------------------

    def new_id(self) -> str:
        """Return the next numeric id as a string."""
        self._next_id += 1
        return str(self._next_id)

    def add_space(self, key: str, name: str | None = None) -> dict:
        """Create a space together with its homepage, as Confluence does."""
        space = {
            "id": self.new_id(), "key": key, "name": name or key.title(),
            "labels": [], "properties": [], "permissions": [],
        }
        self.spaces[space["id"]] = space
        space["homepageId"] = self.add_page(key, f"{space['name']} Home", "<p>Welcome</p>")
        return space

    def space(self, key: str) -> dict | None:
        """Return a space by key."""
        return next((s for s in self.spaces.values() if s["key"] == key), None)

    def add_page(
        self, space_key: str, title: str, body: str = "", parent: str | None = None,
        kind: str = "pages", **extra: Any,
    ) -> str:
        """Create a page or blog post and return its id."""
        content_id = self.new_id()
        self.content[content_id] = {
            "id": content_id, "kind": kind, "status": "current", "title": title,
            "spaceId": self.space(space_key)["id"], "parentId": parent,
            "authorId": "acc-ann", "createdAt": "2026-01-02T10:00:00.000Z",
            "version": {
                "number": 1, "message": "", "authorId": "acc-ann",
                "createdAt": "2026-01-02T10:00:00.000Z",
            },
            "body": body, "attachments": [], "footer-comments": [], "inline-comments": [],
            "labels": [], "properties": [], "versions": [], "restrictions": {},
            "position": int(content_id), **extra,
        }
        return content_id

    def edit(self, content: dict, text: str) -> None:
        """Let somebody add text to a page or blog post, as in the editor."""
        self._save_version(content, content["body"] + text, "acc-ann", "")

    def add_comment(
        self, content_id: str, body: str, created: str = "2026-01-03T10:00:00.000Z",
        author: str = "acc-ann",
    ) -> str:
        """Add a footer comment to a page or blog post."""
        comment_id = self.new_id()
        self.content[content_id]["footer-comments"].append({
            "id": comment_id, "text": body,
            "version": {"number": 1, "authorId": author, "createdAt": created},
        })
        return comment_id

    def add_attachment(self, content_id: str, title: str, data: bytes) -> str:
        """Attach a file to a page or blog post."""
        att_id = f"att{self.new_id()}"
        self.files[att_id] = data
        self.content[content_id]["attachments"].append(
            {"id": att_id, "title": title, "fileSize": len(data)}
        )
        return att_id

    def fail(self, method: str, pattern: str, **options: Any) -> Failure:
        """Make the next matching request(s) fail; see `Failure`."""
        failure = Failure(method, pattern, **options)
        self.failures.append(failure)
        return failure

    def in_space(self, key: str, kind: str = "pages") -> list[dict]:
        """Return the pages or blog posts of a space in creation order."""
        space_id = self.space(key)["id"]
        return [c for c in self.content.values() if c["spaceId"] == space_id and c["kind"] == kind]

    def titled(self, key: str, title: str, kind: str = "pages") -> dict:
        """Return the only page or blog post in a space with this title."""
        found = [c for c in self.in_space(key, kind) if c["title"] == title]
        assert len(found) == 1, f"{len(found)} {kind} called {title!r} in {key}"
        return found[0]

    # ------------------------------------------------------------------
    # HTTP side
    # ------------------------------------------------------------------

    def handle(self, request: BaseHTTPRequestHandler, raw: bytes) -> None:
        """Answer one HTTP request."""
        url = urlsplit(request.path)
        method, path = request.command, unquote(url.path).removeprefix("/wiki")
        headers: dict[str, str] = {}
        with self._lock:
            self.calls.append((method, path))
            fault = next(
                (
                    f for f in self.failures
                    if f.times > 0 and f.method == method and re.search(f.pattern, path)
                    and f.contains.encode() in raw
                ),
                None,
            )
            if fault:
                fault.times -= 1
            if fault is None or fault.after or fault.cut is not None:
                try:
                    status, body = self._route(method, path, parse_qs(url.query), raw, request)
                except ConfluenceError as exc:
                    status, body = exc.status, exc.payload
            if fault and fault.drop:
                request.close_connection = True
                request.connection.close()
                return
            if fault and fault.cut is None:
                status, body, headers = fault.status, fault.body, dict(fault.headers)
        if status == 302:
            headers["Location"], body = body, None
        data = body if isinstance(body, bytes) else (
            b"" if body is None else json.dumps(body).encode()
        )
        request.send_response(status)
        for name, value in headers.items():
            request.send_header(name, value)
        request.send_header("Content-Length", str(len(data)))
        request.end_headers()
        if fault and fault.cut is not None:
            data = data[:fault.cut]
            request.close_connection = True
        request.wfile.write(data)

    def _route(
        self, method: str, path: str, query: dict[str, list[str]], raw: bytes,
        request: BaseHTTPRequestHandler,
    ) -> tuple[int, Any]:
        """Dispatch a request to the right behaviour."""
        one = {name: values[0] for name, values in query.items()}
        if path.startswith("/media/"):
            return 200, self.files[path.removeprefix("/media/")]
        self._refuse_what_confluence_refuses(path, one, request)
        if match := re.fullmatch(r"/rest/api/content/(\d+)/child/attachment", path):
            return 200, self._upload(self._content(match[1]), raw, request)
        body = json.loads(raw) if raw else None

        if path == "/api/v2/spaces":
            found = [s for s in self.spaces.values() if one.get("keys") in (None, s["key"])]
            return 200, {"results": [self._space_view(s) for s in found]}
        if match := re.fullmatch(r"/api/v2/spaces/([\w-]+)(?:/(\w+))?", path):
            return self._space_route(method, match[1], match[2], one, body)
        if match := re.fullmatch(r"/api/v2/(pages|blogposts)", path):
            if method == "POST":
                return 200, self._view(self._create(match[1], body), "storage")
            return 200, self._page_of(
                [
                    self._view(c, one.get("body-format"))
                    for c in self.content.values()
                    if c["kind"] == match[1] and c["spaceId"] == one["space-id"]
                    and c["title"] == one["title"]
                ],
                one,
            )
        if match := re.fullmatch(r"/api/v2/(pages|blogposts)/(\d+)(?:/([\w-]+))?", path):
            return self._content_route(method, self._content(match[2]), match[3], one, body)
        if path == "/api/v2/footer-comments":
            target = self._content(body.get("pageId") or body.get("blogPostId"))
            return 201, {"id": self.add_comment(target["id"], body["body"]["value"], now(), ME)}

        if path == "/rest/api/space":
            return 200, self._create_space(body)
        if path == "/rest/api/user/current":
            return 200, {"accountId": ME, "displayName": self.users[ME]}
        if path == "/rest/api/user":
            if one["accountId"] not in self.users:
                raise ConfluenceError(404, "No user found")
            return 200, {"accountId": one["accountId"], "displayName": self.users[one["accountId"]]}
        if path == "/rest/api/group/picker":
            return 200, {"results": [
                {"type": "group", "id": i, "name": n}
                for i, n in self.groups.items() if one["query"].lower() in n.lower()
            ]}
        if match := re.fullmatch(r"/rest/api/content/(\d+)/child/attachment/(\w+)/download", path):
            return 302, f"{self.url}/media/{match[2]}"
        if match := re.fullmatch(r"/rest/api/content/(\d+)/label", path):
            labels = self._check_editor(self._content(match[1]), 400)["labels"]
            labels.extend(lab for lab in body if lab not in labels)
            return 200, {"results": labels}
        if match := re.fullmatch(r"/rest/api/content/(\d+)/restriction(/byOperation)?", path):
            content = self._content(match[1])
            if method == "PUT":
                self._restrict(content, body)
            return 200, self._restriction_view(content)
        raise ConfluenceError(404, f"No route for {method} {path}")

    @staticmethod
    def _refuse_what_confluence_refuses(
        path: str, one: dict[str, str], request: BaseHTTPRequestHandler,
    ) -> None:
        if "Authorization" not in request.headers:
            raise ConfluenceError(401, "Unauthorized")
        if path.startswith("/api/v2/") and int(one.get("limit") or 25) > 250:
            raise ConfluenceError(400, "limit has to be between 1 and 250")
        if one.get("body-format", "storage") not in ("storage", "atlas_doc_format"):
            raise ConfluenceError(400, "Unknown body-format")
        # Not "storage", which pages take: that blocked every backup once.
        if one.get("description-format", "plain") not in ("plain", "view"):
            raise ConfluenceError(400, "Unknown description-format")

    # ---- shapes --------------------------------------------------------

    def _content(self, content_id: str) -> dict:
        if content_id not in self.content:
            raise ConfluenceError(404, "No content found")
        return self.content[content_id]

    @staticmethod
    def _space_view(space: dict) -> dict:
        return {k: space[k] for k in ("id", "key", "name", "homepageId")}

    @staticmethod
    def _view(content: dict, body_format: str | None) -> dict:
        """Render a page; its body only in the format that was asked for."""
        view = {
            k: content[k]
            for k in ("id", "status", "title", "spaceId", "parentId", "position", "authorId",
                      "createdAt", "version")
        }
        if body_format:
            view["body"] = {
                body_format: {"representation": body_format, "value": content["body"]},
            }
        return view

    def _page_of(self, rows: list[dict], one: dict[str, str]) -> dict:
        """Cut a list to one page and point to the next one."""
        start = int(one.get("cursor") or 0)
        size = min(int(one.get("limit") or 25), self.page_limit)
        if self.empty_first_page and "cursor" not in one and rows:
            return {"results": [], "_links": {"next": "/wiki/x?cursor=0&limit=1"}}
        answer: dict = {"results": rows[start:start + size], "_links": {}}
        if start + size < len(rows):
            answer["_links"]["next"] = f"/wiki/x?limit={size}&cursor={start + size}"
        return answer

    @staticmethod
    def _restriction_view(content: dict) -> dict:
        view = {}
        for operation in ("read", "update"):
            who = content["restrictions"].get(operation) or {"user": [], "group": []}
            view[operation] = {
                "operation": operation,
                "restrictions": {
                    kind: {"results": who[kind], "size": len(who[kind])}
                    for kind in ("user", "group")
                },
            }
        return view

    # ---- behaviour -----------------------------------------------------

    def _space_route(
        self, method: str, space_id: str, part: str | None, one: dict[str, str], body: Any,
    ) -> tuple[int, Any]:
        space = self.spaces.get(space_id)
        if space is None:
            raise ConfluenceError(404, "No space found")
        if part is None:
            return 200, self._space_view(space)
        if part in ("pages", "blogposts"):
            rows = [self._view(c, one["body-format"]) for c in self.in_space(space["key"], part)]
            return 200, self._page_of(rows, one)
        if method == "POST":
            return 200, self._add_property(space["properties"], body)
        return 200, self._page_of(space[part], one)

    def _content_route(
        self, method: str, content: dict, part: str | None, one: dict[str, str], body: Any,
    ) -> tuple[int, Any]:
        if part is None:
            if method == "PUT":
                self._update(content, body)
            return 200, self._view(content, one.get("body-format"))
        if method == "POST":
            return 200, self._add_property(self._check_editor(content, 404)["properties"], body)
        rows = content[part]
        if part == "versions":
            rows = [content["version"], *reversed(rows)]
        if part.endswith("-comments"):
            rows = [
                {**{k: v for k, v in c.items() if k != "text"},
                 "body": {one["body-format"]: {"value": c["text"]}}}
                for c in rows
            ]
        return 200, self._page_of(rows, one)

    def _create_space(self, body: dict) -> dict:
        if self.space(body["key"]):
            raise ConfluenceError(400, "A space already exists with this key")
        return self._space_view(self.add_space(body["key"], body["name"]))

    def _check_title(self, space_id: str, kind: str, title: str, own_id: str = "") -> None:
        """Titles are unique in a space, those of blog posts per day.

        https://community.atlassian.com/forums/Confluence-questions/x/qaq-p/1380808
        https://jira.atlassian.com/browse/CONFCLOUD-78602
        """
        for other in self.content.values():
            if (other["spaceId"], other["kind"], other["title"]) == (space_id, kind, title) \
                    and other["id"] != own_id \
                    and (kind == "pages" or other["createdAt"][:10] == now()[:10]):
                raise ConfluenceError(
                    400, "A page with this title already exists: A page already exists with "
                    "the same TITLE in this space",
                )

    def _create(self, kind: str, body: dict) -> dict:
        space = self.spaces[body["spaceId"]]
        self._check_title(space["id"], kind, body["title"])
        parent = body.get("parentId") or (space["homepageId"] if kind == "pages" else None)
        if parent:
            self._content(parent)
        return self.content[self.add_page(
            space["key"], body["title"], body["body"]["value"], parent, kind, authorId=ME,
            createdAt=now(),
        )]

    def _update(self, content: dict, body: dict) -> None:
        self._check_editor(content, 404)
        if body["version"]["number"] != content["version"]["number"] + 1:
            raise ConfluenceError(409, "Version must be incremented")
        self._check_title(content["spaceId"], content["kind"], body["title"], content["id"])
        content["title"] = body["title"]
        self._save_version(content, body["body"]["value"], ME, body["version"].get("message", ""))

    @staticmethod
    def _save_version(content: dict, text: str, author: str, message: str) -> None:
        """Replace a body; the version before it stays in the page history."""
        content["versions"].append(content["version"])
        content["body"] = text
        content["version"] = {
            "number": content["version"]["number"] + 1, "message": message, "authorId": author,
            "createdAt": now(),
        }

    @staticmethod
    def _check_editor(content: dict, status: int) -> dict:
        """Refuse a change to a page that the API user may only view.

        Seen on a real site on 26 December 2026: whoever is on the list of viewers, while
        there is no list of editors, can comment on the page and change its restrictions,
        but not its text, files, labels or properties.
        """
        lists = content["restrictions"]
        editors = {u["accountId"] for u in (lists.get("update") or {}).get("user", ())}
        if any((lists.get("read") or {}).values()) and ME not in editors:
            raise ConfluenceError(status, "Not permitted")
        return content

    @staticmethod
    def _add_property(properties: list[dict], body: dict) -> dict:
        """Keys are unique: https://jira.atlassian.com/browse/CONFCLOUD-79576"""
        if any(p["key"] == body["key"] for p in properties):
            raise ConfluenceError(409, f"Property with key [{body['key']}] already exists")
        properties.append(body)
        return body

    def _restrict(self, content: dict, update: list[dict]) -> None:
        """Replace restrictions, with the three rules that make Confluence refuse."""
        new = {k: v for k, v in content["restrictions"].items()}
        for entry in update:
            who = entry["restrictions"]
            for user in who["user"]:
                if user["accountId"] not in self.users:
                    raise ConfluenceError(400, "No user found")
            for group in who["group"]:
                # A name is not enough: the update takes groups by id.
                if group.get("id") not in self.groups:
                    raise ConfluenceError(400, "No group found")
            new[entry["operation"]] = {"user": who["user"], "group": who["group"]}
        # An empty list lifts the restriction; an operation that isn't named keeps its list.
        new = {op: who for op, who in new.items() if any(who.values())}
        ids = {op: {u["accountId"] for u in who["user"]} for op, who in new.items()}
        groups = {op: {g["id"] for g in who["group"]} for op, who in new.items()}
        for operation in new:
            # https://community.developer.atlassian.com/t/88400
            if ME not in ids[operation]:
                raise ConfluenceError(
                    400, "Provided ContentRestrictions evicts current user (you) from: "
                    f"[{operation}]. Must include yourself in \"user\" sections",
                )
        # https://community.developer.atlassian.com/t/103298 (CHANGE-3496)
        if "read" in new and "update" in new and (
            ids["update"] - ids["read"] or groups["update"] - groups["read"]
        ):
            raise ConfluenceError(400, "An editor must also be able to view the content")
        content["restrictions"] = new

    def _upload(self, content: dict, raw: bytes, request: BaseHTTPRequestHandler) -> dict:
        self._check_editor(content, 403)
        if request.headers.get("X-Atlassian-Token") != "no-check":
            raise ConfluenceError(403, "XSRF check failed")
        boundary = re.search(r"boundary=(\S+)", request.headers["Content-Type"])[1]
        head, _, data = raw.split(f"--{boundary}".encode())[1].partition(b"\r\n\r\n")
        title = re.search(r'filename="([^"]*)"', head.decode())[1]
        existing = next((a for a in content["attachments"] if a["title"] == title), None)
        if existing:
            self.files[existing["id"]] = data[:-2]
            existing["fileSize"] = len(data) - 2
            return {"results": [existing]}
        self.add_attachment(content["id"], title, data[:-2])
        return {"results": [content["attachments"][-1]]}

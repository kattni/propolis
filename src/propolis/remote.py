"""Sharing an inbox with Propolis on another Mac.

The Mac that's signed in to GitHub shares its inbox: it runs a `RemoteServer`,
which listens only on that Mac. A tunnel you run, such as Cloudflare's, makes it
reachable from elsewhere. Propolis on another Mac connects to it with a
`RemoteClient`, and the shared inbox becomes one of its accounts. Each change
made there goes to the sharing Mac, which makes every GitHub request itself, so
its GitHub sign-in never leaves it.

The protocol is JSON over HTTP, under ``/v1``. Every request carries the
sharing Mac's code as a bearer token.

- ``GET /v1/state`` returns the inbox (see `Store.snapshot()`), with an ETag.
  With ``If-None-Match``, it returns ``304`` if the inbox hasn't changed.
- ``POST /v1/<action>`` does one thing, such as ``done``, and returns any
  result.

The sharing Mac's own triage wins. The inbox says how far its event log had
got, as ``position``, and the other Mac sends that back with each change, as
``since``. If the sharing Mac has triaged something since then, and the change
would undo or alter that, it isn't made, and the reply is ``409``, saying why.
The rest of the change is still made.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import httpx2

from .actions import add_thread, apply_to_threads, label_threads
from .events import (
    Event,
    LabelDefined,
    Labelled,
    LabelsReordered,
    MarkedDone,
    Unlabelled,
)
from .github import GitHubError, reference
from .state import ThreadState
from .store import ATTENTION, Store, made_on

#: Where the sharing Mac listens. The tunnel sends its traffic to
#: http://localhost:PORT.
PORT = 47615
API = "/v1"
MAX_BODY = 64 * 1024
MAX_THREADS_PER_ACTION = 1000
MAX_LABEL_NAME = 100
MAX_REFERENCE = 300
#: The device named on events the sharing Mac makes for Propolis on another
#: Mac, so they can be told apart from its own.
REMOTE_DEVICE = "remote"


def new_code() -> str:
    """A code for sharing. The inbox may be reachable from the internet, so
    it's long."""
    return secrets.token_urlsafe(24)


class RemoteError(Exception):
    """Why Propolis on the other Mac couldn't do something, in words for the user."""


class NotPaired(RemoteError):
    """The other Mac doesn't accept this one's code."""


class Conflict(RemoteError):
    """The other Mac had changed something since this one last saw it, so its
    change stands, and this one's wasn't made."""


def conflict_text(kept: int, total: int) -> str:
    """Why ``kept`` of ``total`` notifications weren't changed on the other
    Mac, in words for the user on this one."""
    if kept == total == 1:
        return (
            "The other Mac changed this notification after you last saw it, so "
            "your change wasn't made."
        )
    if kept == total:
        return (
            "The other Mac changed these notifications after you last saw them, "
            "so your change wasn't made."
        )
    rest = "one" if total - kept == 1 else str(total - kept)
    return (
        f"The other Mac changed {kept} of these {total} notifications after you "
        f"last saw them, so your change was only made to the other {rest}."
    )


######################################################################
# The sharing Mac: what Propolis on another Mac may do to this inbox
######################################################################


@dataclass
class Response:
    status: int
    body: dict | None = None
    headers: dict[str, str] = field(default_factory=dict)


class BadRequest(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class HostAPI:
    """Carries out requests from Propolis on another Mac on this Mac's inbox.

    Deliberately narrow: it can read and triage the inbox and manage labels,
    but there's no way to read the GitHub sign-in, change settings, or stop
    sharing.
    """

    def __init__(
        self,
        store: Store,
        github: Callable[[], object | None],
        on_change: Callable[[str], None],
        on_conflict: Callable[[str], None],
        on_refresh: Callable[[], None],
    ):
        """
        :param store: The inbox being shared.
        :param github: Returns the GitHub client, or None if not connected.
        :param on_change: Called with a description of each change made.
        :param on_conflict: Called with what the other Mac tried to change,
            such as "2 notifications", when this Mac's own change to it wins.
        :param on_refresh: Called when the other Mac asks for a refresh.
        """
        self.store = store
        self.github = github
        self.on_change = on_change
        self.on_conflict = on_conflict
        self.on_refresh = on_refresh

    async def handle(
        self, method: str, path: str, headers: dict, body: bytes
    ) -> Response:
        path = urlsplit(path).path
        try:
            if method == "GET" and path == f"{API}/state":
                return self.state(headers.get("If-None-Match"))
            if method == "POST" and path.startswith(f"{API}/"):
                try:
                    request = json.loads(body or b"{}")
                except ValueError:
                    raise BadRequest("The request isn't JSON.") from None
                if not isinstance(request, dict):
                    raise BadRequest("The request isn't a JSON object.")
                with made_on(REMOTE_DEVICE):
                    return await self.act(path.removeprefix(f"{API}/"), request)
            return Response(404, {"error": f"No such request: {method} {path}"})
        except BadRequest as exc:
            return Response(exc.status, {"error": str(exc)})
        except ValueError as exc:  # From the store, such as a duplicate label.
            return Response(400, {"error": str(exc)})

    def state(self, if_none_match: str | None) -> Response:
        payload = json.dumps(self.store.snapshot(), sort_keys=True).encode()
        etag = '"' + hashlib.sha256(payload).hexdigest()[:32] + '"'
        if if_none_match == etag:
            return Response(304, None, {"ETag": etag})
        return Response(200, json.loads(payload), {"ETag": etag})

    async def act(self, action: str, request: dict) -> Response:
        store = self.store
        # Nothing is awaited between this and making the change, so nothing
        # done here can come in between.
        here = self._changed_here(request)

        if action == "view":
            # Seeing it in Propolis, and reading it on GitHub. That doesn't
            # move it, so it can't conflict.
            return await self._github(
                _thread_ids(request),
                store.mark_seen,
                lambda c, i: c.mark_read(i),
                "read {n}",
            )
        if action == "done":
            ids, kept = self._split(request, here, action)
            response = await self._github(
                ids, store.mark_done, lambda c, i: c.mark_done(i), "marked {n} as done"
            )
            return self._kept(kept, ids, response)
        if action == "unsubscribe":
            # Only GitHub's side: the other Mac marks it as done separately, so
            # it conflicts as that would.
            ids, kept = self._split(request, here, "done")
            response = await self._github(
                ids,
                lambda ids: None,
                lambda c, i: c.unsubscribe(i),
                "unsubscribed from {n}",
            )
            return self._kept(kept, ids, response)
        if action == "label":
            label_id = self._label_id(request, True)
            ids, kept = self._split(request, here, action, label_id)
            if ids and label_id == ATTENTION:
                store.set_attention(ids, True)
                self._tell(f"flagged {_count(ids)} for Attention required")
            elif ids:
                threads = [t for i in ids if (t := store.get(i))]
                label = store.label(label_id)
                await label_threads(store, self.github(), label, threads)
                self._tell(f"moved {_count(ids)} to {label.name}")
            return self._kept(kept, ids)
        if action == "unlabel":
            label_id = self._label_id(request, True)
            ids, kept = self._split(request, here, action, label_id)
            if ids and label_id == ATTENTION:
                store.set_attention(ids, False)
                self._tell(f"cleared {_count(ids)} from Attention required")
            elif ids:
                store.set_label(label_id, ids, False)
                self._tell(f"took {_count(ids)} out of {store.label(label_id).name}")
            return self._kept(kept, ids)
        if action == "define-label":
            name = _name(request)
            flag = _bool(request, "flag_on_activity", False)
            if request.get("label") is None:
                label = store.create_label(name, flag=flag)
                self._tell(f"added the label {label.name}")
            else:
                label = store.label(self._label_id(request))
                changes = (" ".join(name.split()), flag) != (label.name, label.flag)
                if changes and _defined_here(here, label.id):
                    return self._refuse(
                        f"the label {label.name}",
                        f"The other Mac changed the label {label.name} after you "
                        "last saw it, so your change wasn't made.",
                    )
                label = store.edit_label(label.id, name, flag)
                self._tell(f"changed the label {label.name}")
            return Response(200, {"label": label.id})
        if action == "delete-label":
            label = store.label(self._label_id(request))
            if _defined_here(here, label.id) or any(
                isinstance(e, Labelled) and e.label_id == label.id for e in here
            ):
                return self._refuse(
                    f"the label {label.name}",
                    f"The other Mac changed the label {label.name}, or filed "
                    "notifications under it, after you last saw it, so it wasn't "
                    "deleted.",
                )
            store.delete_label(label.id)
            self._tell(f"deleted the label {label.name}")
            return Response(200, {"ok": True})
        if action == "reorder-labels":
            order = request.get("order")
            if not isinstance(order, list) or not all(
                isinstance(i, str) for i in order
            ):
                raise BadRequest("order must be a list of label IDs.")
            if self._reorders(order) and any(
                isinstance(e, LabelsReordered) for e in here
            ):
                return self._refuse(
                    "the label order",
                    "The other Mac reordered the labels after you last saw them, "
                    "so your order wasn't used.",
                )
            store.reorder_labels(order)
            self._tell("reordered the labels")
            return Response(200, {"ok": True})
        if action == "add":
            return await self._add(request)
        if action == "refresh":
            _outside(self.on_refresh)
            return Response(200, {"ok": True})
        raise BadRequest(f"No such action: {action!r}", 404)

    async def _github(
        self, ids: list[str], local, remote, description: str
    ) -> Response:
        """Change threads here, then on GitHub. GitHub's side is best effort:
        if it fails, the change here stands, and the failure is logged."""
        client = self.github()
        if client is None:
            return Response(503, {"error": "That Propolis isn't connected to GitHub."})
        threads = [t for i in ids if (t := self.store.get(i))]
        failures = await apply_to_threads(self.store, client, threads, local, remote)
        if threads:
            self._tell(description.format(n=_count(threads)))
        return Response(200, {"ok": True, "failed": [i for i, _ in failures]})

    async def _add(self, request: dict) -> Response:
        text = request.get("reference")
        if not isinstance(text, str) or len(text) > MAX_REFERENCE:
            raise BadRequest("reference must be text, like org/repo#123.")
        label_id = self._label_id(request) if request.get("label") else None
        if (client := self.github()) is None:
            return Response(503, {"error": "That Propolis isn't connected to GitHub."})
        try:
            thread = await add_thread(self.store, client, text, label_id)
        except GitHubError as exc:
            return Response(502, {"error": str(exc)})
        label = self.store.label(label_id) if label_id else None
        where = f" to {label.name}" if label else ""
        self._tell(f"added {reference(thread)}{where}")
        return Response(200, {"thread": thread.id})

    ######################################################################
    # Conflicts: what this Mac has triaged since the other Mac last looked
    ######################################################################

    def _changed_here(self, request: dict) -> list[Event]:
        """What's been done on this Mac since the other Mac's copy of the
        inbox was made, if the request says when that was."""
        since = request.get("since")
        if since is None:
            return []
        if type(since) is not int:
            raise BadRequest("since must be a position in the inbox's history.")
        return self.store.made_here_since(since)

    def _split(
        self,
        request: dict,
        here: list[Event],
        action: str,
        label_id: str | None = None,
    ) -> tuple[list[str], list[str]]:
        """The threads a request names: those to change, and those to keep as
        they are, because this Mac has triaged them since the other Mac last
        looked, and the change would move them."""
        triaged = {
            e.thread_id
            for e in here
            if isinstance(e, Labelled | Unlabelled | MarkedDone)
        }
        ids, kept = [], []
        for thread_id in _thread_ids(request):
            if thread_id in triaged and self._moves(thread_id, action, label_id):
                kept.append(thread_id)
            else:
                ids.append(thread_id)
        return ids, kept

    def _moves(self, thread_id: str, action: str, label_id: str | None) -> bool:
        """Whether a change would move a thread: give it a label it doesn't
        have, take one off, bring it back from done, or mark it as done, which
        takes its labels off. Doing what's already been done doesn't."""
        state = self.store.state.threads.get(thread_id) or ThreadState()
        done = state.done_at is not None
        if action == "label":
            return done or label_id not in state.labels
        if action == "unlabel":
            return label_id in state.labels
        return not done or bool(state.labels)  # Marking it as done.

    def _reorders(self, order: list[str]) -> bool:
        """Whether putting the labels in this order would change it. Any not in
        it keep their order, after it."""
        current = [label.id for label in self.store.labels()]
        given = [i for i in dict.fromkeys(order) if i in current]
        return given + [i for i in current if i not in given] != current

    def _kept(
        self, kept: list[str], changed: list[str], response: Response | None = None
    ) -> Response:
        """The response to a change to threads, unless some were kept as they
        are here."""
        response = response or Response(200, {"ok": True})
        if not kept or response.status != 200:
            return response
        return self._refuse(
            _count(kept), conflict_text(len(kept), len(kept) + len(changed))
        )

    def _refuse(self, what: str, message: str) -> Response:
        """Say that this Mac's change to ``what`` stands, and the other Mac's
        wasn't made."""
        _outside(self.on_conflict, what)
        return Response(409, {"error": message})

    def _tell(self, description: str) -> None:
        _outside(self.on_change, description)

    def _label_id(self, request: dict, attention: bool = False) -> str:
        """The label a request names. ``attention`` allows Attention required."""
        label_id = request.get("label")
        if not isinstance(label_id, str):
            raise BadRequest("label must be a label's ID.")
        if (attention and label_id == ATTENTION) or self.store.label(label_id):
            return label_id
        raise BadRequest("That label has been deleted.", 404)


def _defined_here(here: list[Event], label_id: str) -> bool:
    return any(isinstance(e, LabelDefined) and e.label_id == label_id for e in here)


def _outside(callback: Callable, *args) -> None:
    """Call back into the app. What it does about a request, such as showing
    the change and viewing the selected notification, is this Mac's own
    doing, so it runs outside the request's context, where events are named
    as the other Mac's. (See `made_on()`.)"""
    contextvars.Context().run(callback, *args)


def _thread_ids(request: dict) -> list[str]:
    ids = request.get("threads")
    if (
        not isinstance(ids, list)
        or len(ids) > MAX_THREADS_PER_ACTION
        or not all(isinstance(i, str) for i in ids)
    ):
        raise BadRequest("threads must be a list of thread IDs.")
    return ids


def _bool(request: dict, key: str, default: bool) -> bool:
    value = request.get(key, default)
    if not isinstance(value, bool):
        raise BadRequest(f"{key} must be true or false.")
    return value


def _name(request: dict) -> str:
    name = request.get("name")
    if not isinstance(name, str) or len(name) > MAX_LABEL_NAME:
        raise BadRequest(f"name must be text of up to {MAX_LABEL_NAME} characters.")
    return name


def _count(items) -> str:
    n = len(items)
    return f"{n} notification{'' if n == 1 else 's'}"


class RemoteServer:
    """Serves a `HostAPI` on 127.0.0.1, for a tunnel to forward to.

    Requests are read on worker threads, then carried out on the app's event
    loop, so the store and UI are only ever touched from the main thread.
    """

    def __init__(
        self,
        api: HostAPI,
        code: str,
        loop: asyncio.AbstractEventLoop,
        port: int = PORT,
    ):
        """:raises OSError: If the port is taken."""
        self.api = api
        #: The code. Changing it turns away a Mac using the old one.
        self.code = code
        self.loop = loop
        self.stopped = False
        self._server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
        # Never wait for request threads: they may be waiting for the loop.
        self._server.daemon_threads = True
        self._server.block_on_close = False
        self._server.remote = self
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        # Connections already open, such as a tunnel's, are turned away too.
        self.stopped = True
        self._server.shutdown()
        self._server.server_close()


class _Handler(BaseHTTPRequestHandler):
    server_version = "Propolis"
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def log_message(self, format, *args):
        pass  # Keep request details out of the app's log.

    def _handle(self, method: str):
        remote: RemoteServer = self.server.remote
        if remote.stopped:
            self.close_connection = True
            self._send(Response(503, {"error": "Propolis there has stopped sharing."}))
            return
        given = self.headers.get("Authorization", "").encode()
        expected = f"Bearer {remote.code}".encode()
        if not remote.code or not hmac.compare_digest(given, expected):
            time.sleep(1)  # Make guessing slow.
            self._send(
                Response(
                    401, {"error": "Propolis on this Mac doesn't accept that code."}
                )
            )
            return
        try:
            body = self._read_body()
        except ValueError as exc:
            self._send(Response(413, {"error": str(exc)}))
            return

        future = asyncio.run_coroutine_threadsafe(
            remote.api.handle(method, self.path, dict(self.headers), body), remote.loop
        )
        try:
            response = future.result(timeout=120)
        except Exception as exc:  # noqa: BLE001 -- report it, don't drop the request
            response = Response(500, {"error": f"Something went wrong: {exc!r}"})
        self._send(response)

    def _read_body(self) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            body = b""
            while size := int(self.rfile.readline().split(b";")[0].strip() or b"0", 16):
                body += self.rfile.read(size)
                self.rfile.readline()
                if len(body) > MAX_BODY:
                    raise ValueError("The request is too big.")
            while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                pass  # Trailers.
            return body
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("The request is too big.")
        return self.rfile.read(length) if length else b""

    def _send(self, response: Response):
        self.send_response(response.status)
        self.send_header("Cache-Control", "no-store")
        for name, value in response.headers.items():
            self.send_header(name, value)
        if response.status == 304:
            self.end_headers()
            return
        payload = json.dumps(response.body or {}).encode()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


######################################################################
# The other Mac: triaging through the sharing one
######################################################################


def check_address(url: str) -> str:
    """Tidy up a sharing Mac's address, and insist on HTTPS except locally.
    Without a scheme, it's HTTPS."""
    url = url.strip().rstrip("/")
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if not parts.hostname:
        raise ValueError(f"“{url}” isn't a web address.")
    if parts.scheme != "https" and parts.hostname not in {"localhost", "127.0.0.1"}:
        raise ValueError("The address must start with https://.")
    return url


class RemoteClient:
    """Triages through Propolis on another Mac.

    It has the same `mark_read`, `mark_done` and `unsubscribe` methods as
    `GitHubClient`, so the UI can use either.
    """

    def __init__(
        self,
        url: str,
        code: str,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
    ):
        """:raises ValueError: If ``url`` isn't an address Propolis can use."""
        self.url = check_address(url)
        self.host = urlsplit(self.url).hostname
        #: How far the shared inbox's event log had got in the copy being
        #: shown, if it said. Each change says so, so the other Mac can tell
        #: what it's done since.
        self.since: int | None = None
        self._http = httpx2.AsyncClient(
            base_url=self.url + API,
            headers={"Authorization": f"Bearer {code}", "User-Agent": "Propolis"},
            timeout=60,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> httpx2.Response:
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx2.HTTPError as exc:
            raise RemoteError(f"Couldn't reach {self.host}: {exc}") from exc

        status = response.status_code
        if status == 401:
            raise NotPaired(f"Propolis at {self.host} doesn't accept the code.")
        if status in {301, 302, 303, 307, 308}:
            raise RemoteError(
                f"{self.host} sent Propolis somewhere else, such as a sign-in page. "
                "It needs to reach Propolis on the other Mac directly."
            )
        tunnel = status in {502, 503, 504} or 520 <= status <= 530
        if tunnel and not _is_json(response):
            if status == 530 and "1033" in response.text:
                # Cloudflare's error 1033: no cloudflared is connected for the
                # tunnel, so the other Mac itself can't be reached.
                raise RemoteError(
                    f"{self.host} is there, but the other Mac's tunnel is "
                    "offline. Is that Mac awake and online, with cloudflared "
                    "running?"
                )
            # From the tunnel, which can't reach Propolis behind it.
            raise RemoteError(
                f"{self.host} is there, but Propolis isn't answering through it. Is "
                "it open on the other Mac, and sharing?"
            )
        if status >= 400:
            message = None
            if _is_json(response):
                try:
                    message = response.json()["error"]
                except (ValueError, KeyError, TypeError):
                    pass
            error = Conflict if status == 409 else RemoteError
            raise error(message or f"{self.host} returned {status}.")
        return response

    async def state(self, etag: str | None = None) -> tuple[dict | None, str | None]:
        """The shared inbox, or None if it hasn't changed since ``etag``."""
        headers = {"If-None-Match": etag} if etag else {}
        response = await self._request("GET", "/state", headers=headers)
        if response.status_code == 304:
            return None, etag
        try:
            data = response.json()
        except ValueError:
            data = None
        if not (
            isinstance(data, dict)
            and isinstance(data.get("labels"), list)
            and isinstance(data.get("threads"), list)
        ):
            raise RemoteError(f"{self.host} doesn't seem to be Propolis.")
        return data, response.headers.get("ETag")

    async def action(self, action: str, /, **params) -> dict:
        # Positional-only, so an action can itself take a ``name``.
        if self.since is not None:
            params["since"] = self.since
        response = await self._request("POST", f"/{action}", json=params)
        return response.json()

    async def mark_read(self, thread_id: str) -> None:
        await self.action("view", threads=[thread_id])

    async def mark_done(self, thread_id: str) -> None:
        await self.action("done", threads=[thread_id])

    async def unsubscribe(self, thread_id: str) -> None:
        await self.action("unsubscribe", threads=[thread_id])


def _is_json(response: httpx2.Response) -> bool:
    return response.headers.get("content-type", "").startswith("application/json")

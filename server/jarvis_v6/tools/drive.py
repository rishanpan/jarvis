"""Google Drive tools, fenced inside one folder called "Jarvis".

The scope is `drive.file`, which means Google itself only ever shows this app
the files it created — but that is a server-side promise, and the client-side
promise is stronger and cheaper to test: every path here is resolved by walking
down from the Jarvis root, so there is no argument a model can pass that reaches
a file Rishan made. `..`, absolute paths, ids and Drive query strings are all
rejected before a request is made.

Two clients, one interface: `MockDrive` (in-memory, used by every test and by the
second instance until an OAuth refresh token is configured) and `GoogleDrive`
(REST + multipart upload). `client_for(settings, db)` picks one, so the switch is
the presence of `/opt/jarvis/secrets/google-drive.json` and nothing else.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from ..config import Settings
from ..db import Database
from ..errors import ToolError
from .base import ToolContext, ToolResult

logger = logging.getLogger("jarvis.tools.drive")

FOLDER_MIME = "application/vnd.google-apps.folder"
DOC_MIME = "application/vnd.google-apps.document"
TEXT_MIME = "text/markdown"
MAX_CONTENT = 200_000
MAX_PATH = 200
MAX_LIST = 50

ROOT_META_KEY = "drive.root_id"
CLIENT: Optional["DriveClient"] = None


# --------------------------------------------------------------------- models
@dataclass
class DriveFile:
    id: str
    name: str
    mime: str
    parents: list[str] = field(default_factory=list)
    modified: float = 0.0
    size: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "mime": self.mime,
            "modified": int(self.modified),
            "size": self.size,
        }


class DriveClient:
    """What both clients implement. Async because the real one is HTTP."""

    name = "drive"

    async def ensure_root(self) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    async def find_child(self, parent: str, name: str) -> Optional[DriveFile]:
        raise NotImplementedError

    async def create_folder(self, parent: str, name: str) -> DriveFile:
        raise NotImplementedError

    async def upload(self, parent: str, name: str, content: str, mime: str) -> DriveFile:
        raise NotImplementedError

    async def update(self, file_id: str, content: str, mime: str) -> DriveFile:
        raise NotImplementedError

    async def download(self, file_id: str) -> str:
        raise NotImplementedError

    async def children(self, parent: str) -> list[DriveFile]:
        raise NotImplementedError

    async def identity(self) -> dict[str, Any]:
        """Which account, which scope, which root folder. Never assume. A15."""
        raise NotImplementedError


# ----------------------------------------------------------------------- mock
class MockDrive(DriveClient):
    """Deterministic in-memory Drive. Survives a restart via the meta table."""

    name = "mock"

    def __init__(self, db: Optional[Database] = None) -> None:
        self.db = db
        self.files: dict[str, DriveFile] = {}
        self.content: dict[str, str] = {}
        self._seq = 0
        self._root: Optional[str] = None

    def _id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq:04d}"

    async def ensure_root(self) -> str:
        if self._root:
            return self._root
        if self.db is not None:
            stored = self.db.get_meta(ROOT_META_KEY + ".mock")
            if stored and stored in self.files:
                self._root = stored
                return stored
        root = DriveFile(id="root-jarvis", name="Jarvis", mime=FOLDER_MIME)
        self.files[root.id] = root
        self._root = root.id
        if self.db is not None:
            self.db.set_meta(ROOT_META_KEY + ".mock", root.id)
        return root.id

    async def find_child(self, parent: str, name: str) -> Optional[DriveFile]:
        for file in self.files.values():
            if parent in file.parents and file.name == name:
                return file
        return None

    async def create_folder(self, parent: str, name: str) -> DriveFile:
        file = DriveFile(id=self._id("fld-"), name=name, mime=FOLDER_MIME, parents=[parent], modified=time.time())
        self.files[file.id] = file
        return file

    async def upload(self, parent: str, name: str, content: str, mime: str) -> DriveFile:
        existing = await self.find_child(parent, name)
        if existing is not None:
            self.content[existing.id] = content
            existing.modified = time.time()
            existing.size = len(content.encode("utf-8"))
            existing.mime = mime
            return existing
        file = DriveFile(
            id=self._id("doc-"), name=name, mime=mime, parents=[parent],
            modified=time.time(), size=len(content.encode("utf-8")),
        )
        self.files[file.id] = file
        self.content[file.id] = content
        return file

    async def update(self, file_id: str, content: str, mime: str) -> DriveFile:
        file = self.files[file_id]
        self.content[file_id] = content
        file.modified = time.time()
        file.size = len(content.encode("utf-8"))
        file.mime = mime
        return file

    async def download(self, file_id: str) -> str:
        if file_id not in self.content:
            raise ToolError("not_supported", "That file isn't a text file I can read.")
        return self.content[file_id]

    async def children(self, parent: str) -> list[DriveFile]:
        return sorted(
            (f for f in self.files.values() if parent in f.parents), key=lambda f: f.name.lower()
        )

    async def identity(self) -> dict[str, Any]:
        root = await self.ensure_root()
        return {
            "account": "mock-drive@example.invalid",
            "display_name": "Mock Drive",
            "visibility_scope": "drive.file",
            "root_folder": self.files[root].name if root in self.files else "Jarvis",
            "root_folder_id": root,
            "mock": True,
            "note": "This is the in-memory mock. No real Google account is behind it.",
            "observed_at": int(time.time()),
            "backend": self.name,
        }


# -------------------------------------------------------------------- google
class GoogleDrive(DriveClient):
    """REST client for the `drive.file` scope, with a cached access token."""

    name = "google"
    TOKEN_URL = "https://oauth2.googleapis.com/token"
    API = "https://www.googleapis.com/drive/v3"
    UPLOAD = "https://www.googleapis.com/upload/drive/v3"

    def __init__(self, creds: dict[str, str], client: Optional[httpx.AsyncClient] = None) -> None:
        self.creds = creds
        self.client = client
        self._token: Optional[str] = None
        self._token_expiry = 0.0

    async def _http(self) -> httpx.AsyncClient:
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=20.0)
        return self.client

    async def _access_token(self) -> str:
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        http = await self._http()
        response = await http.post(
            self.TOKEN_URL,
            data={
                "client_id": self.creds.get("client_id", ""),
                "client_secret": self.creds.get("client_secret", ""),
                "refresh_token": self.creds.get("refresh_token", ""),
                "grant_type": "refresh_token",
            },
        )
        if response.status_code != 200:
            raise ToolError("not_configured", "Google Drive refused the saved sign-in.")
        payload = response.json()
        self._token = payload.get("access_token")
        if not self._token:
            raise ToolError("not_configured", "Google Drive returned no access token.")
        self._token_expiry = time.time() + float(payload.get("expires_in") or 3600)
        return self._token

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        token = await self._access_token()
        http = await self._http()
        headers = {"Authorization": f"Bearer {token}", **kwargs.pop("headers", {})}
        response = await http.request(method, url, headers=headers, **kwargs)
        if response.status_code in (401, 403):
            raise ToolError(
                "permission_denied",
                "Google Drive refused the saved sign-in, so re-consent is needed: reconnect Drive in the app.",
            )
        if response.status_code == 429:
            retry_after = 60
            raw = response.headers.get("Retry-After") or ""
            try:
                retry_after = max(1, int(float(raw)))
            except (TypeError, ValueError):
                pass
            raise ToolError(
                "upstream_rate_limited",
                f"Google Drive is rate limiting right now, so I'll wait {retry_after} seconds.",
                retry_after_s=retry_after,
                safe_to_retry=True,
            )
        if response.status_code >= 400:
            detail = ""
            try:
                detail = (response.json().get("error") or {}).get("message") or ""
            except Exception:  # noqa: BLE001
                pass
            raise ToolError(
                "upstream_unavailable",
                f"Google Drive answered {response.status_code}{': ' + detail[:80] if detail else ''}.",
            )
        return response

    async def ensure_root(self) -> str:
        name = "Jarvis"
        query = (
            f"name = '{name}' and mimeType = '{FOLDER_MIME}' and 'root' in parents and trashed = false"
        )
        response = await self._request(
            "GET", f"{self.API}/files", params={"q": query, "fields": "files(id,name)", "pageSize": 5}
        )
        files = response.json().get("files") or []
        if files:
            return files[0]["id"]
        created = await self.create_folder("root", name)
        return created.id

    async def find_child(self, parent: str, name: str) -> Optional[DriveFile]:
        escaped = name.replace("'", "\\'")
        query = f"name = '{escaped}' and '{parent}' in parents and trashed = false"
        response = await self._request(
            "GET",
            f"{self.API}/files",
            params={
                "q": query,
                "fields": "files(id,name,mimeType,parents,modifiedTime,size)",
                "pageSize": 10,
            },
        )
        files = response.json().get("files") or []
        return _file_from_json(files[0]) if files else None

    async def create_folder(self, parent: str, name: str) -> DriveFile:
        body = {"name": name, "mimeType": FOLDER_MIME, "parents": [parent]}
        response = await self._request(
            "POST", f"{self.API}/files", params={"fields": "id,name,mimeType,parents"}, json=body
        )
        return _file_from_json(response.json())

    async def upload(self, parent: str, name: str, content: str, mime: str) -> DriveFile:
        existing = await self.find_child(parent, name)
        if existing is not None and existing.mime != FOLDER_MIME:
            return await self.update(existing.id, content, mime)
        metadata = {"name": name, "parents": [parent]}
        if mime == DOC_MIME:
            metadata["mimeType"] = DOC_MIME
            mime = TEXT_MIME
        boundary = "jarvis-v7-boundary"
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(metadata)}\r\n"
            f"--{boundary}\r\nContent-Type: {mime}\r\n\r\n{content}\r\n--{boundary}--"
        )
        response = await self._request(
            "POST",
            f"{self.UPLOAD}/files",
            params={"uploadType": "multipart", "fields": "id,name,mimeType,parents,size"},
            content=body.encode("utf-8"),
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        )
        return _file_from_json(response.json())

    async def update(self, file_id: str, content: str, mime: str) -> DriveFile:
        if mime == DOC_MIME:
            mime = TEXT_MIME
        response = await self._request(
            "PATCH",
            f"{self.UPLOAD}/files/{file_id}",
            params={"uploadType": "media", "fields": "id,name,mimeType,parents,size"},
            content=content.encode("utf-8"),
            headers={"Content-Type": mime},
        )
        return _file_from_json(response.json())

    async def download(self, file_id: str) -> str:
        response = await self._request(
            "GET", f"{self.API}/files/{file_id}", params={"alt": "media"}
        )
        return response.text[:MAX_CONTENT]

    async def children(self, parent: str) -> list[DriveFile]:
        response = await self._request(
            "GET",
            f"{self.API}/files",
            params={
                "q": f"'{parent}' in parents and trashed = false",
                "fields": "files(id,name,mimeType,parents,modifiedTime,size)",
                "pageSize": MAX_LIST,
                "orderBy": "name",
            },
        )
        return [_file_from_json(item) for item in response.json().get("files") or []]

    async def identity(self) -> dict[str, Any]:
        root = await self.ensure_root()
        response = await self._request(
            "GET", f"{self.API}/about", params={"fields": "user(emailAddress,displayName)"}
        )
        payload = response.json() if response.content else {}
        user = payload.get("user") or {}
        email = str(user.get("emailAddress") or "")
        if not email:
            raise ToolError(
                "permission_denied",
                "Google Drive didn't say which account it is, so re-consent is needed: reconnect Drive in the app.",
            )
        return {
            "account": email,
            "display_name": str(user.get("displayName") or ""),
            "visibility_scope": "drive.file",
            "root_folder": "Jarvis",
            "root_folder_id": root,
            "mock": False,
            "observed_at": int(time.time()),
            "backend": self.name,
        }


def _file_from_json(payload: dict[str, Any]) -> DriveFile:
    modified = payload.get("modifiedTime") or ""
    stamp = 0.0
    if modified:
        try:
            stamp = time.mktime(time.strptime(modified[:19], "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            stamp = 0.0
    return DriveFile(
        id=str(payload.get("id") or ""),
        name=str(payload.get("name") or ""),
        mime=str(payload.get("mimeType") or ""),
        parents=list(payload.get("parents") or []),
        modified=stamp,
        size=int(payload.get("size") or 0),
    )


# ------------------------------------------------------------------ selection
class DisconnectedDrive(DriveClient):
    """No credentials: every call says so.

    B-16: a mock that invents files in a product the owner is looking at is worse
    than a feature that is off. The Server tab and the UI show "Not connected",
    and no `drive-*` file exists until the real OAuth token is installed.
    """

    name = "disconnected"

    def _refuse(self) -> ToolError:
        return ToolError(
            "not_configured",
            "Google Drive isn't connected yet. Rishan connects it from the app once, and then I can save there.",
        )

    async def ensure_root(self) -> str:
        raise self._refuse()

    async def find_child(self, parent: str, name: str) -> Optional[DriveFile]:
        raise self._refuse()

    async def create_folder(self, parent: str, name: str) -> DriveFile:
        raise self._refuse()

    async def upload(self, parent: str, name: str, content: str, mime: str) -> DriveFile:
        raise self._refuse()

    async def update(self, file_id: str, content: str, mime: str) -> DriveFile:
        raise self._refuse()

    async def download(self, file_id: str) -> str:
        raise self._refuse()

    async def children(self, parent: str) -> list[DriveFile]:
        raise self._refuse()

    async def identity(self) -> dict[str, Any]:
        raise self._refuse()


def client_for(settings: Settings, db: Optional[Database] = None) -> DriveClient:
    """Real Drive the moment the credentials file exists, otherwise disconnected.

    The mock is opt-in (`JARVIS_DRIVE_MOCK=1`, or an explicit `set_client` in a
    test) so no deployed instance can ever present invented files as his.
    """
    global CLIENT
    if CLIENT is not None:
        return CLIENT
    creds: dict[str, str] = {}
    try:
        creds = json.loads(settings.drive_creds_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        creds = {}
    if creds.get("refresh_token") and creds.get("client_id"):
        CLIENT = GoogleDrive(creds)
        logger.info("drive: using the real Google client")
    elif settings.drive_allow_mock:
        CLIENT = MockDrive(db)
        logger.warning("drive: JARVIS_DRIVE_MOCK is on, files are not real")
    else:
        CLIENT = DisconnectedDrive()
        logger.info("drive: no credentials at %s, tool is disconnected", settings.drive_creds_file)
    return CLIENT


def set_client(client: DriveClient) -> None:
    """Explicit injection, for tests and for the demo instance."""
    global CLIENT
    CLIENT = client


def reset_client() -> None:
    global CLIENT
    CLIENT = None


def _segments(path: str) -> list[str]:
    raw = str(path or "").strip().strip("/")
    if not raw:
        return []
    if len(raw) > MAX_PATH:
        raise ToolError("invalid_arguments", "That path is too long.")
    parts = [p.strip() for p in raw.split("/")]
    for part in parts:
        if part in ("", ".", "..") or "\\" in part or "\x00" in part:
            raise ToolError("invalid_arguments", "That path isn't allowed inside the Jarvis folder.")
        if len(part) > 80:
            raise ToolError("invalid_arguments", "One of those folder names is too long.")
    return parts


def _clean_name(name: str) -> str:
    value = str(name or "").strip()
    if not value:
        raise ToolError("invalid_arguments", "I need a name for that.")
    if any(bad in value for bad in ("/", "\\", "..", "\x00")) or len(value) > 80:
        raise ToolError("invalid_arguments", "That name isn't allowed inside the Jarvis folder.")
    return value


async def resolve(client: DriveClient, path: str, *, create_folders: bool = False) -> tuple[str, Optional[DriveFile]]:
    """Walk from the root. Returns (parent_id, file_or_None).

    `create_folders` makes every intermediate folder; the last segment is only
    created by the caller that means to create a file.
    """
    parent = await client.ensure_root()
    parts = _segments(path)
    if not parts:
        return parent, None
    file: Optional[DriveFile] = None
    for index, part in enumerate(parts):
        child = await client.find_child(parent, part)
        last = index == len(parts) - 1
        if child is None:
            if create_folders and not last:
                child = await client.create_folder(parent, part)
            elif last:
                return parent, None
            else:
                raise ToolError("invalid_arguments", f"There's no folder called {part} in the Jarvis folder.")
        if not last:
            if child.mime != FOLDER_MIME:
                raise ToolError("invalid_arguments", f"{part} is a file, not a folder.")
            parent = child.id
        file = child
    return parent, file


def _ctx_client(ctx: ToolContext) -> DriveClient:
    client = client_for(ctx.upstream.settings, ctx.db)
    return client


# ---------------------------------------------------------------------- tools
async def drive_create_project(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    name = _clean_name(args.get("name"))
    parent = await client.ensure_root()
    folder = await client.find_child(parent, name)
    created = False
    if folder is None or folder.mime != FOLDER_MIME:
        folder = await client.create_folder(parent, name)
        created = True
    readme = (
        f"# {name}\n\nCreated by Jarvis on {time.strftime('%Y-%m-%d')}.\n\n"
        "## What this is\n\n(one paragraph)\n\n## Files\n\n"
    )
    doc = await client.upload(folder.id, "README.md", readme, TEXT_MIME)
    return ToolResult(
        ok=True,
        data={
            "project": name,
            "path": f"Jarvis/{name}",
            "created": created,
            "readme": f"Jarvis/{name}/{doc.name}",
            "backend": client.name,
        },
    )


async def drive_write_file(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    path = str(args.get("path") or "")
    content = str(args.get("content") or "")
    if not content:
        raise ToolError("invalid_arguments", "There's nothing to write.")
    if len(content) > MAX_CONTENT:
        raise ToolError("invalid_arguments", "That file is too big for me to write in one go.")
    mime = str(args.get("mime") or TEXT_MIME)
    if mime not in (TEXT_MIME, "text/plain", "application/json", "text/x-python", DOC_MIME):
        raise ToolError("invalid_arguments", "I can only write text, markdown, JSON and code files.")
    parent, existing = await resolve(client, path, create_folders=True)
    name = _segments(path)[-1]
    if existing is not None and existing.mime == FOLDER_MIME:
        raise ToolError("invalid_arguments", "That path is a folder.")
    file = await client.upload(parent, name, content, mime)
    return ToolResult(
        ok=True,
        data={
            "path": "Jarvis/" + "/".join(_segments(path)),
            "id": file.id,
            "bytes": len(content.encode("utf-8")),
            "updated": existing is not None,
            "backend": client.name,
        },
    )


async def drive_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    path = str(args.get("path") or "")
    parent, existing = await resolve(client, path)
    if existing is not None and existing.mime != FOLDER_MIME:
        raise ToolError("invalid_arguments", "That's a file; give me a folder.")
    target = existing.id if existing is not None else parent
    entries = await client.children(target)
    return ToolResult(
        ok=True,
        data={
            "path": "Jarvis" + ("/" + "/".join(_segments(path)) if _segments(path) else ""),
            "entries": [
                {
                    "name": f.name,
                    "type": "folder" if f.mime == FOLDER_MIME else "file",
                    "mime": f.mime,
                    "modified": int(f.modified),
                    "size": f.size,
                }
                for f in entries[:MAX_LIST]
            ],
            "count": len(entries),
            "backend": client.name,
        },
    )


async def drive_read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    path = str(args.get("path") or "")
    _, file = await resolve(client, path)
    if file is None:
        raise ToolError("invalid_arguments", "I can't find that file in the Jarvis folder.")
    if file.mime == FOLDER_MIME:
        raise ToolError("invalid_arguments", "That's a folder, not a file.")
    text = await client.download(file.id)
    return ToolResult(
        ok=True,
        data={
            "path": "Jarvis/" + "/".join(_segments(path)),
            "name": file.name,
            "mime": file.mime,
            "content": text,
            "truncated": len(text) >= MAX_CONTENT,
            "backend": client.name,
        },
    )


async def drive_update_file(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    path = str(args.get("path") or "")
    content = str(args.get("content") or "")
    mime = str(args.get("mime") or TEXT_MIME)
    if not content:
        raise ToolError("invalid_arguments", "There's nothing to write.")
    if len(content) > MAX_CONTENT:
        raise ToolError("invalid_arguments", "That file is too big for me to write in one go.")
    _, file = await resolve(client, path)
    if file is None:
        raise ToolError("invalid_arguments", "I can't find that file; write it first.")
    if file.mime == FOLDER_MIME:
        raise ToolError("invalid_arguments", "That's a folder.")
    updated = await client.update(file.id, content, mime)
    return ToolResult(
        ok=True,
        data={
            "path": "Jarvis/" + "/".join(_segments(path)),
            "bytes": len(content.encode("utf-8")),
            "modified": int(updated.modified),
            "backend": client.name,
        },
    )


async def drive_identity(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """A15: prove which account this is, instead of assuming it is mine.

    The client can show the email, the `drive.file` visibility scope and the
    Jarvis root folder id in the Server tab, so "saved to Drive" is checkable
    rather than a hope. No credentials is `not_configured`, never an empty
    identity with an invented email.
    """
    client = _ctx_client(ctx)
    return ToolResult(ok=True, data=await client.identity())

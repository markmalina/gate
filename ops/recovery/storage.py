"""Private Dropbox store. Single writer, add-only, no redirects or blind retries."""

import base64
import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta

BLOCK = 4 * 1024**2
CHUNK = 4 * BLOCK
NAME = re.compile(r"(\d{8}T\d{6}Z-[a-f0-9]{32})\.(dump|manifest|verified)\.age")


def require(ok, message):
    if not ok:
        raise ValueError(message)


# Extra checks for publishing a new main receipt. The database snapshot
# separately enforces all state tables. Do not apply a current allowlist to
# offline recovery of pinned historical archives or to the separate RU scope.
MAIN_REQUIRED = frozenset({"messages", "telegram_receipts", "reply_tasks", "reply_drafts"})
MAIN_REVISIONS = {
    "0130_audio_original": frozenset(),
    "0131_gate_voice_cap": frozenset({"gate_openai_actions"}),
}


class MainSchemaIncomplete(ValueError):
    """Preserve the pending pin and withhold verification until the layout is reviewed."""


def require_main_schema(proof):
    revisions = proof.get("migration")
    tables = proof.get("tables")
    if (
        not isinstance(revisions, list)
        or len(revisions) != 1
        or not isinstance(revisions[0], str)
        or revisions[0] not in MAIN_REVISIONS
        or not isinstance(tables, dict)
        or not (MAIN_REQUIRED | MAIN_REVISIONS[revisions[0]]) <= tables.keys()
    ):
        raise MainSchemaIncomplete("main_schema_incomplete")


class Upload:
    def __init__(self, store, name, limit):
        self.store = store
        self.name = name
        self.limit = limit
        self.buf = bytearray()
        self.sha = hashlib.sha256()
        self.content = hashlib.sha256()
        self.offset = 0
        self.session = store.start()

    def write(self, data):
        require(self.offset + len(self.buf) + len(data) <= self.limit, "size cap")
        self.buf.extend(data)
        while len(self.buf) >= CHUNK:
            self._send(bytes(self.buf[:CHUNK]), False)
            del self.buf[:CHUNK]
        return len(data)

    def flush(self):
        pass  # Only finish commits, after pg_dump and age both exit successfully.

    def _send(self, data, final):
        for i in range(0, len(data), BLOCK):
            self.content.update(hashlib.sha256(data[i : i + BLOCK]).digest())
        self.sha.update(data)
        meta = self.store.send(self.session, self.offset, data, self.name if final else None)
        self.offset += len(data)
        if final:
            require(
                meta["size"] == self.offset
                and meta["name"] == self.name
                and meta["content_hash"] == self.content.hexdigest(),
                "remote mismatch",
            )
            return dict(size=self.offset, sha256=self.sha.hexdigest(), rev=meta["rev"])

    def finish(self):
        return self._send(bytes(self.buf), True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Dropbox:
    """Archive paths are relative to the app folder. Never fall back for writes."""

    def __init__(self, scope, *, legacy=False, originals=False):
        require(scope in ("main", "ru"), "scope")
        require(not originals or scope == "main", "no originals for ru")
        self.root = ("/Gate-Recovery-v1/" if legacy else "/") + scope
        self.http = urllib.request.build_opener(NoRedirect)
        self.workspace = os.environ.get("SOURCE_WORKSPACE") if originals else None
        self.legacy = legacy
        self.original_auth = None
        if legacy:
            self.account = os.environ["DBX_ACCOUNT"]
            self.auth = self.reader()
        else:
            pair = json.loads(os.environ["RECOVERY_DBX_PAIR"])
            self.account = pair["account"]
            self.auth = self.refresh(pair["refresh"], {"client_id": pair["key"]}, {})
        require(self.account and self.account == self.current_account(), "Dropbox account")
        if originals:
            require(self.workspace and self.account == os.environ["DBX_ACCOUNT"], "reader account")
            self.original_auth = self.auth if legacy else self.reader()
            require(self.current_account(self.original_auth) == self.account, "Dropbox reader")
        meta = self.rpc("files/get_metadata", {"path": self.root})
        require(
            meta[".tag"] == "folder"
            and not meta.get("sharing_info")
            and not meta.get("parent_shared_folder_id")
            and not meta.get("shared_folder_id"),
            "private folder required",
        )
        links = self.rpc("sharing/list_shared_links", {"path": self.root})
        require(not links["links"] and not links.get("has_more"), "shared link")

    def refresh(self, token, fields, headers):
        body = urllib.parse.urlencode(
            dict(grant_type="refresh_token", refresh_token=token, **fields)
        ).encode()
        with self.http.open(
            urllib.request.Request("https://api.dropboxapi.com/oauth2/token", body, headers),
            timeout=30,
        ) as reply:
            grant = json.load(reply)
        return "Bearer " + grant["access_token"]

    def reader(self):
        pair = os.environ["DBX_KEY"] + ":" + os.environ["DBX_SECRET"]
        auth = "Basic " + base64.b64encode(pair.encode()).decode()
        scopes = "account_info.read files.content.read files.metadata.read"
        if self.legacy:
            scopes += " sharing.read"
        return self.refresh(os.environ["DBX_REFRESH"], {"scope": scopes}, {"Authorization": auth})

    def current_account(self, auth=None):
        if auth is None:
            return self.rpc("users/get_current_account", None)["account_id"]
        return self.rpc("users/get_current_account", None, auth=auth)["account_id"]

    def rpc(self, method, args, *, auth=None):
        request = urllib.request.Request(
            "https://api.dropboxapi.com/2/" + method,
            json.dumps(args).encode(),
            {"Authorization": auth or self.auth, "Content-Type": "application/json"},
        )
        with self.http.open(request, timeout=60) as reply:
            return json.load(reply)

    def path(self, name):
        require(NAME.fullmatch(name), "object name")
        return self.root + "/" + name

    def request(self, method, args, data=None):
        auth = self.auth
        if method == "download":
            if args["path"].startswith("id:"):
                require(self.original_auth is not None, "original reader required")
                auth = self.original_auth
        else:
            require(not self.legacy, "legacy is read only")
        headers = {"Authorization": auth, "Dropbox-API-Arg": json.dumps(args)}
        if data is not None:
            headers["Content-Type"] = "application/octet-stream"
        request = urllib.request.Request(
            "https://content.dropboxapi.com/2/files/" + method, data, headers, method="POST"
        )
        return self.http.open(request, timeout=120)

    def start(self):
        with self.request("upload_session/start", {}, b"") as reply:
            return json.load(reply)["session_id"]

    def send(self, session, offset, data, name):
        args = {"cursor": {"session_id": session, "offset": offset}}
        if name:
            args["commit"] = dict(
                path=self.path(name), mode="add", autorename=False, strict_conflict=True, mute=True
            )
        with self.request(
            "upload_session/" + ("finish" if name else "append_v2"), args, data
        ) as reply:
            if name:
                return json.load(reply)

    def read(self, name, meta, output):
        args = {"path": self.path(name), "rev": meta["rev"]}
        with self.request("download", args) as reply:
            remote = json.loads(reply.headers["Dropbox-API-Result"])
            require(
                remote["rev"] == meta["rev"]
                and remote["size"] == meta["size"]
                and remote["name"] == name,
                "wrong revision",
            )
            verify_stream(reply, meta, output)

    def verify_original(self, file_id, revision, size, sha, binding=()):
        # Read current bytes by immutable ID. A changed revision is a broken Gate link,
        # even if an old revision remains downloadable. No uploads or shared links.
        require(
            isinstance(file_id, str)
            and file_id.startswith("id:")
            and len(file_id) > 3
            and isinstance(revision, str)
            and revision
            and 0 < size <= 100 * 1024**2
            and re.fullmatch("[a-f0-9]{64}", sha),
            "invalid reference",
        )
        with self.request("download", {"path": file_id}) as reply:
            meta = json.loads(reply.headers["Dropbox-API-Result"])
            require(
                meta["id"] == file_id
                and meta["rev"] == revision
                and meta["size"] == size
                and meta.get("is_downloadable") is not False
                and meta.get(".tag", "file") == "file",
                "original metadata",
            )
            verify_parent(meta, binding)
            verify_stream(reply, dict(size=size, sha256=sha), None)

    def inventory(self, *, sizes=False):
        """Return revisions for retention, or file sizes for the read-only check."""
        items = {}
        page = self.rpc("files/list_folder", dict(path=self.root, recursive=False))
        while True:
            for entry in page["entries"]:
                match = NAME.fullmatch(entry["name"])
                if match and entry[".tag"] == "file":
                    group = items.setdefault(match[1], {})
                    if sizes:
                        require(match[2] not in group, "ambiguous object")
                        group[match[2]] = entry.get("size")
                    else:
                        group[match[2]] = entry["rev"]
            if not page["has_more"]:
                return items
            page = self.rpc("files/list_folder/continue", {"cursor": page["cursor"]})


def verify_parent(meta, binding):
    """For existing sources only. Archive directories always have to be private."""
    info = meta.get("sharing_info")
    if not binding:
        require(info is None and not meta.get("parent_shared_folder_id"), "unexpected share")
        return
    table, source_path, expected = binding
    root = {"phone_call_recordings": "/alpha/calls/", "watch_voice_notes": "/alpha/voice/"}.get(
        table
    )
    parent = info.get("parent_shared_folder_id") if isinstance(info, dict) else None
    path = meta.get("path_lower")
    require(
        root
        and isinstance(parent, str)
        and parent
        and "\n" not in parent
        and isinstance(path, str)
        and path.casefold().startswith(root)
        and isinstance(source_path, str)
        and source_path.casefold() == path.casefold()
        and not {"", ".", ".."}.intersection(path.split("/")[1:])
        and isinstance(expected, str)
        and hashlib.sha256((parent + "\n" + path).encode("utf-8")).hexdigest() == expected,
        "original folder mismatch",
    )


def verify_stream(reader, meta, output):
    digest = hashlib.sha256()
    size = 0
    while data := reader.read(BLOCK):
        size += len(data)
        require(size <= meta["size"], "oversize")
        digest.update(data)
        if output is not None:
            output.write(data)
    require(size == meta["size"] and meta["sha256"] == digest.hexdigest(), "bad download")
    if output is not None:
        output.seek(0)


def rotation_plan(inventory, now):
    """Candidates only. Never delete on the strength of unauthenticated filenames."""
    complete = {
        k: datetime.strptime(k[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        for k, entries in inventory.items()
        if set(entries) == {"dump", "manifest", "verified"}
    }
    weeks, months, keep = set(), set(), set()
    for k in sorted(complete, reverse=True):
        dt = complete[k]
        require(dt <= now, "future object")
        for slots, slot, count in (
            (weeks, dt.isocalendar()[:2], 4),
            (months, (dt.year, dt.month), 3),
        ):
            if len(slots) < count and slot not in slots:
                slots.add(slot)
                keep.add(k)
    return sorted(k for k in complete if k not in keep and now - complete[k] > timedelta(weeks=4))


def freshness(inventory, now, *, scope=None):
    """Liveness only. Scheduled checks use sizes. The offline drill uses revisions."""
    now = now.astimezone(UTC)
    grace = timedelta(hours=2)
    window = None
    if scope is not None:
        require(scope in ("main", "ru"), "scope")
        hour, minute = (0, 15) if scope == "main" else (1, 45)
        sunday = now - timedelta(days=(now.weekday() + 1) % 7)
        window = sunday.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now < window:
            window -= timedelta(weeks=1)

    complete = []
    incomplete = []
    for key, entries in inventory.items():
        stamp = datetime.strptime(key[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        require(stamp <= now, "future object")
        if set(entries) == {"dump", "manifest", "verified"}:
            if scope is None or all(type(size) is int and size > 0 for size in entries.values()):
                complete.append(stamp)
                continue
        incomplete.append(stamp)

    require(complete, "stale")
    latest = max(complete)
    age = now - latest
    require(age <= timedelta(weeks=1) + grace, "stale")
    if window is not None and now >= window + grace:
        require(any(window <= stamp < window + grace for stamp in complete), "missed cycle")
    # A previous success must not hide a newer failed attempt. Allow an upload
    # still in progress only during the scheduled grace period.
    for stamp in incomplete:
        if window is not None and window <= stamp <= now < window + grace:
            continue
        require(stamp < latest, "incomplete snapshot")
    return int(age.total_seconds())

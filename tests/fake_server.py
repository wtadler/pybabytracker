"""An aiohttp stand-in for the sync service, used to test the client and engine."""

from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web
from factories import wire


@dataclass
class RecordedRequest:
    method: str
    path: str
    body: Any
    user_agent: str | None


@dataclass
class FakeDevice:
    uuid: str
    name: str = "Test Phone"
    os_info: str = "TestOS 1"
    log: list[dict[str, Any]] = field(default_factory=list)
    last_sync_override: int | None = None

    @property
    def last_sync_id(self) -> int:
        if self.last_sync_override is not None:
            return self.last_sync_override
        return max((int(entry.get("SyncID", 0)) for entry in self.log), default=0)


class FakeSyncServer:
    def __init__(
        self,
        *,
        email: str = "parent@example.test",
        password: str = "test-password",
        register_devices: bool = True,
    ) -> None:
        self.email = email
        self.password = password
        self.register_devices = register_devices
        self.devices: dict[str, FakeDevice] = {}
        # Session cookie -> the device that signed in with it.
        self.sessions: dict[str, tuple[str, str, str]] = {}
        self.requests: list[RecordedRequest] = []
        # Status to return from the data endpoints instead of real data.
        self.force_status: int | None = None
        # Reject every data call with 401, even with a valid session.
        self.always_unauthorized = False
        # Fail only the data calls whose path ends with this (for partial-failure tests).
        self.fail_paths: dict[str, int] = {}
        self.delay = 0.0
        # Status to return from POST /session (None means normal behavior).
        self.session_status: int | None = None
        # The body of that forced reply, and its content type.
        self.session_text = "forced"
        self.session_content_type = "text/plain"
        # Devices refused at sign-in because they joined before the account was reset.
        self.reset_devices: set[str] = set()
        # Return at most this many log entries per request.
        self.page_size: int | None = None
        # Leave out log entries numbered below this (an older history the server trimmed).
        self.trim_below: int | None = None
        # Page backward from the newest entry. A read from 0 returns the newest ``page_size``
        # entries; a read from S returns the newest ``page_size`` entries numbered up to S + 1,
        # so the page just below the one before it.
        self.newest_first = False
        self.raw_devices_body: str | None = None
        # What each successive POST /account/transaction does; "ok" once the list is empty.
        #   "500": answer 500 without recording.
        #   "401": expire every session and answer 401 without recording.
        #   "timeout-landed": record, then stall past the client's timeout.
        #   "timeout-lost": stall past the client's timeout, never record.
        #   "timeout-late": stall past the client's timeout, then record (lands late).
        self.post_script: list[str] = []
        self.post_stall = 1.0
        self.base_url = ""
        # The sync group's AccountID that POST /session answers with (a reset changes it).
        self.account_id = 424242
        # A reset that happens as the next matching request arrives: (method, path prefix, new
        # AccountID). It changes the AccountID and ends every session, so that request gets a 401.
        self.reset_on_request: tuple[str, str, int] | None = None
        # Picture files the service has, by file name.
        self.pictures: dict[str, bytes] = {}
        # Each picture upload's Content-Type and raw body, in order.
        self.uploads: list[tuple[str, bytes]] = []
        # The status to answer a picture upload with (the live service answers 201).
        self.upload_status = 201
        # Answer a picture upload with a redirect to this location.
        self.upload_redirect: str | None = None
        # The status for a picture it doesn't have: the live service answers 400.
        self.missing_picture_status = 400
        # A picture file name that answers with a redirect to this location.
        self.picture_redirects: dict[str, str] = {}
        self.redirect_status = 302
        # The raw (still percent-encoded) path of each picture request, in order.
        self.picture_raw_paths: list[str] = []
        # Send picture bodies in chunks, with no Content-Length.
        self.picture_chunked = False
        # The account's seed zip; None answers with missing_seed_status.
        self.seed: bytes | None = None
        # Whether the account has a sync group, and the groups being built: staging cookie ->
        # the seed staged so far.
        self.has_group = True
        self.staging: dict[str, bytes | None] = {}
        # The status PUT /staging_account answers instead of finishing (None: finish).
        self.finish_status: int | None = None
        self.missing_seed_status = 404
        # Answer the seed request with a redirect to this location.
        self.seed_redirect: str | None = None

    # --- test setup helpers -------------------------------------------------

    def add_device(self, uuid: str, name: str = "Test Phone") -> FakeDevice:
        device = FakeDevice(uuid=uuid, name=name)
        self.devices[uuid] = device
        return device

    def add_transaction(
        self, device_uuid: str, op_code: int, payload: Any, sync_id: int | None = None
    ) -> int:
        device = self.devices[device_uuid]
        number = sync_id if sync_id is not None else device.last_sync_id + 1
        device.log.append(wire(number, op_code, payload))
        return number

    def add_raw_transaction(
        self, device_uuid: str, sync_id: int, op_code: int, transaction: str
    ) -> None:
        self.devices[device_uuid].log.append(
            {"SyncID": sync_id, "OPCode": op_code, "Transaction": transaction}
        )

    def expire_sessions(self) -> None:
        self.sessions.clear()

    def posted(self, device_uuid: str) -> list[dict[str, Any]]:
        """Every entry in a device's log, in the order it arrived."""
        device = self.devices.get(device_uuid)
        return [] if device is None else list(device.log)

    def calls(self, method: str, prefix: str) -> list[RecordedRequest]:
        return [r for r in self.requests if r.method == method and r.path.startswith(prefix)]

    # --- aiohttp app --------------------------------------------------------

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/session", self._post_session)
        app.router.add_post("/staging_account", self._post_staging)
        app.router.add_post("/staging_account/seed", self._post_staged_seed)
        app.router.add_put("/staging_account", self._put_staging)
        app.router.add_delete("/session", self._delete_session)
        app.router.add_get("/account/device", self._get_devices)
        app.router.add_get("/account/transaction/{uuid}/{since}", self._get_transactions)
        app.router.add_post("/account/transaction", self._post_transaction)
        app.router.add_get("/account/picture/{name}", self._get_picture)
        app.router.add_post("/account/picture", self._post_picture)
        app.router.add_get("/account/seed", self._get_seed)
        app.router.add_get("/elsewhere/{name}", self._get_elsewhere)
        app.router.add_post("/elsewhere/{name}", self._get_elsewhere)
        return app

    @staticmethod
    def _json(data: Any, status: int = 200) -> web.Response:
        # The real service labels JSON as text/html.
        return web.Response(text=json.dumps(data), status=status, content_type="text/html")

    async def _record(self, request: web.Request) -> None:
        body: Any = None
        if request.can_read_body:
            if request.content_type.startswith("multipart/"):
                body = await request.read()
            else:
                body = json.loads(await request.text())
        self.requests.append(
            RecordedRequest(request.method, request.path, body, request.headers.get("User-Agent"))
        )

    async def _post_session(self, request: web.Request) -> web.Response:
        await self._record(request)
        if self.session_status is not None:
            return web.Response(
                status=self.session_status,
                text=self.session_text,
                content_type=self.session_content_type,
            )
        body = self.requests[-1].body
        if body["EmailAddress"] != self.email or body["Password"] != self.password:
            return self._json({"error": "bad credentials"}, status=401)
        if body["Device"]["DeviceUUID"] in self.reset_devices:
            # As the live service answers, as text/html.
            return web.Response(
                status=401,
                text="Account has been reset. Please login again",
                content_type="text/html",
            )
        device = body["Device"]
        if self.register_devices and device["DeviceUUID"] not in self.devices:
            new = self.add_device(device["DeviceUUID"], device["DeviceName"])
            new.os_info = device["DeviceOSInfo"]
        token = secrets.token_hex(8)
        self.sessions[token] = (device["DeviceUUID"], device["DeviceName"], device["DeviceOSInfo"])
        response = self._json({"AccountID": self.account_id})
        response.set_cookie("PHPSESSID", token)
        return response

    async def _post_staging(self, request: web.Request) -> web.Response:
        """Start building a group, as the Android app reads the answers: 200, or 409 when the
        account has one."""
        await self._record(request)
        if self.force_status is not None:
            return web.Response(status=self.force_status, text="forced")
        body = self.requests[-1].body
        if self.has_group:
            if body["EmailAddress"] != self.email or body["Password"] != self.password:
                return web.Response(status=401, text="Unauthorized")
            return web.Response(status=409, text="")
        # An address with no account gets one, with the password given.
        self.email, self.password = body["EmailAddress"], body["Password"]
        token = secrets.token_hex(8)
        self.staging[token] = None
        response = web.Response(status=200, text="")
        response.set_cookie("PHPSESSID", token)
        return response

    async def _post_staged_seed(self, request: web.Request) -> web.Response:
        """Take the seed for a group being built, framed exactly as the apps frame it."""
        await self._record(request)
        token = request.cookies.get("PHPSESSID", "")
        if token not in self.staging:
            return web.Response(status=401, text="Unauthorized")
        for suffix, status in self.fail_paths.items():
            if request.path.endswith(suffix):
                if 300 <= status < 400:
                    return web.Response(status=status, headers={"Location": "/elsewhere/seed"})
                return web.Response(status=status, text="forced")
        body = self.requests[-1].body
        assert isinstance(body, bytes)
        boundary = "__BABY_TRACKER_BOUNDARY____SEED__"
        assert request.headers["Content-Type"] == f"multipart/form-data; boundary={boundary}"
        head = (
            f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="seed"; filename="seed.zip"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        assert body.startswith(head) and body.endswith(tail)
        self.staging[token] = body[len(head) : -len(tail)]
        return web.Response(status=201, text="")

    async def _put_staging(self, request: web.Request) -> web.Response:
        """Finish a group: the staged seed becomes the account's."""
        await self._record(request)
        token = request.cookies.get("PHPSESSID", "")
        if token not in self.staging:
            return web.Response(status=401, text="Unauthorized")
        if self.finish_status is not None:
            return web.Response(status=self.finish_status, text="forced")
        if self.staging[token] is None:
            return web.Response(status=424, text="")
        self.seed = self.staging.pop(token)
        self.account_id += 1
        self.has_group = True
        self.sessions.clear()
        # A new group lists no device, not even the one that made it (seen live 2026-11-14).
        self.devices.clear()
        return web.Response(status=200, text="")

    async def _delete_session(self, request: web.Request) -> web.Response:
        """End the caller's session, as the live service does: 200 with an empty body, or 401
        "Unauthorized" when there is no such session (seen 2026-11-12)."""
        await self._record(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.force_status is not None:
            return web.Response(status=self.force_status, text="forced")
        if self.sessions.pop(request.cookies.get("PHPSESSID", ""), None) is None:
            return web.Response(status=401, text="Unauthorized")
        return web.Response(status=200, text="")

    async def _guard(self, request: web.Request) -> web.Response | None:
        await self._record(request)
        if self.reset_on_request is not None:
            method, prefix, new_account_id = self.reset_on_request
            if request.method == method and request.path.startswith(prefix):
                self.reset_on_request = None
                self.account_id = new_account_id
                self.sessions.clear()
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.always_unauthorized or request.cookies.get("PHPSESSID") not in self.sessions:
            return web.Response(status=401, text="Unauthorized")
        if self.force_status is not None:
            return web.Response(status=self.force_status, text="forced")
        for suffix, status in self.fail_paths.items():
            if request.path.endswith(suffix):
                return web.Response(status=status, text="forced")
        return None

    async def _get_picture(self, request: web.Request) -> web.StreamResponse:
        if (rejected := await self._guard(request)) is not None:
            return rejected
        self.picture_raw_paths.append(request.raw_path)
        name = request.match_info["name"]
        if name in self.picture_redirects:
            return web.Response(
                status=self.redirect_status, headers={"Location": self.picture_redirects[name]}
            )
        content = self.pictures.get(name)
        if content is None:
            return web.Response(status=self.missing_picture_status, text="Not Found")
        if self.picture_chunked:
            stream = web.StreamResponse(headers={"Content-Type": "image/jpeg"})
            await stream.prepare(request)
            for start in range(0, len(content), 512):
                await stream.write(content[start : start + 512])
            await stream.write_eof()
            return stream
        return web.Response(body=content, content_type="image/jpeg")

    async def _post_picture(self, request: web.Request) -> web.Response:
        """Store an upload framed exactly as the apps frame it, so a download returns it."""
        if (rejected := await self._guard(request)) is not None:
            return rejected
        body = self.requests[-1].body
        assert isinstance(body, bytes)
        self.uploads.append((request.headers.get("Content-Type", ""), body))
        if self.upload_redirect is not None:
            return web.Response(
                status=self.redirect_status, headers={"Location": self.upload_redirect}
            )
        if self.upload_status != 201:
            return web.Response(status=self.upload_status, text="forced")
        boundary = "__BABY_TRACKER_BOUNDARY____Photo__"
        assert request.headers["Content-Type"] == f"multipart/form-data; boundary={boundary}"
        head, _, rest = body.partition(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        assert lines[:2] == ["", f"--{boundary}"]
        assert lines[3] == "Content-Type: image/jpeg"
        prefix = 'Content-Disposition: form-data; name="picture"; filename="'
        assert lines[2].startswith(prefix) and lines[2].endswith('"')
        tail = f"\r\n--{boundary}--\r\n".encode()
        assert rest.endswith(tail)
        self.pictures[lines[2][len(prefix) : -1]] = rest[: -len(tail)]
        return web.Response(status=201, text="")

    async def _get_seed(self, request: web.Request) -> web.Response:
        if (rejected := await self._guard(request)) is not None:
            return rejected
        if self.seed_redirect is not None:
            return web.Response(
                status=self.redirect_status, headers={"Location": self.seed_redirect}
            )
        if self.seed is None:
            return web.Response(status=self.missing_seed_status, text="Not Found")
        # The live service labels the zip text/html, like everything else.
        return web.Response(body=self.seed, content_type="text/html")

    async def _get_elsewhere(self, request: web.Request) -> web.Response:
        await self._record(request)
        return web.Response(body=b"elsewhere", content_type="image/jpeg")

    async def _get_devices(self, request: web.Request) -> web.Response:
        if (rejected := await self._guard(request)) is not None:
            return rejected
        if self.raw_devices_body is not None:
            return web.Response(text=self.raw_devices_body, content_type="text/html")
        return self._json(
            [
                {
                    "DeviceUUID": d.uuid,
                    "LastSyncID": d.last_sync_id,
                    "DeviceName": d.name,
                    "DeviceOSInfo": d.os_info,
                }
                for d in self.devices.values()
            ]
        )

    async def _get_transactions(self, request: web.Request) -> web.Response:
        if (rejected := await self._guard(request)) is not None:
            return rejected
        device = self.devices.get(request.match_info["uuid"])
        if device is None:
            return self._json([])
        since = int(request.match_info["since"])
        if self.newest_first and since > 0:
            entries = [e for e in device.log if "SyncID" not in e or int(e["SyncID"]) <= since + 1]
        else:
            entries = [e for e in device.log if "SyncID" not in e or int(e["SyncID"]) > since]
        if self.trim_below is not None:
            entries = [
                e for e in entries if "SyncID" not in e or int(e["SyncID"]) >= self.trim_below
            ]
        if self.page_size is not None:
            entries = entries[-self.page_size :] if self.newest_first else entries[: self.page_size]
        return self._json(entries)

    async def _post_transaction(self, request: web.Request) -> web.Response:
        if (rejected := await self._guard(request)) is not None:
            return rejected
        body = self.requests[-1].body
        session_device = self.sessions[request.cookies["PHPSESSID"]]
        action = self.post_script.pop(0) if self.post_script else "ok"
        if action == "500":
            return web.Response(status=500, text="forced")
        if action == "401":
            self.expire_sessions()
            return web.Response(status=401, text="Unauthorized")
        if action == "timeout-late":
            # Scheduled apart from the handler, which aiohttp cancels when the client gives up.
            asyncio.get_running_loop().call_later(
                self.post_stall, self._record_post, session_device, body
            )
        if action in ("timeout-lost", "timeout-late"):
            await asyncio.sleep(self.post_stall)
            return web.Response(status=201, text="")
        self._record_post(session_device, body)
        if action == "timeout-landed":
            await asyncio.sleep(self.post_stall)
        return web.Response(status=201, text="")

    def _record_post(self, session_device: tuple[str, str, str], body: Any) -> None:
        uuid, name, os_info = session_device
        # The real service lists a device only once it has posted (PROTOCOL.md, Probe findings).
        device = self.devices.get(uuid)
        if device is None:
            device = self.add_device(uuid, name)
            device.os_info = os_info
        device.log.append(
            {"SyncID": body["SyncID"], "OPCode": body["OPCode"], "Transaction": body["Transaction"]}
        )

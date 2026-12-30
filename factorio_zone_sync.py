"""Unofficial client to sync local Factorio mods, settings and saves with factorio.zone."""
from __future__ import annotations

import argparse
import asyncio
import ctypes
from dataclasses import dataclass
from datetime import datetime
import getpass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

BASE = "https://factorio.zone"
LIMIT = 268435456
SAVE_LIMIT = 100663296  # Accounts that donated may upload saves up to LIMIT.
BUILTINS = {"base", "space-age", "quality", "elevated-rails", "recycler"}
STRIPPED = {".png", ".jpg", ".jpeg", ".wav", ".ogg"}
SETTINGS = "mod-settings.dat"
# Any version, including the fixed 3.14.15 that other upload scripts use.
SETTINGS_LABEL = re.compile(r"mod-settings\.dat \d+\.\d+\.\d+")


@dataclass
class Mod:
    name: str
    version: str
    title: str
    path: Path

    @property
    def label(self):
        return f"{self.title} {self.version}"


def version_key(value):
    if not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise ValueError(f"Unsupported mod version: {value}")
    return tuple(map(int, value.split(".")))


def settings_version(data):
    """Encode a content fingerprint as a version, which the site shows in its mod list.

    Factorio limits each version component to 16 bits.
    """
    digest = hashlib.sha256(data).digest()
    return ".".join(str(int.from_bytes(digest[i:i + 2], "big")) for i in (0, 2, 4))


def discover(folder):
    entries = json.loads((folder / "mod-list.json").read_text(encoding="utf-8-sig"))["mods"]
    wanted = {m["name"]: m.get("version") for m in entries if m["enabled"] and m["name"] not in BUILTINS}
    found = {name: [] for name in wanted}
    for path in sorted(folder.glob("*.zip")):
        # Only inspect candidate archives, so unrelated ZIP files don't break discovery.
        if not any(path.name.startswith(name + "_") for name in wanted):
            continue
        with zipfile.ZipFile(path) as archive:
            infos = [n for n in archive.namelist() if n.endswith("/info.json") and n.count("/") == 1]
            if len(infos) != 1:
                raise ValueError(f"Expected one top-level mod info.json in {path.name}")
            info = json.loads(archive.read(infos[0]).decode("utf-8-sig"))
        name, version = info["name"], info["version"]
        if name in wanted and (wanted[name] is None or wanted[name] == version):
            version_key(version)
            found[name].append(Mod(name, version, info.get("title", name), path))
    missing = [name for name, mods in found.items() if not mods]
    if missing:
        raise ValueError("Missing ZIP archives for enabled mods: " + ", ".join(missing))
    mods = [max(mods, key=lambda m: version_key(m.version)) for mods in found.values()]
    settings = folder / SETTINGS
    if settings.exists():
        mods.append(Mod(SETTINGS, settings_version(settings.read_bytes()), SETTINGS, settings))
    return mods


def prepare(folder, output, strip=True):
    return [prepare_mod(mod, output, strip) for mod in discover(folder)]


def prepare_mod(mod, output, strip=True):
    """Prepare one upload from its original ZIP or startup settings file."""
    output.mkdir(parents=True, exist_ok=True)
    settings = mod.name == SETTINGS
    # The site keeps the uploaded filename, and Factorio only loads <name>_<version>.zip.
    target = output / ("mod-settings.zip" if settings else f"{mod.name}_{mod.version}.zip")
    if target.resolve() == mod.path.resolve() or target.exists():
        raise ValueError(f"Refusing to overwrite {target}")
    if settings:
        data = mod.path.read_bytes()
        if settings_version(data) != mod.version:
            raise ValueError(f"{SETTINGS} changed while syncing; rerun to re-plan")
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(SETTINGS, data)
            archive.writestr("info.json", json.dumps({"name": mod.name, "version": mod.version, "title": mod.title, "description": "Startup settings prepared by factorio-zone-sync"}))
    else:
        with zipfile.ZipFile(mod.path) as src, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as dst:
            for entry in src.infolist():
                path = Path(entry.filename)
                if strip and (path.suffix.lower() in STRIPPED or ".git" in path.parts):
                    continue
                with src.open(entry) as reader, dst.open(entry, "w") as writer:
                    shutil.copyfileobj(reader, writer)
    if target.stat().st_size >= LIMIT:
        raise ValueError(f"{target.name} exceeds the site's upload limit (must be under 256 MiB)")
    return Mod(mod.name, mod.version, mod.title, target)


def plan(mods, remote, prune=False, refresh=False):
    labels = [mod.label for mod in mods]
    if len(labels) != len(set(labels)):
        raise ValueError("Local mods have ambiguous display titles and versions")
    if any(not isinstance(m.get("text"), str) or not isinstance(m.get("enabled"), bool) or "id" not in m for m in remote):
        raise ValueError("Unexpected remote mod schema")
    actions = []
    keep = set()
    for mod in mods:
        matches = [m for m in remote if m["text"] == mod.label]
        # Uploads add a record even if the title/version exists, so a refreshed
        # mod supersedes every existing copy. Otherwise keep the newest copy.
        if matches and not refresh:
            match = max(matches, key=lambda m: m["id"])
            keep.add(match["id"])
            if not match["enabled"]:
                actions.append(("enable", match))
        else:
            actions.append(("upload", mod))
        if mod.name == SETTINGS:
            # Only one settings copy is useful: delete the others, after any upload.
            old = [m for m in remote if SETTINGS_LABEL.fullmatch(m["text"]) and m["id"] not in keep]
            actions.extend(("delete", m) for m in old)
            keep.update(m["id"] for m in old)
    for mod in remote:
        if mod["id"] not in keep:
            if prune:
                actions.append(("delete", mod))
            elif mod["enabled"]:
                actions.append(("disable", mod))
    return actions


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Unconfirmed(RuntimeError):
    """The request may have taken effect, but no usable response arrived."""


def upload_body(head, file, size, tail, block=65536):
    """Yield the body in blocks, so the socket timeout covers each block, not the whole upload."""
    yield head
    while size:
        data = file.read(min(block, size))
        if not data:
            raise ValueError("File shrank during the upload")
        size -= len(data)
        yield data
    yield tail


class Client:
    def __init__(self, token, timeout=60):
        self.token, self.timeout = token, timeout
        self.secret = None
        self.mods = None
        self.saves = None  # Slot labels, including empty slots
        self.slots = {}  # Details of occupied slots
        self.donated = False
        self.lifecycle = None
        self.condition = asyncio.Condition()
        self.failure = None

    def request(self, endpoint, fields, file=None):
        fields = {**fields}
        if self.secret:
            fields["visitSecret"] = self.secret
        if file is None:
            body = urllib.parse.urlencode(fields).encode()
            return self.send(endpoint, body, {"Content-Type": "application/x-www-form-urlencoded"})
        with file.open("rb") as source:
            size = fields["size"] = os.fstat(source.fileno()).st_size
            boundary = uuid.uuid4().hex
            head = b""
            for key, value in fields.items():
                head += f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
            if endpoint == "/api/mod/upload":
                # Factorio needs the exact name, so only escape what could break the header, as browsers do.
                filename = file.name.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")
            else:
                filename = re.sub(r"[^A-Za-z0-9._-]", "_", file.name)
            head += f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: application/zip\r\n\r\n'.encode()
            tail = f"\r\n--{boundary}--\r\n".encode()
            return self.send(endpoint, upload_body(head, source, size, tail), {
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(head) + size + len(tail)),
            })

    def send(self, endpoint, body, headers):
        request = urllib.request.Request(BASE + endpoint, body, headers)
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=self.timeout) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            # A gateway error does not show whether the service handled the request.
            kind = Unconfirmed if error.code >= 500 else RuntimeError
            raise kind(f"{endpoint}: HTTP {error.code}") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise Unconfirmed(f"{endpoint}: connection failed or invalid response") from None
        if not isinstance(result, dict) or result.get("statusCode") not in (200, 202):
            raise RuntimeError(f"{endpoint}: request rejected")
        return result

    def download(self, slot, target):
        """Write the save in a slot to target, an open binary file."""
        body = urllib.parse.urlencode({"save": slot, "visitSecret": self.secret}).encode()
        request = urllib.request.Request(BASE + "/api/save/download", body, {"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=self.timeout) as response:
                shutil.copyfileobj(response, target)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"/api/save/download: HTTP {error.code}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException):
            raise RuntimeError("/api/save/download: connection failed") from None

    async def receive(self):
        try:
            async for raw in self.socket:
                message = json.loads(raw)
                async with self.condition:
                    kind = message.get("type")
                    if kind == "visit":
                        self.secret = message["secret"]
                    elif kind == "mods":
                        self.mods = message["mods"]
                    elif kind == "options" and message["name"] == "saves":
                        self.saves = message["options"]
                    elif kind == "slot":
                        self.slots[message["slot"]] = message
                    elif kind == "donated":
                        self.donated = True
                    elif kind in {"idle", "starting", "running", "stopping"}:
                        self.lifecycle = kind
                    elif kind in {"reconnect", "reload", "error"}:
                        raise RuntimeError("Server requested reconnection or reported an error; rerun to re-plan")
                    self.condition.notify_all()
            raise RuntimeError("Server closed the session; rerun to re-plan")
        except Exception as error:
            async with self.condition:
                self.failure = error
                self.condition.notify_all()

    async def wait(self, predicate, timeout_message="Timed out waiting for Factorio Zone"):
        async with self.condition:
            try:
                await asyncio.wait_for(self.condition.wait_for(lambda: self.failure or predicate()), self.timeout)
            except TimeoutError:
                raise RuntimeError(f"{timeout_message}; rerun to re-plan") from None
            if self.failure:
                raise RuntimeError("WebSocket session failed; rerun to re-plan") from None

    async def keepalive(self):
        while True:
            await asyncio.sleep(30)
            await self.socket.send("keepalive")

    async def __aenter__(self):
        try:
            from websockets.asyncio.client import connect
        except ImportError:
            raise RuntimeError('Install dependencies first: uv sync --locked') from None
        self.socket = await connect(BASE.replace("https:", "wss:") + "/ws", origin=BASE, open_timeout=self.timeout)
        self.reader = asyncio.create_task(self.receive())
        self.heartbeat = asyncio.create_task(self.keepalive())
        try:
            await self.wait(lambda: self.secret is not None)
            result = await asyncio.to_thread(self.request, "/api/user/login", {"userToken": self.token, "revision": 4, "reconnected": "false"})
            if result.get("allowed") is False or result.get("userToken") != self.token:
                raise RuntimeError("Login rejected or returned a different userToken; copy the current browser token and rerun 'login' if it is stored")
            await self.wait(lambda: self.mods is not None and self.lifecycle is not None)
            return self
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def __aexit__(self, *args):
        self.reader.cancel()
        self.heartbeat.cancel()
        await asyncio.gather(self.reader, self.heartbeat, return_exceptions=True)
        await self.socket.close()

    async def mutate(self, endpoint, fields, file=None):
        if self.failure or self.lifecycle != "idle":
            raise RuntimeError("Server must be idle before changing mods or saves")
        await asyncio.to_thread(self.request, endpoint, fields, file)
        # The service sends no mod list after toggles, so rely on its success
        # response. synchronize() verifies the result with a fresh login.
        if endpoint == "/api/mod/toggle":
            self.mods = [{**m, "enabled": fields["enabled"] == "true"} if m["id"] == fields["modId"] else m for m in self.mods]
        elif endpoint == "/api/mod/delete":
            self.mods = [m for m in self.mods if m["id"] != fields["modId"]]


STATUS = {"upload": "📦", "enable": "✅", "disable": "⏸️", "delete": "🗑️"}


def report_summary(remote, counts, mode):
    active = sum(mod["enabled"] for mod in remote)
    upload_label = "to upload" if mode == "preview" else "uploaded"
    delete_label = "to delete" if mode == "preview" else "deleted"
    print(f"Summary ({mode}): remote mods: {len(remote)} | active mods: {active} | "
          f"{upload_label}: {counts['upload']} | changes: {counts['enable'] + counts['disable']} "
          f"(enable: {counts['enable']}, disable: {counts['disable']}) | {delete_label}: {counts['delete']}")


async def synchronize(args, mods, token):
    async with Client(token, args.timeout) as client:
        if args.command == "list":
            for mod in client.mods:
                print(f"{'✅ enabled ' if mod['enabled'] else '⏸️ disabled'} {mod['text']}")
            report_summary(client.mods, dict.fromkeys(STATUS, 0), "current")
            return
        actions = plan(mods, client.mods, args.prune, args.refresh)
        print("Applying changes:" if args.apply and actions else "Sync preview:" if actions else "✅ Mods are already synchronized.")
        if not args.apply:
            for action, item in actions:
                print(f"{STATUS[action]} {action:7} {item.label if isinstance(item, Mod) else item['text']}")
        if not args.apply:
            print("Preview only. Use --apply to perform these changes.")
            report_summary(client.mods, {action: sum(a == action for a, _ in actions) for action in STATUS}, "preview")
            return
        counts = dict.fromkeys(STATUS, 0)
        complete = False
        try:
            await apply_actions(args, client, actions, counts)
            if actions:
                async with Client(token, args.timeout) as fresh:
                    client.mods = fresh.mods
            expected = sorted(m.label for m in mods)
            enabled = sorted(m["text"] for m in client.mods if m["enabled"])
            if enabled != expected or (args.prune and len(client.mods) != len(expected)):
                raise RuntimeError("Final remote state differs from the plan; rerun to re-plan")
            complete = True
            if actions:
                print("✅ Synchronization complete.")
        finally:
            if not complete:
                print("⚠️ Synchronization incomplete; counts reflect confirmed operations and the last received remote state.")
            report_summary(client.mods, counts, "applied" if complete else "incomplete")


async def apply_actions(args, client, actions, counts):
    for action, item in actions:
        if action == "upload":
            if client.failure or client.lifecycle != "idle":
                raise RuntimeError("Server must be idle before changing mods")
            existing = {m["id"] for m in client.mods}
            with tempfile.TemporaryDirectory(prefix="factorio-zone-sync-") as temporary:
                prepared = await asyncio.to_thread(prepare_mod, item, Path(temporary), not args.keep_assets)
                await client.mutate("/api/mod/upload", {}, prepared.path)

            def added():
                return [m for m in client.mods if m["text"] == item.label and m["id"] not in existing]

            # Other sessions can trigger mod lists too, so wait for the new record itself.
            await client.wait(added, f"Cannot verify uploaded mod: {item.label} did not appear in the mod list")
            matches = added()
            if len(matches) != 1:
                raise RuntimeError(f"Cannot verify uploaded mod: {item.label}")
            counts["upload"] += 1
            print(f"📦 uploaded {item.label}")
            if not matches[0]["enabled"]:
                await client.mutate("/api/mod/toggle", {"modId": matches[0]["id"], "enabled": "true"})
                counts["enable"] += 1
                print(f"✅ enabled {item.label}")
        else:
            # Several copies can share a title/version, so match the planned ID.
            matches = [m for m in client.mods if m["id"] == item["id"] and m["text"] == item["text"]]
            if len(matches) != 1:
                raise RuntimeError("Remote mods changed during synchronization; rerun to re-plan")
            fields = {"modId": matches[0]["id"]}
            if action != "delete":
                if matches[0]["enabled"] == (action == "enable"):
                    continue
                fields["enabled"] = "true" if action == "enable" else "false"
            await client.mutate("/api/mod/delete" if action == "delete" else "/api/mod/toggle", fields)
            counts[action] += 1
            print(f"{STATUS[action]} {action}d {item['text']}")


def check_save(path):
    if not zipfile.is_zipfile(path):
        raise ValueError(f"Not a ZIP archive: {path}")
    with zipfile.ZipFile(path) as archive:
        if not any(re.fullmatch(r"[^/]+/level\.dat\d*", name) for name in archive.namelist()):
            raise ValueError(f"Not a Factorio save: {path}")


def find_save(value, folder):
    """Resolve a path, or a save name with or without .zip, and check that it is a save."""
    candidates = [Path(value), folder / value, folder / f"{value}.zip"]
    path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        raise ValueError(f"Save not found: {value} (looked in {folder})")
    check_save(path)
    return path


def slot_id(value):
    match = re.fullmatch(r"(?:slot)?([1-9]\d*)", value.lower())
    if not match:
        raise argparse.ArgumentTypeError("expected a slot number such as 4")
    return f"slot{match[1]}"


async def fetch_slots(args, token):
    """Return every slot label by ID, and the site's details of occupied slots by ID."""
    async with Client(token, args.timeout) as client:
        await client.wait(lambda: client.saves is not None)
        return client.saves, {slot: client.slots.get(slot) for slot in client.saves if not slot_is_empty(client, slot)}


def slot_is_empty(client, slot):
    return slot not in client.slots and "empty" in client.saves[slot].lower()


def ask(prompt):
    try:
        answer = input(prompt).strip()
    except EOFError:
        raise RuntimeError("No input available; run this command in a terminal") from None
    if answer.lower() == "q":
        raise RuntimeError("Cancelled")
    return answer


def pick_slot(labels, action):
    print("Save slots:")
    for label in labels.values():
        print(f"  {label}")
    while True:
        try:
            slot = slot_id(ask(f"{action} slot number (q to cancel): "))
        except argparse.ArgumentTypeError:
            slot = None
        if slot in labels:
            return slot
        print("Enter one of the slot numbers above.")


def confirm_replace(label, path):
    """Return whether to back up the old save first; raise unless replacing is confirmed."""
    print(f"⚠️ {label} is not empty. Replacing it with {path.name} permanently deletes the save in that slot.")
    answer = ask("Replace it? [y = yes, b = back up first, then replace, N = cancel]: ").lower()
    if answer not in {"y", "yes", "b"}:
        raise RuntimeError("Cancelled")
    return answer == "b"


def pick_save(folder, page=15):
    """Let the user choose a local save, most recently modified first."""
    entries = [(path, path.stat()) for path in folder.glob("*.zip")]
    if not entries:
        raise ValueError(f"No saves found in {folder}")
    entries.sort(key=lambda entry: entry[1].st_mtime, reverse=True)
    print(f"Saves in {folder}, newest first:")
    shown = 0
    while True:
        for number, (path, stat) in enumerate(entries[shown:shown + page], shown + 1):
            print(f"  {number:3}  {datetime.fromtimestamp(stat.st_mtime):%Y-%m-%d %H:%M}  {stat.st_size / 1048576:6.1f} MiB  {path.stem}")
        shown = min(shown + page, len(entries))
        more = f", m for {len(entries) - shown} more" if shown < len(entries) else ""
        while True:
            answer = ask(f"Save number (q to cancel{more}): ")
            if more and answer.lower() == "m":
                break
            if re.fullmatch(r"[0-9]+", answer) and 1 <= int(answer) <= shown:
                return entries[int(answer) - 1][0]
            print("Enter one of the numbers above.")


async def list_saves(args, token):
    for label in (await fetch_slots(args, token))[0].values():
        print(label)


def check_save_size(client, path):
    limit = LIMIT if client.donated else SAVE_LIMIT
    if path.stat().st_size >= limit:
        raise ValueError(f"{path.name} exceeds the site's save limit (must be under {limit // 1048576} MiB)")


async def replace_save(args, path, token, confirmed):
    """Delete the save the user confirmed, then upload path to its slot."""
    async with Client(token, args.timeout) as client:
        await client.wait(lambda: client.saves is not None)
        # Check everything the upload needs before deleting anything.
        check_save_size(client, path)
        if (client.saves.get(args.slot), client.slots.get(args.slot)) != confirmed:
            raise RuntimeError(f"{args.slot} changed since you confirmed; nothing was deleted")
        try:
            await client.mutate("/api/save/delete", {"save": args.slot})
        except (Unconfirmed, asyncio.CancelledError):  # Ctrl+C cancels the task.
            print(f"⚠️ The old save in {args.slot} may have been deleted, and nothing was uploaded. "
                  "Check the slot with 'saves' before trying again.", file=sys.stderr)
            raise
    try:
        async with Client(token, args.timeout) as fresh:
            await fresh.wait(lambda: fresh.saves is not None and slot_is_empty(fresh, args.slot))
        print(f"🗑️ deleted {confirmed[0]}")
        await upload_save(args, path, token)
    except BaseException:  # Including Ctrl+C, so the user learns about the deletion.
        print(f"⚠️ The old save in {args.slot} was deleted, but the upload was not confirmed. "
              "Check the slot with 'saves' and upload again if it is empty.", file=sys.stderr)
        raise


async def upload_save(args, path, token):
    size = path.stat().st_size
    async with Client(token, args.timeout) as client:
        await client.wait(lambda: client.saves is not None)
        if args.slot not in client.saves:
            raise ValueError(f"Unknown slot; available: {', '.join(client.saves)}")
        # Like the website, only upload to empty slots; replacing deletes first.
        if not slot_is_empty(client, args.slot):
            raise ValueError(f"Slot is not empty: {client.saves[args.slot]}. Choose another slot, or run this in a terminal to confirm replacing it")
        check_save_size(client, path)
        print(f"Uploading {path} ({size:,} bytes) to {args.slot}...")
        await client.mutate("/api/save/upload", {"save": args.slot}, path)
    async with Client(token, args.timeout) as fresh:
        await fresh.wait(lambda: args.slot in fresh.slots and fresh.saves is not None)
        if fresh.slots[args.slot].get("size") != size:
            raise RuntimeError(f"The site reports a different size for {args.slot}; check the save on the website")
        print(f"📦 uploaded {path.name} to {fresh.saves[args.slot]}")


def backup_name(name, slot, now):
    # The name comes from the site, so keep only characters that are safe in a filename.
    stem = re.sub(r"[^\w .()-]", "_", re.sub(r"\.zip$", "", str(name or ""), flags=re.IGNORECASE)).strip(" .")
    return f"{stem or slot}_{now:%Y%m%d-%H%M%S}.zip"


async def backup_save(args, token):
    async with Client(token, args.timeout) as client:
        await client.wait(lambda: client.saves is not None)
        if args.slot not in client.saves:
            raise ValueError(f"Unknown slot; available: {', '.join(client.saves)}")
        if args.slot not in client.slots:
            raise ValueError(f"Nothing to back up: {client.saves[args.slot]}")
        if client.lifecycle != "idle":
            raise RuntimeError("Server must be idle before downloading a save")
        info = client.slots[args.slot]
        target = args.output / backup_name(info.get("name"), args.slot, datetime.now())
        if target.exists():
            raise ValueError(f"Refusing to overwrite {target}")
        args.output.mkdir(parents=True, exist_ok=True)
        print(f"Downloading {client.saves[args.slot]}...")
        # Only a complete, checked download gets the final name.
        partial = target.with_suffix(".part")
        try:
            with partial.open("xb") as file:
                await asyncio.to_thread(client.download, args.slot, file)
            size = partial.stat().st_size
            if size != info.get("size"):
                raise RuntimeError(f"Incomplete download: got {size:,} bytes, expected {info.get('size')}")
            check_save(partial)
            partial.rename(target)
        finally:
            partial.unlink(missing_ok=True)
        print(f"💾 saved {target} ({size:,} bytes)")


def default_mods():
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming")) / "Factorio/mods"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/factorio/mods"
    return Path.home() / ".factorio/mods"


class DataBlob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def dpapi(function, data):
    """Run CryptProtectData/CryptUnprotectData for the current Windows user."""
    if sys.platform != "win32":
        raise RuntimeError("Token storage requires Windows; use FACTORIO_ZONE_USER_TOKEN instead")
    call = getattr(ctypes.WinDLL("crypt32", use_last_error=True), function)
    call.argtypes = [ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                     ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(DataBlob)]
    call.restype = ctypes.c_int
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes, free.restype = [ctypes.c_void_p], ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data, len(data))
    source, result = DataBlob(len(data), ctypes.addressof(buffer)), DataBlob()
    # CRYPTPROTECT_UI_FORBIDDEN: fail instead of showing a system dialog.
    if not call(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise RuntimeError(f"{function} failed (Windows error {ctypes.get_last_error()})")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        free(result.data)


def token_path():
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "factorio-zone-sync/token.dpapi"


def save_token(token):
    encrypted = dpapi("CryptProtectData", token.encode("utf-8"))
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encrypted)
    return path


def load_token():
    if sys.platform != "win32":
        return None
    try:
        encrypted = token_path().read_bytes()
    except FileNotFoundError:
        return None
    try:
        return dpapi("CryptUnprotectData", encrypted).decode("utf-8")
    except (RuntimeError, UnicodeDecodeError):
        raise RuntimeError("Cannot decrypt the stored token; run 'login' again or 'logout' to remove it") from None


def prompt_token():
    token = getpass.getpass("Factorio Zone userToken: ").strip()
    if not token:
        raise ValueError("A userToken is required")
    return token


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="Store the userToken encrypted for the current Windows user (DPAPI)")
    sub.add_parser("logout", help="Remove the stored userToken")
    saves = sub.add_parser("saves", help="List save slots")
    upload = sub.add_parser("upload-save", help="Upload a local save to a slot; asks before replacing a save")
    upload.add_argument("save", nargs="?", help="Save name in the saves directory, or a path to a save ZIP (default: choose from a list)")
    upload.add_argument("slot", nargs="?", type=slot_id, help="Slot number, such as 4 (default: choose from a list)")
    upload.add_argument("--saves-dir", type=Path, default=default_mods().parent / "saves")
    backup = sub.add_parser("backup-save", help="Download a slot to a timestamped local file")
    backup.add_argument("slot", nargs="?", type=slot_id, help="Slot number, such as 4 (default: choose from a list)")
    backup.add_argument("--output", type=Path, default=default_mods().parent / "saves", help="Target directory (default: Factorio's saves)")
    for child in (saves, upload, backup):
        child.add_argument("--timeout", type=float, default=60)
    for command in ("prepare", "list", "sync"):
        child = sub.add_parser(command)
        if command != "list":
            child.add_argument("--mods-dir", type=Path, default=default_mods())
            child.add_argument("--keep-assets", action="store_true")
        if command == "prepare":
            child.add_argument("--output", type=Path, default=Path("out"))
        else:
            child.add_argument("--timeout", type=float, default=60)
        if command == "sync":
            child.add_argument("--apply", action="store_true")
            child.add_argument("--prune", action="store_true", help="Delete remote mods outside the local enabled set")
            child.add_argument("--refresh", action="store_true", help="Re-upload matching versions too")
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            for mod in prepare(args.mods_dir, args.output, not args.keep_assets):
                print(f"{mod.path} ({mod.path.stat().st_size:,} bytes)")
        elif args.command == "login":
            if sys.platform != "win32":
                raise RuntimeError("Token storage requires Windows; use FACTORIO_ZONE_USER_TOKEN instead")
            print(f"Token stored encrypted in {save_token(prompt_token())}")
        elif args.command == "logout":
            existed = token_path().exists()
            token_path().unlink(missing_ok=True)
            print("Stored token removed." if existed else "No stored token.")
        else:
            if args.timeout <= 0:
                raise ValueError("--timeout must be positive")
            if args.command == "upload-save":
                if args.slot is None and not sys.stdin.isatty():
                    raise ValueError("Specify a save and a slot when not running in a terminal")
                save = find_save(args.save, args.saves_dir) if args.save else None
            if args.command == "backup-save" and args.slot is None and not sys.stdin.isatty():
                raise ValueError("Specify a slot when not running in a terminal")
            token = os.environ.get("FACTORIO_ZONE_USER_TOKEN", "").strip() or load_token() or prompt_token()
            if args.command == "saves":
                asyncio.run(list_saves(args, token))
            elif args.command == "upload-save":
                # Prompt between sessions, so none is held open while waiting for input.
                labels, occupied = asyncio.run(fetch_slots(args, token))
                if args.slot is None:
                    args.slot = pick_slot(labels, "Upload to")
                if save is None:
                    save = find_save(pick_save(args.saves_dir), args.saves_dir)
                if args.slot in occupied and sys.stdin.isatty():
                    if confirm_replace(labels[args.slot], save):
                        args.output = args.saves_dir
                        asyncio.run(backup_save(args, token))
                    asyncio.run(replace_save(args, save, token, (labels[args.slot], occupied[args.slot])))
                else:
                    asyncio.run(upload_save(args, save, token))
            elif args.command == "backup-save":
                if args.slot is None:
                    labels, occupied = asyncio.run(fetch_slots(args, token))
                    if not occupied:
                        raise ValueError("Nothing to back up: all slots are empty")
                    args.slot = pick_slot({slot: labels[slot] for slot in labels if slot in occupied}, "Back up")
                asyncio.run(backup_save(args, token))
            else:
                mods = discover(args.mods_dir) if args.command == "sync" else []
                asyncio.run(synchronize(args, mods, token))
    except (Exception, KeyboardInterrupt) as error:
        # Never print arbitrary network exceptions: they can contain credentials.
        if isinstance(error, (ValueError, RuntimeError)):
            message = str(error)
        elif isinstance(error, OSError) and error.filename:  # A local file or directory
            message = f"{error.strerror}: {error.filename}"
        else:
            message = type(error).__name__
        print(f"Error: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

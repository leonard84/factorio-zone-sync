import asyncio
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import factorio_zone_sync as app


class PreparationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.mods = self.root / "mods"
        self.mods.mkdir()
        (self.mods / "mod-list.json").write_text(json.dumps({"mods": [
            {"name": "base", "enabled": True},
            {"name": "quality", "enabled": True},
            {"name": "example", "enabled": True},
            {"name": "disabled", "enabled": False},
        ]}))

    def archive(self, version):
        path = self.mods / f"example_{version}.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in {
                "info.json": json.dumps({"name": "example", "title": "Example", "version": version}),
                "control.lua": "return {}",
                "graphics/ICON.PNG": "image",
                "sound/test.ogg": "sound",
                ".git/config": "git",
                "locale/en/locale.cfg": "text",
            }.items():
                archive.writestr(f"example_{version}/{name}", data)
        return path

    def test_preparation_selects_newest_and_preserves_original(self):
        self.archive("1.2.0")
        source = self.archive("1.10.0")
        original = source.read_bytes()
        (self.mods / "mod-settings.dat").write_bytes(b"settings")
        mods = app.prepare(self.mods, self.root / "out")
        self.assertEqual([m.version for m in mods], ["1.10.0", "3.14.15"])
        self.assertEqual(source.read_bytes(), original)
        with zipfile.ZipFile(mods[0].path) as archive:
            self.assertEqual(len(archive.namelist()), 3)
            self.assertIn("example_1.10.0/control.lua", archive.namelist())
        with zipfile.ZipFile(mods[1].path) as archive:
            self.assertEqual(archive.read("mod-settings.dat"), b"settings")
            self.assertEqual(json.loads(archive.read("info.json"))["name"], "mod-settings.dat")

    def test_pinned_version(self):
        self.archive("1.2.0")
        self.archive("1.10.0")
        (self.mods / "mod-list.json").write_text('{"mods":[{"name":"example","version":"1.2.0","enabled":true}]}')
        self.assertEqual(app.discover(self.mods)[0].version, "1.2.0")

    def test_missing_enabled_mod_fails(self):
        with self.assertRaisesRegex(ValueError, "Missing ZIP"):
            app.discover(self.mods)

    def test_keep_assets_and_no_settings(self):
        self.archive("1.0.0")
        mods = app.prepare(self.mods, self.root / "out", strip=False)
        self.assertEqual(len(mods), 1)
        with zipfile.ZipFile(mods[0].path) as archive:
            self.assertEqual(len(archive.namelist()), 6)

    def test_no_overwrite(self):
        self.archive("1.0.0")
        with self.assertRaisesRegex(ValueError, "overwrite"):
            app.prepare(self.mods, self.mods)


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.local = app.Mod("example", "1.0.0", "Example", Path("unused"))
        self.remote = {"id": 7, "text": "Example 1.0.0", "enabled": True}

    def test_idempotent(self):
        self.assertEqual(app.plan([self.local], [self.remote]), [])

    def test_enable_and_disable(self):
        remote = [{**self.remote, "enabled": False}, {"id": 8, "text": "Old 1.0.0", "enabled": True}]
        self.assertEqual([a for a, _ in app.plan([self.local], remote)], ["enable", "disable"])

    def test_upload_before_prune(self):
        self.assertEqual([a for a, _ in app.plan([self.local], [{**self.remote, "text": "Old 0.1.0"}], True)], ["upload", "delete"])

    def test_settings_always_refreshed(self):
        mod = app.Mod("mod-settings.dat", "3.14.15", "mod-settings.dat", Path("unused"))
        self.assertEqual(app.plan([mod], [{**self.remote, "text": mod.label}])[0][0], "upload")

    def test_ambiguous_remote_fails(self):
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            app.plan([self.local], [self.remote, {**self.remote, "id": 8}])


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    def test_http_form_and_upload(self):
        requests = []

        class Opener:
            def open(self, request, timeout):
                requests.append(request)
                return io.BytesIO(b'{"statusCode":200}')

        client = app.Client("not-sent-on-mutations")
        client.secret = "secret with & symbols"
        with patch("urllib.request.build_opener", return_value=Opener()):
            client.request("/api/mod/toggle", {"modId": 1, "enabled": "false"})
            with tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "example.zip"
                archive.write_bytes(b"zip-content")
                client.request("/api/mod/upload", {}, archive)
        form = app.urllib.parse.parse_qs(requests[0].data.decode())
        self.assertEqual(form["visitSecret"], [client.secret])
        self.assertEqual(form["enabled"], ["false"])
        self.assertNotIn(b"not-sent-on-mutations", requests[1].data)
        self.assertIn(b'name="size"\r\n\r\n11\r\n', requests[1].data)
        self.assertIn(b'name="file"; filename="mod.zip"', requests[1].data)
        self.assertIn(b"zip-content", requests[1].data)

    async def test_login_snapshot_and_mutation(self):
        class Socket:
            def __init__(self):
                self.queue = asyncio.Queue()
                self.queue.put_nowait(json.dumps({"type": "visit", "secret": "test-secret"}))
                self.closed = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                return await self.queue.get()

            async def close(self):
                self.closed = True

        socket = Socket()
        calls = []
        loop = asyncio.get_running_loop()

        async def connect(*args, **kwargs):
            self.assertEqual(args[0], "wss://factorio.zone/ws")
            return socket

        def request(endpoint, fields, file=None):
            calls.append((endpoint, fields))
            if endpoint.endswith("login"):
                loop.call_soon_threadsafe(socket.queue.put_nowait, '{"type":"idle"}')
            loop.call_soon_threadsafe(socket.queue.put_nowait, '{"type":"mods","mods":[]}')
            return {"statusCode": 200, "userToken": "test-token"}

        # Inject the optional dependency so tests run without installation or network.
        import types
        module = types.ModuleType("websockets.asyncio.client")
        module.connect = connect
        client = app.Client("test-token", timeout=1)
        with patch.dict("sys.modules", {"websockets.asyncio.client": module}), patch.object(client, "request", request):
            async with client:
                self.assertEqual(client.secret, "test-secret")
                self.assertEqual(client.mods, [])
                await client.mutate("/api/mod/toggle", {"modId": 1, "enabled": "false"})
                client.lifecycle = "running"
                with self.assertRaisesRegex(RuntimeError, "idle"):
                    await client.mutate("/api/mod/delete", {"modId": 1})
        self.assertTrue(socket.closed)
        self.assertEqual(calls[0][1], {"userToken": "test-token", "revision": 4, "reconnected": "false"})
        self.assertEqual(len(calls), 2)

    async def test_disconnect_fails_wait(self):
        client = app.Client("test", timeout=0.1)
        client.failure = RuntimeError("secret details")
        with self.assertRaisesRegex(RuntimeError, "session failed"):
            await client.wait(lambda: False)


if __name__ == "__main__":
    unittest.main()

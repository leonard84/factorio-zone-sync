import asyncio
from datetime import datetime
import io
import json
import os
from pathlib import Path
import sys
import socket
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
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
            {"name": "recycler", "enabled": True},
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
        self.assertEqual([m.version for m in mods], ["1.10.0", app.settings_version(b"settings")])
        self.assertEqual(source.read_bytes(), original)
        with zipfile.ZipFile(mods[0].path) as archive:
            self.assertEqual(len(archive.namelist()), 3)
            self.assertIn("example_1.10.0/control.lua", archive.namelist())
        with zipfile.ZipFile(mods[1].path) as archive:
            self.assertEqual(archive.read("mod-settings.dat"), b"settings")
            info = json.loads(archive.read("info.json"))
        self.assertEqual((info["name"], info["title"]), ("mod-settings.dat", "mod-settings.dat"))
        self.assertEqual(info["version"], app.settings_version(b"settings"))

    def test_settings_version_is_valid_and_stable(self):
        # SHA-256 of empty input starts with e3b0 c442 98fc.
        self.assertEqual(app.settings_version(b""), "58288.50242.39164")
        for data in (b"", b"a", b"b"):
            self.assertTrue(all(part <= 65535 for part in app.version_key(app.settings_version(data))))

    def test_settings_fingerprint_follows_content(self):
        self.archive("1.0.0")
        path = self.mods / "mod-settings.dat"
        path.write_bytes(b"one")
        first = app.discover(self.mods)[-1]
        self.assertEqual(app.discover(self.mods)[-1].label, first.label)
        path.write_bytes(b"two")
        self.assertNotEqual(app.discover(self.mods)[-1].label, first.label)
        with self.assertRaisesRegex(ValueError, "changed while syncing"):
            app.prepare_mod(first, self.root / "out")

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

    def test_prepared_filename_follows_metadata(self):
        # The server rejects a mod whose filename is not exactly <name>_<version>.zip.
        source = self.archive("1.0.0")
        source.rename(self.mods / "example_1.0.0 (1).zip")
        self.assertEqual(app.prepare(self.mods, self.root / "out")[0].path.name, "example_1.0.0.zip")

    def test_no_overwrite(self):
        self.archive("1.0.0")
        with self.assertRaisesRegex(ValueError, "overwrite"):
            app.prepare(self.mods, self.mods)

    def test_missing_mod_list_is_named(self):
        with patch.dict("os.environ", {"FACTORIO_ZONE_USER_TOKEN": "test"}), patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(app.main(["sync", "--mods-dir", str(self.root / "none")]), 1)
        self.assertIn("mod-list.json", err.getvalue())

    def test_cli_preview_only_discovers_metadata(self):
        source = self.archive("1.0.0")
        (self.mods / "mod-settings.dat").write_bytes(b"settings")
        with patch.dict("os.environ", {"FACTORIO_ZONE_USER_TOKEN": "test"}), \
                patch.object(app, "synchronize", new_callable=AsyncMock) as sync, \
                patch.object(app, "prepare_mod") as prepare, \
                patch.object(app.tempfile, "TemporaryDirectory") as temporary:
            self.assertEqual(app.main(["sync", "--mods-dir", str(self.mods)]), 0)
        prepare.assert_not_called()
        temporary.assert_not_called()
        self.assertEqual([m.path for m in sync.call_args.args[1]], [source, self.mods / "mod-settings.dat"])


class TokenTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        environment = patch.dict("os.environ", {"LOCALAPPDATA": temp.name})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("FACTORIO_ZONE_USER_TOKEN", None)

    def run_cli(self, *argv, entered=""):
        """Return (exit code, stdout, stderr, token passed to synchronize, prompt mock)."""
        with patch.object(app, "synchronize", new_callable=AsyncMock) as sync, \
                patch.object(app.getpass, "getpass", return_value=entered) as prompt, \
                patch("sys.stdout", io.StringIO()) as out, patch("sys.stderr", io.StringIO()) as err:
            code = app.main(list(argv))
        token = sync.call_args.args[2] if sync.call_args else None
        return code, out.getvalue(), err.getvalue(), token, prompt

    @unittest.skipUnless(sys.platform == "win32", "requires DPAPI")
    def test_login_use_and_logout(self):
        code, out, _, _, _ = self.run_cli("login", entered=" sécret-token ")
        self.assertEqual(code, 0)
        self.assertNotIn("sécret-token", out)
        self.assertNotIn("sécret-token".encode(), app.token_path().read_bytes())
        code, _, _, token, prompt = self.run_cli("list")
        self.assertEqual((code, token), (0, "sécret-token"))
        prompt.assert_not_called()
        with patch.dict("os.environ", {"FACTORIO_ZONE_USER_TOKEN": "override"}):
            self.assertEqual(self.run_cli("list")[3], "override")
        self.run_cli("login", entered="new")
        self.assertEqual(self.run_cli("list")[3], "new")
        self.assertEqual(self.run_cli("logout")[0], 0)
        self.assertFalse(app.token_path().exists())

    @unittest.skipUnless(sys.platform == "win32", "requires DPAPI")
    def test_corrupt_token_fails_with_hint(self):
        app.save_token("secret")
        app.token_path().write_bytes(b"garbage")
        code, _, err, token, _ = self.run_cli("list")
        self.assertEqual((code, token), (1, None))
        self.assertIn("run 'login' again", err)

    def test_prompted_token_is_not_stored(self):
        self.assertEqual(self.run_cli("list", entered="typed")[3], "typed")
        self.assertFalse(app.token_path().exists())

    def test_empty_login_is_rejected(self):
        self.assertEqual(self.run_cli("login", entered="  ")[0], 1)
        self.assertFalse(app.token_path().exists())

    def test_logout_without_token(self):
        self.assertEqual(self.run_cli("logout")[:2], (0, "No stored token.\n"))

    def test_other_platforms(self):
        with patch.object(app.sys, "platform", "linux"):
            code, _, err, _, prompt = self.run_cli("login", entered="secret")
            self.assertEqual(code, 1)
            self.assertIn("requires Windows", err)
            prompt.assert_not_called()
            self.assertEqual(self.run_cli("list", entered="typed")[3], "typed")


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

    def settings(self, data=b"settings"):
        return app.Mod("mod-settings.dat", app.settings_version(data), "mod-settings.dat", Path("unused"))

    def test_unchanged_settings_are_skipped(self):
        mod = self.settings()
        current = {**self.remote, "text": mod.label}
        stale = {**self.remote, "id": 9, "text": self.settings(b"old").label}
        self.assertEqual(app.plan([mod], [current]), [])
        self.assertEqual(app.plan([mod], [current, stale]), [("delete", stale)])
        self.assertEqual(app.plan([mod], [current], refresh=True), [("upload", mod), ("delete", current)])
        disabled = {**current, "enabled": False}
        self.assertEqual(app.plan([mod], [disabled]), [("enable", disabled)])

    def test_changed_settings_replace_all_old_copies(self):
        mod = self.settings()
        remote = [{**self.remote, "text": "mod-settings.dat 3.14.15"},
                  {**self.remote, "id": 8, "text": self.settings(b"old").label}]
        remote[1]["enabled"] = False
        old = {"id": 1, "text": "Old 1.0.0", "enabled": True}
        for prune, retire in ((False, "disable"), (True, "delete")):
            self.assertEqual(app.plan([mod], [old, *remote], prune),
                             [("upload", mod), ("delete", remote[0]), ("delete", remote[1]), (retire, old)])

    def test_newest_duplicate_is_kept(self):
        newest = {**self.remote, "id": 8}
        self.assertEqual(app.plan([self.local], [newest, self.remote]), [("disable", self.remote)])
        self.assertEqual(app.plan([self.local], [newest, {**self.remote, "enabled": False}]), [])


class LazySyncTests(unittest.IsolatedAsyncioTestCase):
    async def run_sync(self, *, apply=True, refresh=False, matched=True, enabled=True,
                       settings=False, fail_upload=False, keep_assets=False, lifecycle="idle", prune=False,
                       settings_current=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "example_1.0.0.zip"
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr("example_1.0.0/info.json", '{"name":"example","version":"1.0.0","title":"Example"}')
                archive.writestr("example_1.0.0/icon.png", b"image")
            mods = [app.Mod("example", "1.0.0", "Example", source)]
            if settings:
                path = root / "mod-settings.dat"
                path.write_bytes(b"settings")
                mods.append(app.Mod("mod-settings.dat", app.settings_version(b"settings"), "mod-settings.dat", path))
            remote = [{"id": i, "text": m.label, "enabled": enabled} for i, m in enumerate(mods)] if matched else []
            if settings and matched and not settings_current:
                remote[-1]["text"] = "mod-settings.dat 3.14.15"
            client = AsyncMock()
            client.__aenter__.return_value = client
            client.mods, client.failure, client.lifecycle = remote, None, lifecycle
            uploaded = []

            async def mutate(endpoint, fields, file=None):
                if endpoint.endswith("upload"):
                    self.assertTrue(file.exists())
                    self.assertNotEqual(file, source)
                    with zipfile.ZipFile(file) as archive:
                        uploaded.append((file, archive.namelist()))
                        info_path = next(n for n in archive.namelist() if n.endswith("info.json"))
                        info = json.loads(archive.read(info_path))
                    if fail_upload:
                        raise RuntimeError("Upload failed")
                    label = f"{info['title']} {info['version']}"
                    # The live service adds a record instead of replacing the old one.
                    new_id = max((m["id"] for m in client.mods), default=-1) + 1
                    client.mods = [*client.mods, {"id": new_id, "text": label, "enabled": True}]
                elif endpoint.endswith("delete"):
                    client.mods = [m for m in client.mods if m["id"] != fields["modId"]]
                elif endpoint.endswith("toggle"):
                    next(m for m in client.mods if m["id"] == fields["modId"])["enabled"] = fields["enabled"] == "true"

            client.mutate.side_effect = mutate
            args = SimpleNamespace(command="sync", timeout=1, prune=prune, refresh=refresh,
                                   apply=apply, keep_assets=keep_assets)
            with patch.object(app, "Client", return_value=client), \
                    patch.object(app, "prepare_mod", wraps=app.prepare_mod) as prepare, \
                    patch.object(app.tempfile, "TemporaryDirectory", wraps=tempfile.TemporaryDirectory) as temporary, \
                    patch("sys.stdout", new_callable=io.StringIO) as output:
                if fail_upload or (not matched and lifecycle != "idle"):
                    with self.assertRaises(RuntimeError):
                        await app.synchronize(args, mods, "test")
                else:
                    await app.synchronize(args, mods, "test")
                self.output = output.getvalue()
            for path, _ in uploaded:
                self.assertFalse(path.parent.exists(), "Upload temporary directory was not removed")
            self.assertTrue(source.exists())
            self.remote = client.mods
            return prepare.call_count, temporary.call_count, uploaded

    async def test_preview_never_prepares_missing_mods_or_settings(self):
        self.assertEqual(await self.run_sync(apply=False, matched=False, settings=True), (0, 0, []))
        self.assertIn("📦 upload", self.output)
        self.assertTrue(self.output.endswith("Summary (preview): remote mods: 0 | active mods: 0 | to upload: 2 | changes: 0 (enable: 0, disable: 0) | to delete: 0\n"))

    async def test_matching_mods_need_no_preparation(self):
        self.assertEqual(await self.run_sync(), (0, 0, []))

    async def test_enable_only_needs_no_preparation(self):
        self.assertEqual(await self.run_sync(enabled=False), (0, 0, []))
        self.assertIn("✅ enabled Example 1.0.0", self.output)
        self.assertIn("remote mods: 1 | active mods: 1 | uploaded: 0 | changes: 1 (enable: 1, disable: 0)", self.output)

    async def test_missing_mod_is_prepared_and_stripped(self):
        prepared, temporary, uploads = await self.run_sync(matched=False)
        self.assertEqual((prepared, temporary), (1, 1))
        self.assertEqual(uploads[0][1], ["example_1.0.0/info.json"])
        self.assertEqual(uploads[0][0].name, "example_1.0.0.zip")
        self.assertIn("📦 uploaded Example 1.0.0", self.output)
        self.assertIn("remote mods: 1 | active mods: 1 | uploaded: 1 | changes: 0", self.output)

    async def test_refresh_prepares_matching_mod_and_honors_keep_assets(self):
        prepared, _, uploads = await self.run_sync(refresh=True, keep_assets=True)
        self.assertEqual(prepared, 1)
        self.assertIn("example_1.0.0/icon.png", uploads[0][1])

    async def test_current_settings_need_no_upload(self):
        self.assertEqual(await self.run_sync(settings=True, settings_current=True), (0, 0, []))
        self.assertIn("already synchronized", self.output)

    async def test_only_settings_prepared_when_mod_matches(self):
        prepared, _, uploads = await self.run_sync(settings=True)
        self.assertEqual(prepared, 1)
        self.assertEqual(set(uploads[0][1]), {"info.json", "mod-settings.dat"})
        self.assertEqual([(m["id"], m["enabled"]) for m in self.remote], [(0, True), (2, True)])
        self.assertIn("disable: 0) | deleted: 1", self.output)
        self.assertIn("Synchronization complete.", self.output)

    async def test_final_state_is_verified_with_fresh_login(self):
        def client(mods):
            result = AsyncMock(mods=mods, failure=None, lifecycle="idle")
            result.__aenter__.return_value = result
            result.__aexit__.return_value = False
            return result

        old = {"id": 1, "text": "Old 1.0.0", "enabled": True}
        args = SimpleNamespace(command="sync", timeout=1, prune=False, refresh=False, apply=True)
        with patch.object(app, "Client", side_effect=[client([old]), client([old])]), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            with self.assertRaisesRegex(RuntimeError, "Final remote state differs"):
                await app.synchronize(args, [], "test")
        self.assertIn("Summary (incomplete)", output.getvalue())

    async def test_failed_settings_upload_keeps_old_copy(self):
        await self.run_sync(settings=True, fail_upload=True)
        self.assertEqual([m["id"] for m in self.remote], [0, 1])

    async def test_prune_deletes_superseded_copies(self):
        await self.run_sync(settings=True, refresh=True, prune=True)
        self.assertEqual([(m["id"], m["enabled"]) for m in self.remote], [(2, True), (3, True)])
        self.assertIn("uploaded: 2 | changes: 0 (enable: 0, disable: 0) | deleted: 2", self.output)

    async def test_upload_failure_cleans_temporary_archive(self):
        prepared, _, uploads = await self.run_sync(matched=False, fail_upload=True)
        self.assertEqual(prepared, 1)
        self.assertEqual(len(uploads), 1)
        self.assertIn("Summary (incomplete): remote mods: 0 | active mods: 0 | uploaded: 0", self.output)
        self.assertNotIn("Synchronization complete.", self.output)

    async def test_refresh_enabled_by_upload_does_not_toggle_twice(self):
        await self.run_sync(refresh=True, enabled=False)
        self.assertIn("uploaded: 1 | changes: 0", self.output)

    async def test_mixed_preview_and_prune_counts(self):
        mods = [app.Mod("a", "1.0.0", "A", Path("unused")), app.Mod("b", "1.0.0", "B", Path("unused"))]
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.mods = [{"id": 1, "text": "A 1.0.0", "enabled": False},
                       {"id": 2, "text": "Old 1.0.0", "enabled": True}]
        for prune in (False, True):
            with self.subTest(prune=prune), patch.object(app, "Client", return_value=client), patch("sys.stdout", new_callable=io.StringIO) as output:
                args = SimpleNamespace(command="sync", timeout=1, prune=prune, refresh=False, apply=False)
                await app.synchronize(args, mods, "test")
                if prune:
                    self.assertIn("🗑️ delete", output.getvalue())
                    self.assertIn("changes: 1 (enable: 1, disable: 0) | to delete: 1", output.getvalue())
                else:
                    self.assertIn("⏸️ disable", output.getvalue())
                    self.assertIn("changes: 2 (enable: 1, disable: 1) | to delete: 0", output.getvalue())
                self.assertIn("remote mods: 2 | active mods: 1 | to upload: 1", output.getvalue())
        client.mutate.assert_not_called()

    async def test_running_server_does_not_prepare_uploads(self):
        self.assertEqual(await self.run_sync(matched=False, lifecycle="running"), (0, 0, []))


class SaveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.save = self.root / "My Save.zip"
        with zipfile.ZipFile(self.save, "w") as archive:
            archive.writestr("My Save/level.dat0", b"data")
        self.labels = {"slot1": "slot 1 (2.1.28, 2.0MB)", "slot2": "slot 2 (empty)"}

    def upload(self, *argv, lifecycle="idle", size=None, donated=False, answers=None, fail=None, on_answer=None,
               error=RuntimeError("Request failed")):
        """Run against a simulated service; answers=None means no terminal.

        Return (exit code, stdout, stderr)."""
        labels, slots = dict(self.labels), {"slot1": {"name": "old.zip", "size": self.save.stat().st_size}}

        def request(endpoint, fields, file=None):
            slot = fields["save"]
            if endpoint == fail:
                raise error
            if endpoint == "/api/save/delete":
                del slots[slot]
                labels[slot] = f"slot {slot[4:]} (empty)"
            else:
                self.assertNotIn(slot, slots)
                slots[slot] = {"size": self.save.stat().st_size if size is None else size}
                labels[slot] = f"slot {slot[4:]} (2.1.28, 0.1MB)"

        def client(token, timeout):
            result = real_client(token, 0.05)
            result.saves, result.slots, result.lifecycle, result.donated = dict(labels), dict(slots), lifecycle, donated
            result.request = self.request
            result.download = lambda slot, file: file.write(self.save.read_bytes())
            return result

        def answer(prompt):
            if on_answer:
                on_answer(slots)
            return remaining.pop(0)

        real_client, remaining = app.Client, list(answers or [])
        self.request = Mock(side_effect=request)
        # Patch the class before replacing it, so no test connects to the live service.
        with patch.object(app.Client, "__aenter__", lambda self: asyncio.sleep(0, self)), \
                patch.object(app.Client, "__aexit__", lambda self, *args: asyncio.sleep(0)), \
                patch.object(app, "Client", client), \
                patch("sys.stdin", Mock(isatty=lambda: answers is not None)), \
                patch("builtins.input", side_effect=answer), \
                patch.dict("os.environ", {"FACTORIO_ZONE_USER_TOKEN": "test"}), \
                patch("sys.stdout", io.StringIO()) as out, patch("sys.stderr", io.StringIO()) as err:
            code = app.main(["upload-save", *argv, "--saves-dir", str(self.root)])
        self.assertEqual(remaining, [])
        return code, out.getvalue(), err.getvalue()

    def endpoints(self):
        return [call.args[0] for call in self.request.call_args_list]

    def test_replace_after_confirmation(self):
        code, out, err = self.upload("My Save", "1", answers=["y"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("slot 1 (2.1.28, 2.0MB) is not empty", out)
        self.assertEqual(self.endpoints(), ["/api/save/delete", "/api/save/upload"])
        self.assertEqual(list(self.root.glob("old_*.zip")), [])

    def test_replace_with_backup(self):
        self.assertEqual(self.upload("My Save", "1", answers=["b"])[0], 0)
        self.assertEqual(self.endpoints(), ["/api/save/delete", "/api/save/upload"])
        backup, = self.root.glob("old_*.zip")
        self.assertEqual(backup.read_bytes(), self.save.read_bytes())

    def test_failed_backup_prevents_replacement(self):
        with patch.object(app, "backup_save", side_effect=RuntimeError("Backup failed")):
            self.assertIn("Backup failed", self.upload("My Save", "1", answers=["b"])[2])
        self.request.assert_not_called()

    def test_replace_defaults_to_cancel(self):
        for answer in ("", "n", "q", "1"):
            with self.subTest(answer=answer):
                self.assertIn("Cancelled", self.upload("My Save", "1", answers=[answer])[2])
                self.request.assert_not_called()

    def test_replace_checks_before_deleting(self):
        with patch.object(app, "SAVE_LIMIT", 10):
            self.assertIn("save limit", self.upload("My Save", "1", answers=["y"])[2])
        self.request.assert_not_called()
        self.assertIn("must be idle", self.upload("My Save", "1", answers=["y"], lifecycle="running")[2])
        self.request.assert_not_called()
        changed = lambda slots: slots.update(slot1={"name": "newer.zip", "size": 9})
        self.assertIn("nothing was deleted", self.upload("My Save", "1", answers=["y"], on_answer=changed)[2])
        self.request.assert_not_called()

    def test_failed_replacement_reports_deleted_save(self):
        code, _, err = self.upload("My Save", "1", answers=["y"], fail="/api/save/upload")
        self.assertEqual(code, 1)
        self.assertIn("was deleted, but the upload was not confirmed", err)
        code, _, err = self.upload("My Save", "1", answers=["y"], fail="/api/save/delete")
        self.assertEqual((code, err), (1, "Error: Request failed\n"))

    def test_unconfirmed_deletion_warns(self):
        code, _, err = self.upload("My Save", "1", answers=["y"], fail="/api/save/delete", error=app.Unconfirmed("Lost"))
        self.assertEqual(code, 1)
        self.assertIn("may have been deleted", err)
        self.assertEqual(self.endpoints(), ["/api/save/delete"])
        _, _, err = self.upload("My Save", "1", answers=["y"], lifecycle="running")
        self.assertNotIn("may have been deleted", err)

    def test_upload_to_empty_slot(self):
        for name, slot in (("My Save", "2"), ("My Save.zip", "slot2"), (str(self.save), "2")):
            with self.subTest(name=name):
                code, out, err = self.upload(name, slot)
                self.assertEqual((code, err), (0, ""))
                self.assertIn("uploaded My Save.zip to slot 2 (2.1.28", out)
                self.request.assert_called_once_with("/api/save/upload", {"save": "slot2"}, self.save)

    def test_rejected_uploads_send_nothing(self):
        for argv, options, message in (
            (("My Save", "1"), {}, "not empty"),
            (("My Save", "7"), {}, "Unknown slot"),
            (("missing", "2"), {}, "Save not found"),
            (("My Save", "2"), {"lifecycle": "running"}, "must be idle"),
        ):
            with self.subTest(message=message):
                code, _, err = self.upload(*argv, **options)
                self.assertEqual(code, 1)
                self.assertIn(message, err)
                self.request.assert_not_called()

    def test_size_limit_depends_on_donation(self):
        with patch.object(app, "SAVE_LIMIT", 10):
            self.assertIn("save limit", self.upload("My Save", "2")[2])
            self.request.assert_not_called()
            self.assertEqual(self.upload("My Save", "2", donated=True)[0], 0)

    def test_unverified_upload_fails(self):
        code, out, err = self.upload("My Save", "2", size=5)
        self.assertEqual(code, 1)
        self.assertIn("different size", err)
        self.assertNotIn("uploaded", out)

    def pick(self, function, answers, *args, **options):
        """Return (result or error message, printed output)."""
        with patch("builtins.input", side_effect=answers), patch("sys.stdout", io.StringIO()) as out:
            try:
                result = function(*args, **options)
            except (ValueError, RuntimeError) as error:
                result = str(error)
        return result, out.getvalue()

    def test_pick_slot(self):
        result, out = self.pick(app.pick_slot, ["", "x", "9", "2"], self.labels, "Upload to")
        self.assertEqual(result, "slot2")
        self.assertEqual(out.count("Enter one of"), 3)
        self.assertEqual(self.pick(app.pick_slot, ["q"], self.labels, "Upload to")[0], "Cancelled")

    def test_pick_save_sorts_by_recency_and_pages(self):
        folder = self.root / "saves"
        folder.mkdir()
        for day, name in ((3, "newest"), (1, "oldest"), (2, "middle")):
            path = folder / f"{name}.zip"
            path.write_bytes(b"")
            time = datetime(2026, 12, day, 18, 5).timestamp()
            os.utime(path, (time, time))
        result, out = self.pick(app.pick_save, ["1"], folder)
        self.assertEqual(result.name, "newest.zip")
        self.assertLess(out.index("2026-12-03 18:05"), out.index("2026-12-02 18:05"))
        self.assertLess(out.index("middle"), out.index("oldest"))
        # Entries that are not shown yet cannot be chosen.
        result, out = self.pick(app.pick_save, ["3", "0", "m", "3"], folder, page=2)
        self.assertEqual(result.name, "oldest.zip")
        self.assertEqual((out.count("Enter one of"), out.count("newest\n")), (2, 1))
        self.assertIn("No saves", self.pick(app.pick_save, [], self.root / "none")[0])

    def test_upload_without_arguments_uses_pickers(self):
        code, out, err = self.upload(answers=["2", "1"])
        self.assertEqual((code, err), (0, ""))
        self.assertLess(out.index("Save slots"), out.index("newest first"))
        self.request.assert_called_once_with("/api/save/upload", {"save": "slot2"}, self.save)
        self.assertEqual(self.upload("My Save", answers=["2"])[0], 0)
        self.assertEqual(self.upload(answers=["1", "1", "y"])[0], 0)
        self.assertEqual(self.endpoints(), ["/api/save/delete", "/api/save/upload"])
        self.assertIn("Cancelled", self.upload(answers=["2", "q"])[2])
        self.request.assert_not_called()

    def test_pickers_need_a_terminal(self):
        self.assertIn("Specify a save and a slot", self.upload()[2])
        # The Windows null device claims to be a terminal.
        self.assertIn("No input available", self.pick(app.pick_slot, EOFError, self.labels, "Upload to")[0])

    def backup(self, slot="1", content=None, size=None, lifecycle="idle", name="../My: Save.zip", answers=None):
        """Return (exit code, stderr, files in the output directory)."""
        content = self.save.read_bytes() if content is None else content
        client = app.Client("test", timeout=0.05)
        client.saves, client.lifecycle = self.labels, lifecycle
        client.slots = {"slot1": {"name": name, "size": len(content) if size is None else size}}
        client.download = Mock(side_effect=lambda slot, file: file.write(content))
        self.download = client.download
        output = self.root / "backups"
        with patch.object(app.Client, "__aenter__", lambda self: asyncio.sleep(0, self)), \
                patch.object(app.Client, "__aexit__", lambda self, *args: asyncio.sleep(0)), \
                patch.object(app, "Client", return_value=client), \
                patch("sys.stdin", Mock(isatty=lambda: answers is not None)), \
                patch("builtins.input", side_effect=answers), \
                patch.object(app, "datetime", Mock(now=lambda: datetime(2026, 12, 29, 18, 5, 9))), \
                patch.dict("os.environ", {"FACTORIO_ZONE_USER_TOKEN": "test"}), \
                patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()) as err:
            code = app.main(["backup-save", *([slot] if slot else []), "--output", str(output)])
        return code, err.getvalue(), sorted(p.name for p in output.glob("*"))

    def test_backup_has_timestamp_and_never_overwrites(self):
        name = "_My_ Save_20261229-180509.zip"
        self.assertEqual(self.backup(), (0, "", [name]))
        self.assertEqual((self.root / "backups" / name).read_bytes(), self.save.read_bytes())
        code, err, files = self.backup(content=b"other")
        self.assertEqual((code, files), (1, [name]))
        self.assertIn("overwrite", err)
        self.download.assert_not_called()

    def test_backup_without_slot_uses_picker(self):
        code, err, files = self.backup(slot=None)
        self.assertEqual((code, files), (1, []))
        self.assertIn("Specify a slot", err)
        self.assertIn("Cancelled", self.backup(slot=None, answers=["q"])[1])
        self.download.assert_not_called()
        with patch.object(app, "pick_slot", wraps=app.pick_slot) as picker:
            code, err, files = self.backup(slot=None, answers=["2", "1"])
        self.assertEqual(picker.call_args.args[0], {"slot1": self.labels["slot1"]})
        self.assertEqual((code, err, len(files)), (0, "", 1))
        self.assertEqual(self.download.call_args.args[0], "slot1")

    def test_backup_picker_with_only_empty_slots(self):
        async def slots(args, token):
            return {"slot2": self.labels["slot2"]}, {}

        with patch.object(app, "fetch_slots", slots):
            self.assertIn("all slots are empty", self.backup(slot=None, answers=[])[1])

    def test_backup_without_name_uses_slot(self):
        self.assertEqual(self.backup(name=None)[2], ["slot1_20261229-180509.zip"])

    def test_failed_backup_leaves_no_file(self):
        for options, message in (
            ({"size": 5}, "Incomplete download"),
            ({"content": b'{"statusCode":500}'}, "Not a ZIP"),
            ({"slot": "2"}, "Nothing to back up"),
            ({"slot": "7"}, "Unknown slot"),
            ({"lifecycle": "running"}, "must be idle"),
        ):
            with self.subTest(message=message):
                code, err, files = self.backup(**options)
                self.assertEqual((code, files), (1, []))
                self.assertIn(message, err)

    def test_only_factorio_saves_are_accepted(self):
        with zipfile.ZipFile(self.root / "mod.zip", "w") as archive:
            archive.writestr("mod/info.json", "{}")
        (self.root / "text.zip").write_text("no archive")
        self.assertIn("Not a Factorio save", self.upload("mod", "2")[2])
        self.assertIn("Not a ZIP", self.upload("text", "2")[2])


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    def test_http_form_and_upload(self):
        requests, test = [], self

        class Opener:
            def open(self, request, timeout):
                body = request.data
                if not isinstance(body, bytes):
                    body = b"".join(body)
                    test.assertEqual(request.get_header("Content-length"), str(len(body)))
                requests.append(SimpleNamespace(full_url=request.full_url, data=body))
                return io.BytesIO(b'{"statusCode":200}')

        client = app.Client("not-sent-on-mutations")
        client.secret = "secret with & symbols"
        with patch("urllib.request.build_opener", return_value=Opener()):
            client.request("/api/mod/toggle", {"modId": 1, "enabled": "false"})
            with tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "Some Mod_0.3.11.zip"
                archive.write_bytes(b"zip-content")
                client.request("/api/mod/upload", {}, archive)
                save = Path(directory) / "My Säve.zip"
                save.write_bytes(b"save-content")
                client.request("/api/save/upload", {"save": "slot4"}, save)
            downloaded = io.BytesIO()
            client.download("slot4", downloaded)
        self.assertEqual(downloaded.getvalue(), b'{"statusCode":200}')
        self.assertTrue(requests[3].full_url.endswith("/api/save/download"))
        self.assertEqual(app.urllib.parse.parse_qs(requests[3].data.decode()), {"save": ["slot4"], "visitSecret": [client.secret]})
        form = app.urllib.parse.parse_qs(requests[0].data.decode())
        self.assertEqual(form["visitSecret"], [client.secret])
        self.assertEqual(form["enabled"], ["false"])
        self.assertNotIn(b"not-sent-on-mutations", requests[1].data)
        self.assertIn(b'name="size"\r\n\r\n11\r\n', requests[1].data)
        self.assertIn(b'name="file"; filename="Some Mod_0.3.11.zip"', requests[1].data)
        self.assertIn(b"zip-content", requests[1].data)
        self.assertIn(b'name="save"\r\n\r\nslot4\r\n', requests[2].data)
        self.assertIn(b'filename="My_S_ve.zip"', requests[2].data)

    def test_request_failures_are_classified(self):
        def http_error(code):
            return app.urllib.error.HTTPError("url", code, "", {}, None)

        for error, unconfirmed in ((http_error(403), False), (http_error(502), True), (ConnectionResetError(), True),
                                   (app.http.client.RemoteDisconnected(), True), (TimeoutError(), True)):
            with self.subTest(error=error), \
                    patch("urllib.request.build_opener", return_value=Mock(open=Mock(side_effect=error))):
                with self.assertRaises(RuntimeError) as caught:
                    app.Client("test").request("/api/save/delete", {"save": "slot1"})
                self.assertEqual(isinstance(caught.exception, app.Unconfirmed), unconfirmed)

    def test_slow_upload_may_exceed_timeout(self):
        content = os.urandom(8 * 1048576)
        received = bytearray()

        def serve():
            connection, _ = listener.accept()
            with connection:
                while content[-64:] not in received[-65536 - 1024:]:
                    data = connection.recv(65536)
                    if not data:
                        return
                    received.extend(data)
                    time.sleep(0.02)
                connection.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 18\r\nConnection: close\r\n\r\n{"statusCode":200}')

        with socket.create_server(("127.0.0.1", 0)) as listener, tempfile.TemporaryDirectory() as directory:
            save = Path(directory) / "save.zip"
            save.write_bytes(content)
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            start = time.monotonic()
            with patch.object(app, "BASE", f"http://127.0.0.1:{listener.getsockname()[1]}"):
                app.Client("test", timeout=1).request("/api/save/upload", {"save": "slot1"}, save)
            elapsed = time.monotonic() - start
            thread.join(5)
        self.assertGreater(elapsed, 1)
        self.assertIn(content, received)

    async def test_upload_ignores_unrelated_mod_lists(self):
        for appears in (True, False):
            with self.subTest(appears=appears), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "mod-settings.dat"
                path.write_bytes(b"settings")
                mod = app.Mod(app.SETTINGS, app.settings_version(b"settings"), app.SETTINGS, path)
                old = {"id": 1, "text": "Old 1.0.0", "enabled": True}
                messages = asyncio.Queue()
                client = app.Client("test", timeout=1 if appears else 0.2)
                client.mods, client.lifecycle, client.request = [old], "idle", Mock()

                class Socket:
                    def __aiter__(self):
                        return self

                    async def __anext__(self):
                        return json.dumps({"type": "mods", "mods": await messages.get()})

                async def events():
                    await messages.put([old])  # Triggered by another session
                    await asyncio.sleep(0.1)
                    if appears:
                        await messages.put([old, {"id": 2, "text": mod.label, "enabled": True}])

                client.socket = Socket()
                reader = asyncio.create_task(client.receive())
                client.request.side_effect = lambda *args: asyncio.run_coroutine_threadsafe(events(), loop) and None
                loop = asyncio.get_running_loop()
                counts = dict.fromkeys(app.STATUS, 0)
                try:
                    with patch("sys.stdout", io.StringIO()):
                        work = app.apply_actions(SimpleNamespace(keep_assets=False), client, [("upload", mod)], counts)
                        if appears:
                            await work
                        else:
                            with self.assertRaisesRegex(RuntimeError, "did not appear in the mod list"):
                                await work
                finally:
                    reader.cancel()
                self.assertEqual(counts["upload"], int(appears))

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
                for message in ({"type": "slot", "slot": "slot1", "size": 5},
                                {"type": "options", "name": "saves", "options": {"slot1": "slot 1"}},
                                {"type": "options", "name": "regions", "options": {}}):
                    loop.call_soon_threadsafe(socket.queue.put_nowait, json.dumps(message))
                loop.call_soon_threadsafe(socket.queue.put_nowait, '{"type":"idle"}')
                mods = [{"id": 1, "text": "A", "enabled": True}, {"id": 2, "text": "B", "enabled": True}]
                loop.call_soon_threadsafe(socket.queue.put_nowait, json.dumps({"type": "mods", "mods": mods}))
            # Like the live service, send no mod list after toggles.
            return {"statusCode": 200, "userToken": "test-token"}

        # Inject the optional dependency so tests run without installation or network.
        import types
        module = types.ModuleType("websockets.asyncio.client")
        module.connect = connect
        client = app.Client("test-token", timeout=1)
        with patch.dict("sys.modules", {"websockets.asyncio.client": module}), patch.object(client, "request", request):
            async with client:
                self.assertEqual(client.secret, "test-secret")
                self.assertEqual((client.saves, client.slots["slot1"]["size"]), ({"slot1": "slot 1"}, 5))
                self.assertEqual([m["enabled"] for m in client.mods], [True, True])
                await client.mutate("/api/mod/toggle", {"modId": 1, "enabled": "false"})
                self.assertEqual([m["enabled"] for m in client.mods], [False, True])
                await client.mutate("/api/mod/delete", {"modId": 1})
                self.assertEqual([m["id"] for m in client.mods], [2])
                client.lifecycle = "running"
                with self.assertRaisesRegex(RuntimeError, "idle"):
                    await client.mutate("/api/mod/delete", {"modId": 1})
        self.assertTrue(socket.closed)
        self.assertEqual(calls[0][1], {"userToken": "test-token", "revision": 4, "reconnected": "false"})
        self.assertEqual(len(calls), 3)

    async def test_wait_timeout_is_explained(self):
        with self.assertRaisesRegex(RuntimeError, "Timed out"):
            await app.Client("test", timeout=0.01).wait(lambda: False)

    async def test_disconnect_fails_wait(self):
        client = app.Client("test", timeout=0.1)
        client.failure = RuntimeError("secret details")
        with self.assertRaisesRegex(RuntimeError, "session failed"):
            await client.wait(lambda: False)


if __name__ == "__main__":
    unittest.main()

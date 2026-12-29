"""Offline regression tests for the staging-to-production promotion script."""
from pathlib import Path
import json
import shutil
import subprocess
import sys
import tempfile
import unittest

import promote

ROOT = Path(__file__).resolve().parent.parent


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True, stderr=subprocess.STDOUT).strip()


class PromotionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.stage, self.prod = base / "stage", base / "prod"
        for root in (self.stage, self.prod):
            root.mkdir()
            git(root, "init", "-b", "main")
            git(root, "config", "user.name", "Promotion Test")
            git(root, "config", "user.email", "test@example.invalid")
            git(root, "config", "commit.gpgsign", "false")
            for platform in promote.PLATFORMS:
                (root / "apps" / platform).mkdir(parents=True)
            (root / ".gitignore").write_text("__pycache__/\n")
        for path in ("tools/build_catalog.py", "schema/app.schema.json"):
            dest = self.prod / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, dest)

    def put(self, root, path, data):
        dest = root / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data if isinstance(data, bytes) else promote.json_bytes(data))
        return dest

    def entry(self, root, number, name, platform="vita", filename=None, icon=None, **extra):
        filename = filename or f"{number:04d}-{name}.json"
        icon = icon or f"{number:04d}-{name}.png"
        entry = {
            "id": number, "name": name, "author": "Test",
            "platform": platform, "category": "game",
            "repo": f"test/{name}", "icon": icon, "description": "Fixture",
        }
        if platform == "vita":
            entry["titleid"] = (name.upper().replace("-", "") + "000000000")[:9]
        entry.update(extra)
        self.put(root, f"apps/{platform}/{filename}", entry)
        self.put(root, f"icons_{platform}/{icon}", name.encode())
        return entry

    def commit(self, root):
        git(root, "add", "-A")
        git(root, "commit", "-m", "Fixture")

    def snapshot(self):
        for root in (self.stage, self.prod):
            self.commit(root)

    def cli(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools/promote.py"), "--no-sync",
             "--test-dir", str(self.stage), "--prod-dir", str(self.prod), *args],
            text=True, capture_output=True,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stderr)
        return result

    def assert_clean(self):
        for root in (self.stage, self.prod):
            self.assertEqual(git(root, "status", "--porcelain"), "")

    def test_multiple_collisions_platform_scope_and_idempotence(self):
        original = self.entry(self.prod, 2254, "fury")
        self.entry(self.stage, 2254, "fury")
        self.entry(self.stage, 2254, "gato", screenshots=["screenshots/gato.png"], trailer="gato.mp4")
        self.put(self.stage, "screenshots/gato.png", b"screenshot")
        self.put(self.stage, "videos/gato.mp4", b"trailer")
        self.entry(self.stage, 2254, "zebra")
        self.entry(self.stage, 2254, "psp-game", platform="psp")
        self.entry(self.stage, 2255, "high")
        self.put(self.stage, "cache/downloads.json", {"vita:2254": {"tag": "ambiguous"}, "vita:2256": {"tag": "reserved"}})
        self.snapshot()
        before = [git(root, "rev-parse", "HEAD") for root in (self.stage, self.prod)]
        dry_run = self.cli("--dry-run")
        self.assertIn("2254 -> 2257", dry_run.stderr)
        self.assertIn("2254 -> 2258", dry_run.stderr)
        self.assertEqual(before, [git(root, "rev-parse", "HEAD") for root in (self.stage, self.prod)])
        self.assert_clean()
        self.cli()
        for root in (self.stage, self.prod):
            entries = {(e["platform"], e["name"]): e for _, e in promote.read_entries(root)}
            self.assertEqual(entries[("vita", "fury")], original)
            self.assertEqual(entries[("vita", "gato")]["id"], 2257)
            self.assertEqual(entries[("vita", "zebra")]["id"], 2258)
            self.assertEqual(entries[("psp", "psp-game")]["id"], 2254)
            self.assertEqual(entries[("vita", "high")]["id"], 2255)
            gato = entries[("vita", "gato")]
            for asset in promote.assets(gato):
                self.assertTrue((root / asset).is_file())
            self.assertFalse((root / "apps/vita/2254-gato.json").exists())
            self.assertFalse((root / "screenshots/gato.png").exists())
        self.assertEqual(promote.download_cache(self.stage)["vita:2254"]["tag"], "ambiguous")
        heads = [git(root, "rev-parse", "HEAD") for root in (self.stage, self.prod)]
        self.assertIn("Nothing new", self.cli().stderr)
        self.assertEqual(heads, [git(root, "rev-parse", "HEAD") for root in (self.stage, self.prod)])
        self.assert_clean()

    def test_same_filename_different_app_and_cache_migration(self):
        self.entry(self.prod, 10, "old", filename="0010-game.json")
        self.entry(self.stage, 10, "new", filename="0010-game.json")
        self.entry(self.prod, 12, "retired")
        self.commit(self.prod)
        (self.prod / "apps/vita/0012-retired.json").unlink()
        self.put(self.stage, "cache/downloads.json", {"vita:10": {"tag": "v1"}})
        self.snapshot()
        self.cli()
        self.assertEqual(json.loads((self.prod / "apps/vita/0010-game.json").read_text())["name"], "old")
        self.assertEqual(json.loads((self.prod / "apps/vita/0013-game.json").read_text())["name"], "new")
        self.assertEqual(promote.download_cache(self.stage), {"vita:13": {"tag": "v1"}})
        self.assert_clean()

    def test_asset_collision_and_shared_screenshot(self):
        self.entry(self.prod, 1, "old", icon="common.png", screenshots=["screenshots/shared.png"])
        self.put(self.prod, "screenshots/shared.png", b"production")
        self.entry(self.stage, 2, "new", platform="psp", icon="common.png", screenshots=["screenshots/shared.png"])
        self.entry(self.stage, 3, "other", screenshots=["screenshots/shared.png"])
        self.put(self.stage, "screenshots/shared.png", b"staging")
        self.snapshot()
        self.cli()
        self.assertEqual((self.prod / "icons_vita/common.png").read_bytes(), b"old")
        self.assertEqual((self.prod / "screenshots/shared.png").read_bytes(), b"production")
        for root in (self.stage, self.prod):
            entries = {e["name"]: e for _, e in promote.read_entries(root)}
            self.assertEqual(entries["new"]["id"], 2)
            self.assertNotEqual(entries["new"]["icon"], "common.png")
            for name in ("new", "other"):
                self.assertEqual((root / entries[name]["screenshots"][0]).read_bytes(), b"staging")
        self.assertFalse((self.stage / "screenshots/shared.png").exists())
        self.assert_clean()

    def test_restore_existing_assets_without_overwriting_metadata(self):
        self.entry(self.prod, 1, "existing", screenshots=["screenshots/missing.png"])
        self.entry(self.stage, 1, "existing", screenshots=["screenshots/missing.png"], description="changed")
        self.put(self.stage, "screenshots/missing.png", b"image")
        self.snapshot()
        self.cli()
        self.assertEqual((self.prod / "screenshots/missing.png").read_bytes(), b"image")
        self.assertEqual(promote.read_entries(self.prod)[0][1]["description"], "Fixture")
        self.assertIn("Nothing new", self.cli().stderr)
        self.assert_clean()

    def edit(self, root, path, **changes):
        entry = json.loads((root / path).read_text())
        entry.update(changes)
        self.put(root, path, entry)
        self.commit(root)

    def prod_entry(self, path):
        return json.loads((self.prod / path).read_text())

    def test_updates_existing_entry_when_staging_is_ahead(self):
        path = "apps/vita/0001-game.json"
        for root in (self.stage, self.prod):
            self.entry(root, 1, "game", trusted=False)
        self.snapshot()
        self.edit(self.prod, path, trusted=True)
        self.put(self.stage, "screenshots/0001-1.png", b"shot")
        self.put(self.stage, "icons_vita/0001-game.png", b"new icon")
        self.edit(self.stage, path, description="Better", ai_assisted=True, screenshots=["screenshots/0001-1.png"])
        self.assertIn("0 new and 1 updated", self.cli("--dry-run").stderr)
        self.assertEqual(self.prod_entry(path)["description"], "Fixture")
        self.cli()
        entry = self.prod_entry(path)
        self.assertEqual((entry["id"], entry["description"], entry["ai_assisted"], entry["trusted"]), (1, "Better", True, True))
        self.assertEqual((self.prod / "screenshots/0001-1.png").read_bytes(), b"shot")
        self.assertEqual((self.prod / "icons_vita/0001-game.png").read_bytes(), b"new icon")
        self.assertEqual(git(self.prod, "log", "-1", "--format=%s"), "Update 1 entry from the test catalog")
        self.assertIn("Nothing new", self.cli().stderr)
        self.assert_clean()

    def test_never_reverts_newer_or_diverged_production(self):
        newer, both, icon = (f"apps/vita/000{i}-{n}.json" for i, n in ((1, "newer"), (2, "both"), (3, "icon")))
        for root in (self.stage, self.prod):
            for number, name in ((1, "newer"), (2, "both"), (3, "icon")):
                self.entry(root, number, name)
        self.snapshot()
        self.edit(self.prod, newer, description="Production fix")
        self.edit(self.prod, both, description="Production text")
        self.edit(self.stage, both, description="Staging text")
        self.put(self.prod, "icons_vita/0003-icon.png", b"production icon")
        self.commit(self.prod)
        result = self.cli().stderr
        self.assertIn("production is newer", result)
        self.assertIn("edited on both sides", result)
        self.assertIn("Nothing new", result)
        self.assertEqual(self.prod_entry(newer)["description"], "Production fix")
        self.assertEqual(self.prod_entry(both)["description"], "Production text")
        self.assertEqual((self.prod / "icons_vita/0003-icon.png").read_bytes(), b"production icon")
        self.assert_clean()

    def test_store_prerelease_flag_stays_in_staging(self):
        path = "apps/vita/0001-store.json"
        for root in (self.stage, self.prod):
            self.entry(root, 1, "store", prerelease=False)
        self.snapshot()
        self.edit(self.stage, path, prerelease=True)
        self.assertIn("Nothing new", self.cli().stderr)
        self.edit(self.stage, path, description="Better")
        self.cli()
        entry = self.prod_entry(path)
        self.assertEqual((entry["description"], entry["prerelease"]), ("Better", False))

    def test_app_listed_twice_updates_the_matching_id(self):
        for root in (self.stage, self.prod):
            for number in (1, 2):
                self.entry(root, number, "game", filename=f"000{number}-game.json")
        self.snapshot()
        self.edit(self.stage, "apps/vita/0002-game.json", description="Better")
        self.cli()
        self.assertEqual(self.prod_entry("apps/vita/0001-game.json")["description"], "Fixture")
        self.assertEqual(self.prod_entry("apps/vita/0002-game.json")["description"], "Better")
        self.assert_clean()

    def test_update_and_new_entry_together(self):
        for root in (self.stage, self.prod):
            self.entry(root, 1, "game")
        self.snapshot()
        self.entry(self.stage, 2, "fresh")
        self.edit(self.stage, "apps/vita/0001-game.json", description="Better")
        self.cli()
        self.assertEqual(
            git(self.prod, "log", "-1", "--format=%s"),
            "Promote 1 new entry and update 1 entry from the test catalog",
        )
        self.assertEqual(len(promote.read_entries(self.prod)), 2)
        self.assert_clean()

    def test_missing_asset_and_invalid_schema_leave_repositories_untouched(self):
        self.entry(self.prod, 1, "old")
        self.entry(self.stage, 1, "new", screenshots=["screenshots/missing.png"])
        self.snapshot()
        self.assertIn("missing asset", self.cli(success=False).stderr)
        self.assert_clean()
        self.put(self.stage, "screenshots/missing.png", b"image")
        path = self.stage / "apps/vita/0001-new.json"
        entry = json.loads(path.read_text())
        entry["category"] = "invalid"
        self.put(self.stage, "apps/vita/0001-new.json", entry)
        self.commit(self.stage)
        heads = [git(root, "rev-parse", "HEAD") for root in (self.stage, self.prod)]
        self.assertIn("invalid", self.cli(success=False).stderr)
        self.assertEqual(heads, [git(root, "rev-parse", "HEAD") for root in (self.stage, self.prod)])
        self.assert_clean()

    def test_failed_staging_commit_restores_files(self):
        self.entry(self.prod, 1, "old")
        self.entry(self.stage, 1, "new")
        self.snapshot()
        hook = self.stage / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.cli(success=False)
        self.assertTrue((self.stage / "apps/vita/0001-new.json").is_file())
        self.assert_clean()

    def test_allocator_wraps_and_reports_exhaustion(self):
        used = {1, 9999}
        self.assertEqual(promote.allocate_id(used), 2)
        with self.assertRaises(SystemExit):
            promote.allocate_id(set(range(1, 10000)))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Promote new and updated staging entries to the official catalog.

Published production IDs never change. A new entry with a conflicting or
retired platform-scoped ID gets a fresh ID from both catalogs' unused space.
Its staging JSON and assets are renamed as needed, and the same corrected
entry is promoted.

An existing production entry is updated only when staging is demonstrably
ahead: what production has now must be an older version of the staging file,
according to git history. Entries edited directly in production are left alone
and reported, so a promotion never reverts a production fix. The production
ID and the build-computed "trusted" flag are always kept.

Validate the entire plan before writing. Repairs and promotions are
committed in their respective repositories; --push publishes staging first.
Dry runs only inspect the current local checkouts and never write.

Usage:
    python tools/promote.py
    python tools/promote.py --dry-run
    python tools/promote.py --push
    python tools/promote.py --prod-dir ../other-catalog
"""

from __future__ import annotations

import argparse
from collections import Counter
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLATFORMS = ("vita", "psp")
MAX_ID = 9999
# Rewritten by each catalog's own build, with different rules.
BUILD_FIELDS = {"trusted"}
# Deliberate differences that must never reach production: the staging catalog
# follows the store app's own pre-releases.
STAGING_ONLY = {("vita", 1): {"prerelease"}}


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def ensure_clean(root: Path, label: str) -> None:
    status = git("status", "--porcelain", cwd=root)
    if status:
        raise SystemExit(f"{label} ({root}) has uncommitted changes:\n{status}")


def sync_repo(root: Path) -> None:
    """Never merge divergent histories or change branches."""
    if git("branch", "--show-current", cwd=root) != "main":
        raise SystemExit(f"{root}: switch to main before promoting")
    git("fetch", "origin", cwd=root)
    try:
        git("merge", "--ff-only", "origin/main", cwd=root)
    except subprocess.CalledProcessError as e:
        raise SystemExit(f"{root} cannot fast-forward to origin/main:\n{e.stderr}")


def read_entries(root: Path) -> list[tuple[Path, dict]]:
    entries = []
    for platform in PLATFORMS:
        for path in sorted((root / "apps" / platform).glob("*.json")):
            if path.name.startswith("_"):
                continue
            entry = json.loads(path.read_text(encoding="utf-8"))
            if entry.get("platform") != platform:
                raise SystemExit(f"{path}: platform does not match directory")
            number = entry.get("id")
            if type(number) is not int or not 1 <= number <= MAX_ID:
                raise SystemExit(f"{path}: invalid ID {number}")
            entries.append((path.relative_to(root), entry))
    return entries


def slug(path: Path) -> str:
    return re.sub(r"^\d+-", "", path.stem)


def same_app(path: Path, entry: dict, other_path: Path, other: dict) -> bool:
    """Recognize a renamed app, without equating unrelated apps sharing an ID."""
    if entry["platform"] != other["platform"] or slug(path) != slug(other_path):
        return False
    same_name = entry["name"].casefold() == other["name"].casefold()
    repo = entry.get("repo", "").casefold()
    same_repo = bool(repo) and repo == other.get("repo", "").casefold()
    titleid = entry.get("titleid")
    same_title = bool(titleid) and titleid == other.get("titleid")
    url = entry.get("direct_url")
    same_url = bool(url) and url == other.get("direct_url")
    return (same_name and (same_repo or same_title or same_url)) or (same_repo and same_title)


def download_cache(root: Path) -> dict:
    path = root / "cache/downloads.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def reserved_ids(root: Path, entries: list[tuple[Path, dict]], cache: dict) -> dict[str, set[int]]:
    used = {platform: set() for platform in PLATFORMS}
    for path, entry in entries:
        platform = entry["platform"]
        used[platform].add(entry["id"])
        match = re.match(r"^(\d+)-", path.name)
        if match:
            used[platform].add(int(match[1]))
    # Retired IDs may still be stored in users' favourites.
    history = git("log", "--all", "--format=", "--name-only", "--", "apps", cwd=root)
    for platform, number in re.findall(r"^apps/(vita|psp)/(\d+)-", history, re.M):
        used[platform].add(int(number))
    for key in cache:
        match = re.fullmatch(r"(vita|psp):(\d+)", key)
        if match:
            used[match[1]].add(int(match[2]))
    return used


def allocate_id(used: set[int]) -> int:
    candidate = max(used, default=0) + 1
    if candidate > MAX_ID:
        candidate = next((i for i in range(1, MAX_ID + 1) if i not in used), 0)
    if not candidate:
        raise SystemExit("No unused catalog IDs remain")
    used.add(candidate)
    return candidate


def asset_path(directory: str, name: str) -> Path:
    path = Path(name)
    if not name or path.is_absolute() or ".." in path.parts or "\\" in name:
        raise SystemExit(f"Unsafe asset path: {name}")
    if directory:
        if path.name != name:
            raise SystemExit(f"Expected asset basename: {name}")
        return Path(directory) / path
    if len(path.parts) < 2 or path.parts[0] != "screenshots":
        raise SystemExit(f"Expected screenshot under screenshots/: {name}")
    return path


def assets(entry: dict) -> list[Path]:
    result = [asset_path("icons_" + entry["platform"], entry["icon"])]
    result.extend(asset_path("", shot) for shot in entry.get("screenshots", []))
    if entry.get("trailer"):
        result.append(asset_path("videos", entry["trailer"]))
    return result


def json_bytes(entry: dict) -> bytes:
    return (json.dumps(entry, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def kept_fields(entry: dict) -> set[str]:
    """Fields whose production value survives an update."""
    return {"id"} | BUILD_FIELDS | STAGING_ONLY.get((entry["platform"], entry["id"]), set())


def content(entry: dict, ignored: set[str]) -> dict:
    """What a contributor wrote; an absent optional field equals its default."""
    return {k: v for k, v in entry.items() if k not in ignored and v not in (False, "", [])}


def file_versions(root: Path, path: Path) -> list[tuple[int, bytes]]:
    """Committed versions of a file as (commit time, data), newest first."""
    versions = []
    for line in git("log", "--format=%H %ct", "--", path.as_posix(), cwd=root).splitlines():
        commit, when = line.split()
        shown = subprocess.run(
            ["git", "show", f"{commit}:{path.as_posix()}"], cwd=root, capture_output=True
        )
        if shown.returncode == 0:  # Fails for the commit that deleted the file.
            versions.append((int(when), shown.stdout))
    return versions


def staging_status(stage: tuple[Path, Path], prod: tuple[Path, Path], stage_now, prod_now, parse) -> str:
    """Tell which side moved on: "ahead" (staging), "behind" or "diverged"."""
    def history(root, path):
        result = []
        for when, data in file_versions(root, path):
            try:
                result.append((when, parse(data)))
            except ValueError:
                continue  # A past version that was not valid JSON.
        return result

    def since(versions, current):
        """When the current content was introduced; uncommitted edits are newest."""
        when = float("inf")
        for committed, data in versions:
            if data != current:
                break
            when = committed
        return when

    stage_history, prod_history = history(*stage), history(*prod)
    prod_is_old = any(data == prod_now for _, data in stage_history)
    stage_is_old = any(data == stage_now for _, data in prod_history)
    if prod_is_old and stage_is_old:  # One side went back to an earlier version.
        return "ahead" if since(stage_history, stage_now) > since(prod_history, prod_now) else "behind"
    return "ahead" if prod_is_old else "behind" if stage_is_old else "diverged"


def plan_update(test_dir: Path, prod_dir: Path, path: Path, original: dict,
                prod_path: Path, existing: dict, shared: Counter, prod_changes: dict):
    """Return (updated entry, asset changes, changed names), or None to leave it."""
    label = f"[{original['platform']}] {existing['id']}: {prod_path.name}"
    kept = kept_fields(existing)
    stage_now, prod_now = content(original, kept), content(existing, kept)
    entry = existing
    changed = sorted(k for k in stage_now.keys() | prod_now.keys() if stage_now.get(k) != prod_now.get(k))
    if changed:
        status = staging_status(
            (test_dir, path), (prod_dir, prod_path), stage_now, prod_now,
            lambda data: content(json.loads(data), kept),
        )
        if status != "ahead":
            reason = "production is newer" if status == "behind" else "edited on both sides, merge by hand"
            log(f"  Not updated {label} ({', '.join(changed)}): {reason}")
            return None
        entry = {k: v for k, v in original.items() if k not in kept}
        # Keep production's own values, in the usual field order.
        order = list(original) + [k for k in existing if k not in original]
        entry = {
            k: existing[k] if k in kept else entry[k]
            for k in order if (k in existing if k in kept else k in entry)
        }

    updates = {}
    own = set(assets(existing))
    for source in assets(entry):
        data = planned_data(test_dir, {}, source)
        current = planned_data(prod_dir, prod_changes, source)
        if data is None:
            if current is None and changed:
                raise SystemExit(f"{path}: missing asset {source}")
            continue
        if current == data:
            continue
        if current is not None:
            if shared[source] > (source in own):
                log(f"  Not updated {label}: {source} is used by another production entry")
                return None
            status = staging_status(
                (test_dir, source), (prod_dir, source), data, current, bytes
            )
            if status != "ahead":
                reason = "production is newer" if status == "behind" else "edited on both sides"
                log(f"  Not updated {label}: {source}, {reason}")
                return None
        updates[source] = data
        changed.append(source.as_posix())
    return (entry, updates, changed) if changed else None


def planned_data(root: Path, changes: dict, path: Path) -> bytes | None:
    if path in changes:
        return changes[path]
    target = root / path
    if (not target.resolve().is_relative_to(root.resolve())
            or target.is_symlink() or (target.exists() and not target.is_file())):
        raise SystemExit(f"Unsafe file path: {target}")
    return target.read_bytes() if target.is_file() else None


def unique_asset(path: Path, unavailable, max_name: int) -> Path:
    index = 1
    while True:
        serial = "" if index == 1 else f"-{index}"
        limit = max_name - len(serial) - len(path.suffix)
        if limit < 1:
            raise SystemExit(f"Cannot allocate a safe asset filename for {path}")
        candidate = path.with_name(path.stem[:limit] + serial + path.suffix)
        if not unavailable(candidate):
            return candidate
        index += 1


def plan_promotion(test_dir: Path, prod_dir: Path):
    test_entries = read_entries(test_dir)
    prod_entries = read_entries(prod_dir)
    stage_cache = download_cache(test_dir)
    stage_ids = reserved_ids(test_dir, test_entries, stage_cache)
    prod_ids = reserved_ids(prod_dir, prod_entries, download_cache(prod_dir))
    used = {p: stage_ids[p] | prod_ids[p] for p in PLATFORMS}
    occupied = {(e["platform"], e["id"]) for _, e in prod_entries}
    stage_counts = Counter((e["platform"], e["id"]) for _, e in test_entries)
    prod_by_slug = {}
    for path, entry in prod_entries:
        prod_by_slug.setdefault((entry["platform"], slug(path)), []).append((path, entry))
    stage_changes, prod_changes = {}, {}
    stage_final = dict(test_entries)
    prod_final = dict(prod_entries)
    stage_refs = Counter(asset for _, e in test_entries for asset in assets(e))
    prod_refs = {asset for _, e in prod_entries for asset in assets(e)}
    reserved_assets = set(stage_refs) | prod_refs
    prod_icon_names = {e["icon"] for _, e in prod_entries}
    stage_icon_counts = Counter(e["icon"] for _, e in test_entries)
    prod_shared = Counter(asset for _, e in prod_entries for asset in set(assets(e)))
    promoted, updated = [], []
    cache_changed = False

    for path, original in test_entries:
        platform, old_id = original["platform"], original["id"]
        matches = [
            (p, e) for p, e in prod_by_slug.get((platform, slug(path)), [])
            if same_app(path, original, p, e)
        ]
        if matches:
            # Older versions of promote.py copied only icons. Restore missing
            # assets for an existing app only when staging has the exact reference.
            source_assets = set(assets(original))
            for _, existing in matches:
                for source in assets(existing):
                    if source not in source_assets or planned_data(prod_dir, prod_changes, source) is not None:
                        continue
                    data = planned_data(test_dir, {}, source)
                    if data is not None:
                        prod_changes[source] = data
                        log(f"  Restore missing production asset: {source}")
            # The same app can be listed twice; the ID tells the listings apart.
            matches = [m for m in matches if m[1]["id"] == old_id] or matches
            if len(matches) > 1:
                log(f"  Not updated {path.name}: matches several production entries")
                continue
            prod_path, existing = matches[0]
            update = plan_update(
                test_dir, prod_dir, path, original, prod_path, existing, prod_shared, prod_changes
            )
            if update:
                entry, asset_changes, changed = update
                prod_changes.update(asset_changes)
                if entry != existing:
                    prod_changes[prod_path] = json_bytes(entry)
                    prod_final[prod_path] = entry
                # New entries planned later must not reuse these names.
                prod_refs.update(assets(entry))
                prod_shared.update(set(assets(entry)) - set(assets(existing)))
                prod_icon_names.add(entry["icon"])
                updated.append((platform, entry, changed))
                log(f"  Update [{platform}] {entry['id']}: {prod_path.name} ({', '.join(changed)})")
            continue

        entry = dict(original)
        new_path = path
        if (platform, old_id) in occupied or old_id in prod_ids[platform] or path in prod_final:
            new_id = allocate_id(used[platform])
            entry["id"] = new_id
            new_path = path.with_name(f"{new_id:04d}-{slug(path)}.json")
            log(f"  ID collision [{platform}] {old_id} -> {new_id}: {path.name}")
            old_key, new_key = f"{platform}:{old_id}", f"{platform}:{new_id}"
            if stage_counts[(platform, old_id)] == 1 and old_key in stage_cache:
                stage_cache[new_key] = stage_cache.pop(old_key)
                cache_changed = True
            elif stage_counts[(platform, old_id)] > 1 and old_key in stage_cache:
                log(f"  Ambiguous shared download cache {old_key}: not transferred to {new_key}")
        occupied.add((platform, entry["id"]))
        if new_path in prod_final or (new_path != path and new_path in stage_final):
            raise SystemExit(f"Unexpected destination collision: {new_path}")

        old_assets = assets(original)
        new_assets = []
        for index, source in enumerate(old_assets):
            data = planned_data(test_dir, {}, source)
            if data is None:
                raise SystemExit(f"{path}: missing asset {source}")
            is_icon = index == 0
            is_trailer = source.parts[0] == "videos"
            prod_data = planned_data(prod_dir, prod_changes, source)
            rename = (
                new_path != path
                or (prod_data is not None and prod_data != data)
                or (source in prod_refs and prod_data is None)
                or (is_icon and (source.name in prod_icon_names or stage_icon_counts[source.name] > 1))
            )
            target = source
            if rename:
                stem = new_path.stem[:54]
                if is_icon:
                    candidate = source.with_name(stem + ".png")
                elif is_trailer:
                    candidate = source.with_name(stem + source.suffix)
                else:
                    candidate = source.with_name(f"{stem}-{index}{source.suffix}")

                def unavailable(p):
                    return (
                        p in reserved_assets or p in stage_changes or p in prod_changes
                        or planned_data(test_dir, {}, p) is not None
                        or planned_data(prod_dir, {}, p) is not None
                        or (is_icon and (p.name in prod_icon_names or stage_icon_counts[p.name] > 0))
                    )

                max_name = 65 if is_icon else 56 if is_trailer else 120 - len(candidate.parent.as_posix()) - 1
                target = unique_asset(candidate, unavailable, max_name)
                stage_changes[target] = data
                stage_refs[source] -= 1
                stage_refs[target] += 1
                if stage_refs[source] == 0:
                    stage_changes[source] = None
                log(f"  Asset: {source} -> {target}")

            if planned_data(prod_dir, prod_changes, target) != data:
                prod_changes[target] = data
            prod_refs.add(target)
            new_assets.append(target)
            if is_icon:
                prod_icon_names.add(target.name)

        entry["icon"] = new_assets[0].name
        if "screenshots" in original:
            entry["screenshots"] = [p.as_posix() for p in new_assets if p.parts[0] == "screenshots"]
        if original.get("trailer"):
            entry["trailer"] = next(p.name for p in new_assets if p.parts[0] == "videos")
        if entry != original or path != new_path:
            if path != new_path:
                stage_changes[path] = None
                del stage_final[path]
            stage_changes[new_path] = json_bytes(entry)
            stage_final[new_path] = entry
        prod_changes[new_path] = json_bytes(entry)
        prod_final[new_path] = entry
        promoted.append((platform, entry))
        log(f"  [{platform}] {entry['id']}: {new_path.name}")

    if cache_changed:
        stage_changes[Path("cache/downloads.json")] = json_bytes(dict(sorted(stage_cache.items())))
    return promoted, updated, stage_changes, prod_changes, list(stage_final.items()), list(prod_final.items())


def load_prod_build_catalog(prod_dir: Path):
    module_path = prod_dir / "tools" / "build_catalog.py"
    spec = importlib.util.spec_from_file_location("prod_build_catalog", module_path)
    module = importlib.util.module_from_spec(spec)
    # Loading a validator during a dry run must not create __pycache__.
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def restore_changes(root: Path, originals: dict) -> None:
    for path, data in originals.items():
        target = root / path
        if data is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


def apply_changes(root: Path, changes: dict) -> dict:
    originals = {p: planned_data(root, {}, p) for p in changes}
    try:
        for path, data in changes.items():
            target = root / path
            if data is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
    except BaseException:
        restore_changes(root, originals)
        raise
    return originals


def commit_changes(root: Path, changes: dict, message: str) -> None:
    if not changes:
        return
    ensure_clean(root, str(root))
    originals = apply_changes(root, changes)
    paths = [str(p) for p in changes]
    try:
        git("add", "-A", "--", *paths, cwd=root)
        git("commit", "-m", message, cwd=root)
    except BaseException:
        try:
            git("restore", "--staged", "--", *paths, cwd=root)
        finally:
            restore_changes(root, originals)
        raise


def commit_message(promoted: list[tuple[str, dict]], updated: list[tuple[str, dict, list[str]]]) -> str:
    if not promoted and not updated:
        return "Restore missing catalog assets from staging"

    def count(items, prefix=""):
        return f"{len(items)} {prefix}{'entry' if len(items) == 1 else 'entries'}"

    parts = []
    if promoted:
        parts.append(f"Promote {count(promoted, 'new ')}")
    if updated:
        parts.append(f"{'update' if parts else 'Update'} {count(updated)}")
    title = " and ".join(parts) + " from the test catalog"
    lines = [f"- {entry['name']} ({platform}, id {entry['id']})" for platform, entry in promoted]
    lines += [
        f"- {entry['name']} ({platform}, id {entry['id']}): updated {', '.join(changed)}"
        for platform, entry, changed in updated
    ]
    return title + "\n\n" + "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--test-dir", type=Path, default=ROOT)
    parser.add_argument("--prod-dir", type=Path, default=ROOT.parent / "NeoVitaDB-Catalog")
    parser.add_argument("--dry-run", action="store_true", help="Preview and validate without writing")
    parser.add_argument("--no-sync", action="store_true", help="Skip fetching/fast-forwarding both checkouts")
    parser.add_argument("--push", action="store_true", help="Push staging repairs first, then production")
    args = parser.parse_args()
    test_dir, prod_dir = args.test_dir.resolve(), args.prod_dir.resolve()
    if test_dir == prod_dir:
        raise SystemExit("Staging and production must be different checkouts")
    if not (test_dir / "apps").is_dir():
        raise SystemExit(f"{test_dir} does not look like a staging catalog")
    if not (prod_dir / "tools" / "build_catalog.py").is_file():
        raise SystemExit(f"{prod_dir} does not look like a production catalog")
    if not args.dry_run:
        ensure_clean(prod_dir, "Official catalog")
        if not args.no_sync:
            ensure_clean(test_dir, "Staging catalog")
            sync_repo(test_dir)
            sync_repo(prod_dir)
    elif not args.no_sync:
        log("Dry run uses the current local checkouts without fetching or merging.")

    promoted, updated, stage_changes, prod_changes, stage_entries, prod_entries = plan_promotion(test_dir, prod_dir)
    if not prod_changes:
        log("Nothing new to promote.")
        return

    try:
        import jsonschema  # Required: build_catalog otherwise skips validation.
    except ImportError:
        raise SystemExit("Install jsonschema before promoting: python -m pip install jsonschema")
    validator = load_prod_build_catalog(prod_dir)
    validator.validate(prod_entries)
    if stage_changes:
        validator.validate(stage_entries)
    log(f"Validated {len(promoted)} new and {len(updated)} updated entries; {len(stage_changes)} staging and {len(prod_changes)} production file changes.")
    if args.dry_run:
        return

    if stage_changes:
        commit_changes(test_dir, stage_changes, "Repair catalog IDs and assets before promotion")
        log(f"Committed staging repairs in {test_dir}")
    message = commit_message(promoted, updated)
    try:
        commit_changes(prod_dir, prod_changes, message)
    except BaseException:
        if stage_changes:
            log("Production commit failed; staging repair is already committed and can be reused on retry.")
        raise
    log(f"Committed in {prod_dir}:\n{message}")

    if args.push:
        if stage_changes:
            git("push", cwd=test_dir)
        git("push", cwd=prod_dir)
        log("Pushed.")
    else:
        log("Not pushed - review and push staging repairs (if any), then production.")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        raise SystemExit(f"Git command failed: {' '.join(e.cmd)}\n{e.stderr or e.stdout}")

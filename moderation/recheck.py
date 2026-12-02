#!/usr/bin/env python3
"""Run read-only startup checks against a pinned Rumble catalog and image."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from moderation.assess import run_battle
from moderation.recheck_manifest import ROOT, build_manifest
from scripts.validate_bot import tree_hash


REFERENCE_ROOT = Path("bots/java")
REFERENCE_PATHS = (REFERENCE_ROOT / "Fire", REFERENCE_ROOT / "TrackFire")


def extract_sources(root: Path, commit: str, paths: set[str], target: Path) -> None:
    with tempfile.TemporaryFile() as archive:
        subprocess.run(
            ["git", "--literal-pathspecs", "archive", "--format=tar", commit, "--", *sorted(paths)],
            cwd=root, stdout=archive, stderr=subprocess.PIPE, check=True,
        )
        archive.seek(0)
        with tarfile.open(fileobj=archive) as source:
            members = source.getmembers()
            if any(not (member.isdir() or member.isfile()) for member in members):
                raise ValueError("The pinned source archive contains a link or unsupported file.")
            source.extractall(target, members, filter="data")


def battle_outcome(directory: Path, bot: dict[str, Any], image: str, reference_root: Path) -> str:
    verdict = run_battle(
        directory, bot["name"], bot["version"], image=image, reference_root=reference_root,
    )
    return {
        "clean": "passed",
        "reject": "battle_failed",
        "escalate": "infrastructure_error",
    }[verdict.kind]


def recheck(root: Path, catalog_commit: str, image: str, bot_identity: str | None = None) -> dict[str, Any]:
    manifest = build_manifest(root, catalog_commit, image)
    entries = manifest.pop("bots")
    selected = [
        bot for bot in entries if bot_identity is None or f"{bot['name']} {bot['version']}" == bot_identity
    ]
    if bot_identity is not None and not selected:
        raise ValueError("The requested bot version is not active in the pinned catalog.")
    individuals = {bot["path"]: bot for bot in entries if not bot["teamMembers"]}
    selected_paths = {bot["path"] for bot in selected if not bot["teamMembers"]}
    reference_paths = {path.as_posix() for path in REFERENCE_PATHS}

    reference_outcome = "not_needed"
    outcomes: dict[str, str] = {}
    if selected_paths:
        reference_outcome = "reference_missing"
        if reference_paths <= individuals.keys():
            paths = selected_paths | reference_paths
            with tempfile.TemporaryDirectory(prefix="rumble-recheck-") as workdir:
                work = Path(workdir)
                extract_sources(root, manifest["sourceCommit"], paths, work)
                intact = {
                    path for path in paths
                    if tree_hash(work / path) == individuals[path]["sourceHash"]
                }
                reference_outcome = "source_hash_mismatch"
                if reference_paths <= intact:
                    fire = individuals[REFERENCE_PATHS[0].as_posix()]
                    reference_outcome = battle_outcome(
                        work / fire["path"], fire, image, work / REFERENCE_ROOT,
                    )
                if reference_outcome == "passed":
                    fire_path = REFERENCE_PATHS[0].as_posix()
                    if fire_path in selected_paths:
                        outcomes[fire_path] = reference_outcome
                    for path in sorted((selected_paths & intact) - {fire_path}):
                        outcomes[path] = battle_outcome(
                            work / path, individuals[path], image, work / REFERENCE_ROOT,
                        )
                outcomes.update(dict.fromkeys(selected_paths - intact, "source_hash_mismatch"))

    results = [
        {
            "name": bot["name"],
            "version": bot["version"],
            "platform": bot["platform"],
            "outcome": (
                "team_check_pending" if bot["teamMembers"]
                else outcomes.get(bot["path"], "reference_check_failed")
            ),
        }
        for bot in selected
    ]
    return manifest | {"referenceOutcome": reference_outcome, "results": results}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog-commit", required=True, help="Full Git SHA of the committed catalog")
    parser.add_argument("--image", required=True, help="Rumble client image pinned by digest")
    parser.add_argument("--bot", help="Limit the check to one exact 'name version' identity")
    args = parser.parse_args()
    try:
        report = recheck(ROOT, args.catalog_commit, args.image, args.bot)
    except subprocess.CalledProcessError:
        print("The pinned Git snapshot or catalog file is unavailable.", file=sys.stderr)
        return 1
    except (OSError, ValueError, tarfile.TarError) as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

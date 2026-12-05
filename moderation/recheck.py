#!/usr/bin/env python3
"""Run read-only startup checks against a pinned Rumble catalog and image."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from moderation.assess import SmokeTeam, Verdict, run_battle, run_team_battle
from moderation.recheck_manifest import COMMIT, ROOT, build_manifest
from moderation.startup_diagnostics import image_details
from scripts.validate_bot import tree_hash


REFERENCE_ROOT = Path("bots/java")
REFERENCE_PATHS = ("bots/java/Fire", "bots/java/TrackFire")
TEAM_REFERENCE_PATHS = (*REFERENCE_PATHS, "bots/java/Crazy", "bots/java/Walls")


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


def outcome_of(verdict: Verdict) -> str:
    return {
        "clean": "passed",
        "reject": "battle_failed",
        "escalate": "infrastructure_error",
    }[verdict.kind]


def run_with_retry(battle: Callable[[], Verdict]) -> list[Verdict]:
    first = battle()
    if outcome_of(first) == "battle_failed":
        return [first, battle()]
    return [first]


def check_individuals(
    work: Path, selected_paths: set[str], entries: dict[str, dict[str, Any]],
    intact: set[str], image: str, attempts: dict[str, list[Verdict]],
) -> str:
    if not selected_paths:
        return "not_needed"
    if not set(REFERENCE_PATHS) <= entries.keys():
        return "reference_missing"
    if not set(REFERENCE_PATHS) <= intact:
        return "source_hash_mismatch"

    def run(path: str) -> Verdict:
        bot = entries[path]
        return run_battle(
            work / path, bot["name"], bot["version"], image=image, reference_root=work / REFERENCE_ROOT,
        )

    fire_path = REFERENCE_PATHS[0]
    control = run(fire_path)
    reference = outcome_of(control)
    if reference == "passed":
        if fire_path in selected_paths:
            attempts[fire_path] = [control]
        for path in sorted((selected_paths & intact) - {fire_path}):
            attempts[path] = run_with_retry(lambda: run(path))
    return reference


def reference_team(work: Path, name: str, member_paths: tuple[str, str], entries: dict[str, dict[str, Any]]) -> SmokeTeam:
    directory = work / "controls" / name
    directory.mkdir(parents=True, exist_ok=True)
    roster = [f"{entries[path]['name']} {entries[path]['version']}" for path in member_paths]
    team = {"name": name, "version": "1.0.0", "authors": ["Rumble"], "teamMembers": roster}
    (directory / f"{name}.json").write_text(json.dumps(team), encoding="utf-8")
    return SmokeTeam(directory, team["version"], tuple(work / path for path in member_paths))


def check_teams(
    work: Path, rosters: dict[str, tuple[str, ...]], entries: dict[str, dict[str, Any]],
    intact: set[str], image: str, outcomes: dict[str, str], attempts: dict[str, list[Verdict]],
) -> str:
    ready = {}
    for path, members in rosters.items():
        if path not in intact:
            continue
        if len(members) != 2:
            outcomes[path] = "team_member_unavailable"
            continue
        if not set(members) <= intact:
            outcomes[path] = "source_hash_mismatch"
            continue
        directory = work / path
        try:
            definition = json.loads((directory / f"{directory.name}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            definition = None
        if not isinstance(definition, dict) or definition.get("teamMembers") != entries[path]["teamMembers"]:
            outcomes[path] = "team_roster_mismatch"
            continue
        ready[path] = SmokeTeam(directory, entries[path]["version"], tuple(work / member for member in members))

    if not ready:
        return "not_needed"
    if not set(TEAM_REFERENCE_PATHS) <= entries.keys():
        return "reference_missing"
    if not set(TEAM_REFERENCE_PATHS) <= intact:
        return "source_hash_mismatch"

    fire, track_fire, crazy, walls = TEAM_REFERENCE_PATHS
    first = reference_team(work, "RumbleRecheckControlA", (fire, track_fire), entries)
    second = reference_team(work, "RumbleRecheckControlB", (crazy, walls), entries)
    reference = outcome_of(run_team_battle(first, second, image=image))
    if reference == "passed":
        for path, team in ready.items():
            available = [candidate for candidate in TEAM_REFERENCE_PATHS if candidate not in rosters[path]]
            name = "RumbleRecheckOpponent"
            if team.directory.name == name:
                name = "RumbleRecheckAlternate"
            opponent = reference_team(work, name, (available[0], available[1]), entries)
            attempts[path] = run_with_retry(lambda: run_team_battle(team, opponent, image=image))
    return reference


def recheck(root: Path, catalog_commit: str, image: str, bot_identity: str | None = None) -> dict[str, Any]:
    manifest = build_manifest(root, catalog_commit, image, include_inactive=True)
    entries = manifest.pop("bots")
    selected = [
        bot for bot in entries if bot_identity is None or f"{bot['name']} {bot['version']}" == bot_identity
    ]
    if bot_identity is not None and not selected:
        raise ValueError("The requested bot version is not eligible for rechecking in the pinned catalog.")
    by_path = {bot["path"]: bot for bot in entries}
    individual_identities = {
        f"{bot['name']} {bot['version']}": bot["path"] for bot in entries if not bot["teamMembers"]
    }
    rosters = {
        bot["path"]: tuple(individual_identities[identity] for identity in bot["teamMembers"]
                           if identity in individual_identities)
        for bot in selected if bot["teamMembers"]
    }
    # Catalog teams contain two entries. Missing or extra identities cannot form a trusted roster.
    for path, members in rosters.items():
        if len(members) != len(by_path[path]["teamMembers"]):
            rosters[path] = ()
    selected_paths = {bot["path"] for bot in selected}
    individuals = selected_paths - rosters.keys()
    paths = selected_paths | {member for roster in rosters.values() for member in roster}
    if individuals:
        paths.update(path for path in REFERENCE_PATHS if path in by_path)
    if rosters:
        paths.update(path for path in TEAM_REFERENCE_PATHS if path in by_path)

    with tempfile.TemporaryDirectory(prefix="rumble-recheck-") as workdir:
        work = Path(workdir)
        if paths:
            extract_sources(root, manifest["sourceCommit"], paths, work)
        intact = {path for path in paths if tree_hash(work / path) == by_path[path]["sourceHash"]}
        outcomes = dict.fromkeys(selected_paths - intact, "source_hash_mismatch")
        attempts: dict[str, list[Verdict]] = {}
        reference_outcome = check_individuals(work, individuals, by_path, intact, image, attempts)
        team_reference = check_teams(work, rosters, by_path, intact, image, outcomes, attempts)

    results = []
    for bot in selected:
        path = bot["path"]
        verdicts = attempts.get(path, [])
        history = [outcome_of(verdict) for verdict in verdicts]
        result = {
            "name": bot["name"],
            "version": bot["version"],
            "platform": bot["platform"],
            "sourceHash": bot["sourceHash"],
            "outcome": history[-1] if history else outcomes.get(path, "reference_check_failed"),
            "attempts": history,
        }
        if history == ["battle_failed", "battle_failed"]:
            for attempt in (2, 1):
                if trace := verdicts[attempt - 1].trace:
                    result.update(startupTrace=trace, startupTraceAttempt=attempt)
                    break
        results.append(result)
    return manifest | {
        "referenceOutcome": reference_outcome, "teamReferenceOutcome": team_reference, "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog-commit", required=True, help="Full Git SHA of the committed catalog")
    parser.add_argument("--image", required=True, help="Rumble client image pinned by digest")
    parser.add_argument("--bot", help="Limit the check to one exact 'name version' identity")
    parser.add_argument("--image-details", action="store_true", help="Report versions installed in the selected image")
    parser.add_argument("--client-revision", help="Source revision used to build a runner-local image")
    parser.add_argument("--test-run", action="store_true", help="Mark evidence produced by a controlled test")
    args = parser.parse_args()
    if args.client_revision and not COMMIT.fullmatch(args.client_revision):
        parser.error("--client-revision must be a full Git commit")
    try:
        report = recheck(ROOT, args.catalog_commit, args.image, args.bot)
        if args.image_details:
            report["imageDetails"] = image_details(args.image)
        if args.client_revision:
            report["clientRevision"] = args.client_revision
        if args.test_run:
            report["testRun"] = True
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

"""Verify that catalog rechecks use immutable Git and image inputs."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from moderation.assess import Verdict
from moderation.recheck import recheck
from moderation.recheck_manifest import build_manifest, git
from scripts.validate_bot import tree_hash


IMAGE = "ghcr.io/robocode-dev/rumble-client@sha256:" + "a" * 64


class RecheckManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        git(self.root, "init", "-q")
        for name in ("Alpha", "Bravo", "Fire", "TrackFire", "Pair"):
            directory = self.root / "bots" / "java" / name
            directory.mkdir(parents=True)
            (directory / f"{name}.json").write_text("{}", encoding="utf-8")
        self.source = self.commit("Add bot sources")
        self.entries = [
            self.bot("Pair", "active", ("Alpha 1.0.0", "Bravo 1.0.0")),
            self.bot("Alpha", "active"),
            self.bot("Bravo", "active"),
            self.bot("Retired", "retired"),
            self.bot("Old", "superseded"),
            self.bot("Disqualified", "disqualified"),
            self.bot("Inactive", "inactive"),
        ]

    def commit(self, title: str) -> str:
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", title)
        return git(self.root, "rev-parse", "HEAD").strip()

    def publish(self, entries: list[dict], source: str) -> str:
        catalog = {"schemaVersion": 1, "commit": source, "bots": entries}
        (self.root / "bots" / "index.json").write_text(json.dumps(catalog), encoding="utf-8")
        return self.commit("Publish catalog")

    def bot(self, name: str, status: str, members: tuple[str, ...] = ()) -> dict:
        return {
            "name": name, "version": "1.0.0", "platform": "JVM", "path": f"bots/java/{name}",
            "sourceHash": "sha256:" + "b" * 64, "owner": "example-owner", "status": status,
            "teamMembers": list(members),
        }

    def testRBC042_IntegrationPositive_a_pinned_catalog_keeps_its_active_bots_and_teams(self) -> None:
        old_commit = self.publish(self.entries, self.source)
        manifest = build_manifest(self.root, old_commit, IMAGE)
        new_commit = self.publish([self.bot("Alpha", "active")], self.source)

        self.assertEqual(build_manifest(self.root, old_commit, IMAGE), manifest)
        self.assertEqual(manifest["catalogCommit"], old_commit)
        self.assertEqual(manifest["sourceCommit"], self.source)
        self.assertEqual(manifest["image"], IMAGE)
        self.assertEqual([bot["name"] for bot in manifest["bots"]], ["Alpha", "Bravo", "Pair"])
        self.assertEqual(manifest["bots"][0]["sourceHash"], "sha256:" + "b" * 64)
        self.assertEqual(manifest["bots"][0]["path"], "bots/java/Alpha")
        self.assertEqual(manifest["bots"][2]["teamMembers"], ["Alpha 1.0.0", "Bravo 1.0.0"])
        self.assertEqual(len(build_manifest(self.root, new_commit, IMAGE)["bots"]), 1)

    def testRBC042_IntegrationNegative_mutable_or_unavailable_inputs_are_refused(self) -> None:
        revision = self.publish(self.entries, self.source)
        for catalog_commit, image in (
            ("HEAD", IMAGE), (revision, "ghcr.io/robocode-dev/rumble-client:latest"),
        ):
            with self.subTest(catalog_commit=catalog_commit, image=image):
                with self.assertRaises(ValueError):
                    build_manifest(self.root, catalog_commit, image)
        with self.assertRaises(subprocess.CalledProcessError):
            build_manifest(self.root, "f" * 40, IMAGE)

    def testRBC042_IntegrationNegative_a_missing_source_directory_refuses_the_whole_manifest(self) -> None:
        revision = self.publish([*self.entries, self.bot("Missing", "active")], self.source)
        with self.assertRaisesRegex(ValueError, "missing from the catalog"):
            build_manifest(self.root, revision, IMAGE)

    def checked_catalog(self) -> str:
        entries = self.entries + [self.bot("Fire", "active"), self.bot("TrackFire", "active")]
        for bot in entries:
            if bot["status"] == "active":
                bot["sourceHash"] = tree_hash(self.root / bot["path"])
        return self.publish(entries, self.source)

    def testRBC043_IntegrationPositive_individuals_run_with_the_pinned_image_and_team_status_is_explicit(self) -> None:
        revision = self.checked_catalog()
        (self.root / "bots/java/Alpha/Alpha.json").write_text("changed", encoding="utf-8")
        observed = []

        def fake_battle(directory: Path, name: str, version: str, *, image: str, reference_root: Path) -> Verdict:
            self.assertEqual(image, IMAGE)
            self.assertEqual(version, "1.0.0")
            self.assertEqual((directory / f"{name}.json").read_text(encoding="utf-8"), "{}")
            self.assertEqual((reference_root / "Fire/Fire.json").read_text(encoding="utf-8"), "{}")
            self.assertNotEqual(directory, self.root / "bots/java" / name)
            observed.append(name)
            kinds = {"Alpha": "reject", "Bravo": "escalate"}
            return Verdict(kinds.get(name, "clean"), "Private detail from the container")

        with patch("moderation.recheck.run_battle", side_effect=fake_battle):
            report = recheck(self.root, revision, IMAGE)

        self.assertEqual(observed, ["Fire", "Alpha", "Bravo", "TrackFire"])
        self.assertEqual(report["referenceOutcome"], "passed")
        self.assertEqual({bot["name"]: bot["outcome"] for bot in report["results"]}, {
            "Alpha": "battle_failed", "Bravo": "infrastructure_error", "Fire": "passed",
            "Pair": "team_check_pending", "TrackFire": "passed",
        })
        self.assertNotIn("Private detail", json.dumps(report))

    def testRBC043_IntegrationNegative_a_failed_control_does_not_assign_a_bot_failure(self) -> None:
        revision = self.checked_catalog()
        with patch("moderation.recheck.run_battle", return_value=Verdict("reject", "Control failed")) as battle:
            report = recheck(self.root, revision, IMAGE, "Alpha 1.0.0")
        battle.assert_called_once()
        self.assertEqual(report["referenceOutcome"], "battle_failed")
        self.assertEqual(report["results"][0]["outcome"], "reference_check_failed")

    def testRBC043_IntegrationNegative_a_source_hash_mismatch_never_runs_the_unverified_bot(self) -> None:
        self.checked_catalog()
        self.entries[1]["sourceHash"] = "sha256:" + "f" * 64
        references = [self.bot("Fire", "active"), self.bot("TrackFire", "active")]
        for bot in references:
            bot["sourceHash"] = tree_hash(self.root / bot["path"])
        revision = self.publish(self.entries + references, self.source)
        with patch("moderation.recheck.run_battle", return_value=Verdict("clean", "")) as battle:
            report = recheck(self.root, revision, IMAGE, "Alpha 1.0.0")
        battle.assert_called_once()
        self.assertEqual(battle.call_args.args[1], "Fire")
        self.assertEqual(report["results"][0]["outcome"], "source_hash_mismatch")

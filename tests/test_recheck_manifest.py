"""Verify that catalog rechecks use immutable Git and image inputs."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from moderation.assess import SmokeTeam, Verdict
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
        teams = {"Pair": ["Alpha 1.0.0", "Bravo 1.0.0"], "Twins": ["Fire 1.0.0", "Fire 1.0.0"]}
        for name in ("Alpha", "Bravo", "Fire", "TrackFire", "Crazy", "Walls", *teams):
            directory = self.root / "bots" / "java" / name
            directory.mkdir(parents=True)
            definition = {"teamMembers": teams[name]} if name in teams else {}
            (directory / f"{name}.json").write_text(json.dumps(definition), encoding="utf-8")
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

        self.assertEqual(observed, ["Fire", "Alpha", "Alpha", "Bravo", "TrackFire"])
        self.assertEqual(report["referenceOutcome"], "passed")
        self.assertEqual({bot["name"]: bot["outcome"] for bot in report["results"]}, {
            "Alpha": "battle_failed", "Bravo": "infrastructure_error", "Fire": "passed",
            "Pair": "reference_check_failed", "TrackFire": "passed",
        })
        manifest = build_manifest(self.root, revision, IMAGE)
        self.assertEqual({bot["name"]: bot["sourceHash"] for bot in report["results"]},
                         {bot["name"]: bot["sourceHash"] for bot in manifest["bots"]})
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

    def team_catalog(self, member_version: str = "1.0.0") -> str:
        entries = [
            self.bot(name, "active") for name in ("Fire", "TrackFire", "Crazy", "Walls")
        ] + [self.bot("Twins", "active", (f"Fire {member_version}", f"Fire {member_version}"))]
        for bot in entries:
            bot["sourceHash"] = tree_hash(self.root / bot["path"])
        return self.publish(entries, self.source)

    def testRBC044_IntegrationPositive_twins_keep_both_members_and_face_a_disjoint_team(self) -> None:
        revision = self.team_catalog()
        observed = []

        def fake_team(team: SmokeTeam, opponent: SmokeTeam, *, image: str) -> Verdict:
            self.assertEqual(image, IMAGE)
            self.assertTrue(set(team.members).isdisjoint(opponent.members))
            self.assertEqual(len(team.members), 2)
            self.assertEqual(len(opponent.members), 2)
            if team.directory.name == "Twins":
                self.assertEqual(team.members[0], team.members[1])
                self.assertEqual(team.members[0].name, "Fire")
                self.assertEqual(len(team.mounts("/submitted")), 2)
                definition = json.loads((team.directory / "Twins.json").read_text(encoding="utf-8"))
                self.assertEqual(definition["teamMembers"], ["Fire 1.0.0", "Fire 1.0.0"])
            observed.append(team.directory.name)
            return Verdict("clean", "")

        with patch("moderation.recheck.run_team_battle", side_effect=fake_team):
            report = recheck(self.root, revision, IMAGE, "Twins 1.0.0")

        self.assertEqual(observed, ["RumbleRecheckControlA", "Twins"])
        self.assertEqual(report["referenceOutcome"], "not_needed")
        self.assertEqual(report["teamReferenceOutcome"], "passed")
        self.assertEqual(report["results"][0]["outcome"], "passed")

    def testRBC044_IntegrationNegative_an_unavailable_member_version_never_starts_the_team(self) -> None:
        revision = self.team_catalog(member_version="2.0.0")
        with patch("moderation.recheck.run_team_battle") as battle:
            report = recheck(self.root, revision, IMAGE, "Twins 1.0.0")
        battle.assert_not_called()
        self.assertEqual(report["results"][0]["outcome"], "team_member_unavailable")

    def testRBC044_IntegrationNegative_a_mismatched_member_hash_never_starts_the_team(self) -> None:
        (self.root / "bots/java/Fire/Fire.json").write_text('{"changed": true}', encoding="utf-8")
        revision = self.team_catalog()
        with patch("moderation.recheck.run_team_battle") as battle:
            report = recheck(self.root, revision, IMAGE, "Twins 1.0.0")
        battle.assert_not_called()
        self.assertEqual(report["results"][0]["outcome"], "source_hash_mismatch")

    def testRBC044_IntegrationNegative_a_failed_twinduel_control_blocks_the_team_verdict(self) -> None:
        revision = self.team_catalog()
        with patch("moderation.recheck.run_team_battle", return_value=Verdict("reject", "")) as battle:
            report = recheck(self.root, revision, IMAGE, "Twins 1.0.0")
        battle.assert_called_once()
        self.assertEqual(report["teamReferenceOutcome"], "battle_failed")
        self.assertEqual(report["results"][0]["outcome"], "reference_check_failed")

    def testRBC045_IntegrationPositive_a_failed_individual_battle_is_retried_at_most_once(self) -> None:
        revision = self.checked_catalog()
        for verdicts, expected in (
            (["reject", "reject"], ["battle_failed", "battle_failed"]),
            (["reject", "clean"], ["battle_failed", "passed"]),
            (["clean"], ["passed"]),
        ):
            with self.subTest(verdicts=verdicts):
                with patch("moderation.recheck.run_battle",
                           side_effect=[Verdict(kind, "") for kind in ["clean", *verdicts]]) as battle:
                    report = recheck(self.root, revision, IMAGE, "Alpha 1.0.0")
                result, = report["results"]
                self.assertEqual(result["attempts"], expected)
                self.assertEqual(result["outcome"], expected[-1])
                self.assertEqual(battle.call_count, len(expected) + 1)
                self.assertTrue(all(call == battle.call_args_list[1] for call in battle.call_args_list[1:]))

    def testRBC045_IntegrationNegative_an_infrastructure_error_never_confirms_a_bot_failure(self) -> None:
        revision = self.checked_catalog()
        for verdicts, expected in (
            (["escalate"], ["infrastructure_error"]),
            (["reject", "escalate"], ["battle_failed", "infrastructure_error"]),
        ):
            with self.subTest(verdicts=verdicts):
                with patch("moderation.recheck.run_battle",
                           side_effect=[Verdict(kind, "") for kind in ["clean", *verdicts]]) as battle:
                    report = recheck(self.root, revision, IMAGE, "Alpha 1.0.0")
                result, = report["results"]
                self.assertEqual(result["attempts"], expected)
                self.assertEqual(result["outcome"], "infrastructure_error")
                self.assertEqual(battle.call_count, len(expected) + 1)

    def testRBC052_IntegrationPositive_confirmed_failure_retains_the_latest_available_trace(self) -> None:
        revision = self.checked_catalog()
        first = Verdict("reject", "", ("Alpha.java:42", "IllegalStateException"))
        for retry, expected in (
            (Verdict("reject", ""), (1, first.trace)),
            (Verdict("reject", "", ("Alpha.java:50",)), (2, ("Alpha.java:50",))),
        ):
            with self.subTest(retry=retry):
                with patch("moderation.recheck.run_battle", side_effect=[Verdict("clean", ""), first, retry]):
                    result, = recheck(self.root, revision, IMAGE, "Alpha 1.0.0")["results"]
                self.assertEqual((result["startupTraceAttempt"], result["startupTrace"]), expected)

    def testRBC045_IntegrationPositive_a_team_retry_keeps_the_same_roster_opponent_and_image(self) -> None:
        revision = self.team_catalog()
        with patch("moderation.recheck.run_team_battle",
                   side_effect=[Verdict(kind, "") for kind in ["clean", "reject", "clean"]]) as battle:
            report = recheck(self.root, revision, IMAGE, "Twins 1.0.0")
        result, = report["results"]
        self.assertEqual(result["attempts"], ["battle_failed", "passed"])
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(battle.call_count, 3)
        self.assertEqual(battle.call_args_list[1], battle.call_args_list[2])

    def testRBC046_IntegrationPositive_an_inactive_current_version_can_be_rechecked(self) -> None:
        initial = self.checked_catalog()
        entries = json.loads(git(self.root, "show", f"{initial}:bots/index.json"))["bots"]
        next(entry for entry in entries if entry["name"] == "Alpha").update(
            status="inactive", inactiveReason="startup_failure",
        )
        revision = self.publish(entries, self.source)
        with patch("moderation.recheck.run_battle", return_value=Verdict("clean", "")) as battle:
            data = recheck(self.root, revision, IMAGE, "Alpha 1.0.0")
        self.assertEqual(battle.call_count, 2)
        result, = data["results"]
        self.assertEqual(result["outcome"], "passed")

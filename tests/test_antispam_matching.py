import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from servo_fuzzing.github_sync import fetch_open_repo_signatures, find_upstream_issue
from servo_fuzzing.parser import CrashInfo, is_actionable_crash, is_generic_crash_message
from servo_fuzzing.proposals import PROPOSAL_MANIFEST, file_upstream_issues
from servo_fuzzing.signatures import (
    find_matching_signature_entry,
    match,
    save_signatures,
    sync_draft_signatures,
)


class TestAntiSpamAndMatchingInvariants(unittest.TestCase):
    def test_tier_gate_blocks_opaque_crashes_allows_structured_or_symbolized(self):
        self.assertFalse(is_actionable_crash("Unexpected exit", "unknown", []))
        self.assertFalse(is_actionable_crash("Aborted", "unknown", ["<fill_in_distinctive_frame>"]))
        self.assertTrue(is_actionable_crash("a computed value held as bits is a keyword", "computed_values.rs", []))
        self.assertTrue(is_actionable_crash("SIGSEGV", "unknown", ["LibWeb::Layout::BlockFormattingContext::run"]))

    def test_sync_draft_signatures_skips_opaque_tier3_crashes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sigs_file = tmp / "ladybird-crash.json"
            save_signatures(sigs_file, [])
            c_dir = tmp / "triage" / "new_crashes" / "opaque_1"
            c_dir.mkdir(parents=True)
            (c_dir / "test.html").write_text("<html></html>")
            (c_dir / "signature_draft.json").write_text(json.dumps({
                "id": "unknown-unexpected-exit",
                "message": "Unexpected exit",
                "source_file": "unknown",
                "stack_frames": ["<fill_in_distinctive_frame>"],
                "issue": "https://github.com/tannal/servo-fuzzing/issues/TODO",
            }))
            added = sync_draft_signatures(tmp / "triage", sigs_file)
            self.assertEqual(added, [])

    def test_generic_message_on_stripped_binary_distinguishes_by_line(self):
        self.assertTrue(is_generic_crash_message("called `Option::unwrap()` on a `None` value"))
        self.assertTrue(is_generic_crash_message("assertion `left == right` failed"))
        self.assertFalse(is_generic_crash_message("a computed value held as bits is a keyword"))

        sig_a = {
            "id": "foo-unwrap-100",
            "message": "called `Option::unwrap()` on a `None` value",
            "source_file": "Libraries/LibWeb/Rust/src/foo.rs",
            "line": 100,
            "stack_frames": ["<fill_in_distinctive_frame>"],
            "issue": "https://github.com/tannal/servo-fuzzing/issues/1",
        }
        crash_same = CrashInfo(
            message="called `Option::unwrap()` on a `None` value",
            source_file="Libraries/LibWeb/Rust/src/foo.rs",
            line=100,
            stack_frames=[],
        )
        crash_other = CrashInfo(
            message="called `Option::unwrap()` on a `None` value",
            source_file="Libraries/LibWeb/Rust/src/foo.rs",
            line=250,
            stack_frames=[],
        )
        self.assertEqual(match(crash_same, [sig_a]), "foo-unwrap-100")
        self.assertIsNone(match(crash_other, [sig_a]))
        self.assertIsNotNone(find_matching_signature_entry(crash_same.message, crash_same.source_file, [sig_a], line=100))
        self.assertIsNone(find_matching_signature_entry(crash_other.message, crash_other.source_file, [sig_a], line=250))

    def test_conservative_matching_keeps_distinct_box_variants_separate(self):
        sig_82 = {
            "id": "list-unit-child-planned",
            "message": "a child list planned again placed boxes below a box it keeps: kept BlockContainer None child BlockContainer flags 6 root BlockContainer",
            "source_file": "Libraries/LibWeb/Rust/src/layout/tree_builder/list_unit.rs",
            "line": 924,
            "stack_frames": ["<fill_in_distinctive_frame>"],
            "issue": "https://github.com/tannal/servo-fuzzing/issues/82",
        }
        msg_83 = "a child list planned again placed boxes below a box it keeps: kept BlockContainer None child ListItemBox flags 2 root BlockContainer"
        self.assertIsNone(find_matching_signature_entry(msg_83, sig_82["source_file"], [sig_82], line=924))

    def test_find_upstream_issue_ignores_not_planned_closed_issues(self):
        payload = {
            "total_count": 1,
            "incomplete_results": False,
            "items": [
                {
                    "number": 73,
                    "state": "closed",
                    "state_reason": "not_planned",
                    "title": "[ladybird] computed_values.rs:3185 — a computed value held as bits is a keyword",
                    "body": "Libraries/LibWeb/Rust/src/css/computed_values.rs:3185",
                    "html_url": "https://github.com/tannal/servo-fuzzing/issues/73",
                }
            ],
        }
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value.read.return_value = json.dumps(payload).encode("utf-8")
        with patch("urllib.request.urlopen", return_value=mock_resp):
            res = find_upstream_issue(
                "a computed value held as bits is a keyword",
                "Libraries/LibWeb/Rust/src/css/computed_values.rs",
                repo="tannal/servo-fuzzing",
            )
        self.assertIsNone(res)

        payload["items"][0]["state_reason"] = "completed"
        mock_resp.__enter__.return_value.read.return_value = json.dumps(payload).encode("utf-8")
        with patch("urllib.request.urlopen", return_value=mock_resp):
            res = find_upstream_issue(
                "a computed value held as bits is a keyword",
                "Libraries/LibWeb/Rust/src/css/computed_values.rs",
                repo="tannal/servo-fuzzing",
            )
        self.assertIsNotNone(res)
        self.assertEqual(res["state"], "closed")

    def test_fetch_open_repo_signatures_parses_compact_titles(self):
        items = [
            {
                "number": 79,
                "state": "open",
                "title": "[ladybird] computed_values.rs:3185 — a computed value held as bits is a keyword",
                "body": "minimal body without panic header",
                "html_url": "https://github.com/tannal/servo-fuzzing/issues/79",
            }
        ]
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value.read.return_value = json.dumps(items).encode("utf-8")
        with patch("urllib.request.urlopen", return_value=mock_resp):
            sigs = fetch_open_repo_signatures("tannal/servo-fuzzing", label="engine:ladybird")
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0]["source_file"], "computed_values.rs")
        self.assertEqual(sigs[0]["line"], 3185)
        self.assertEqual(sigs[0]["issue"], "https://github.com/tannal/servo-fuzzing/issues/79")

    def test_file_upstream_issues_enforces_max_issues_cap_and_skips_opaque(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            props_dir = Path(tmpdir) / "proposals"
            cases = [
                ("01-opaque", "Unexpected exit", "unknown"),
                ("02-first", "first panic", "a.rs"),
                ("03-second", "second panic", "b.rs"),
                ("04-third", "third panic", "c.rs"),
            ]
            for cid, msg, src in cases:
                d = props_dir / cid
                d.mkdir(parents=True)
                (d / "issue.md").write_text(f"### Title: `[ladybird] {src} — {msg}`\n\nbody\n")
                (d / PROPOSAL_MANIFEST).write_text(json.dumps({
                    "id": cid,
                    "status": "new",
                    "signature": {
                        "id": cid,
                        "message": msg,
                        "source_file": src,
                        "stack_frames": [],
                        "issue": "TODO",
                    },
                }))

            filed = []

            def fake_create(repo, title, body, labels, token):
                num = 100 + len(filed)
                filed.append(title)
                return f"https://github.com/{repo}/issues/{num}"

            records = file_upstream_issues(
                proposals_dir=props_dir,
                repo="tannal/servo-fuzzing",
                token="fake",
                find_existing=lambda m, s: None,
                create_issue=fake_create,
                max_issues=2,
            )
            by_id = {r["id"]: r["action"] for r in records}
            self.assertEqual(by_id["01-opaque"], "skipped_opaque")
            self.assertEqual(by_id["02-first"], "filed")
            self.assertEqual(by_id["03-second"], "filed")
            self.assertEqual(by_id["04-third"], "deferred_by_cap")
            self.assertEqual(len(filed), 2)

    def test_ladybird_artifact_selection_matches_host_ubuntu_and_dbgsym(self):
        from servo_fuzzing.nightly import (
            select_ladybird_dbgsym_artifact,
            select_ladybird_github_artifact,
        )

        artifacts = [
            {"id": 1, "name": "ladybird_0.1.0-1~ubuntu24.04_amd64.deb", "expired": False},
            {"id": 2, "name": "ladybird-dbgsym_0.1.0-1~ubuntu24.04_amd64.deb", "expired": False},
            {"id": 3, "name": "ladybird_0.1.0-1~ubuntu26.04_amd64.deb", "expired": False},
            {"id": 4, "name": "ladybird-dbgsym_0.1.0-1~ubuntu26.04_amd64.deb", "expired": False},
        ]
        picked_26 = select_ladybird_github_artifact(
            artifacts, os_override="linux", arch_override="x86_64", ubuntu_version="26.04"
        )
        self.assertEqual(picked_26["name"], "ladybird_0.1.0-1~ubuntu26.04_amd64.deb")
        dbg_26 = select_ladybird_dbgsym_artifact(artifacts, picked_26)
        self.assertIsNotNone(dbg_26)
        self.assertEqual(dbg_26["name"], "ladybird-dbgsym_0.1.0-1~ubuntu26.04_amd64.deb")

        picked_24 = select_ladybird_github_artifact(
            artifacts, os_override="linux", arch_override="x86_64", ubuntu_version="24.04"
        )
        self.assertEqual(picked_24["name"], "ladybird_0.1.0-1~ubuntu24.04_amd64.deb")
        dbg_24 = select_ladybird_dbgsym_artifact(artifacts, picked_24)
        self.assertEqual(dbg_24["name"], "ladybird-dbgsym_0.1.0-1~ubuntu24.04_amd64.deb")

    def test_ladybird_releases_selects_ubuntu_deb_and_derives_public_dbgsym(self):
        from servo_fuzzing.nightly import derive_ladybird_apt_dbgsym_url, select_ladybird_download

        release = {
            "version": "2026.53.1",
            "downloads": [
                {
                    "platform": "Linux",
                    "architecture": "x86_64",
                    "name": "ladybird-2026.53.1-Linux-x86_64.AppImage",
                    "url": "https://download.ladybird.org/linux/2026.53.1/ladybird-2026.53.1-Linux-x86_64.AppImage",
                },
                {
                    "platform": "Linux",
                    "architecture": "amd64",
                    "name": "ladybird_2026.53.1-1~ubuntu26.04_amd64.deb",
                    "url": "https://apt.ladybird.org/pool/main/l/ladybird/ladybird_2026.53.1-1~ubuntu26.04_amd64.deb",
                },
            ],
        }
        picked = select_ladybird_download(
            release, os_override="linux", arch_override="x86_64", prefer_deb=True, ubuntu_version="26.04"
        )
        self.assertEqual(picked["name"], "ladybird_2026.53.1-1~ubuntu26.04_amd64.deb")
        self.assertEqual(
            derive_ladybird_apt_dbgsym_url(picked["url"]),
            "https://apt.ladybird.org/pool/debug/l/ladybird/ladybird-dbgsym_2026.53.1-1~ubuntu26.04_amd64.deb",
        )
        picked_app = select_ladybird_download(
            release, os_override="linux", arch_override="x86_64", prefer_deb=False, ubuntu_version="26.04"
        )
        self.assertEqual(picked_app["name"], "ladybird-2026.53.1-Linux-x86_64.AppImage")


if __name__ == "__main__":
    unittest.main()

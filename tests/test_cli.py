"""Tests for the simplified 6-command CLI."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from servo_fuzzing.cli import main as cli_main


class TestCLI(unittest.TestCase):
    def test_sync_validate_only_valid(self):
        sig_file = Path("signatures/rust-panic.json")
        code = cli_main(["sync", "--validate-only", "--signatures", str(sig_file)])
        self.assertEqual(code, 0)

    def test_sync_validate_only_invalid(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            f.write("invalid json")
            bad_path = Path(f.name)
        try:
            code = cli_main(["sync", "--validate-only", "--signatures", str(bad_path)])
            self.assertEqual(code, 1)
        finally:
            bad_path.unlink(missing_ok=True)

    def test_run_dry_run(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".sh", delete=False) as f:
            f.write("#!/bin/sh\nexit 0\n")
            fake_bin = Path(f.name)
            fake_bin.chmod(0o755)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                (Path(tmpdir) / "case.html").write_text("<p>")
                code = cli_main([
                    "run",
                    "--binary", str(fake_bin),
                    "--config", "configs/default.json",
                    "--signatures", "signatures/rust-panic.json",
                    "--testcases", tmpdir,
                    "--output", str(Path(tmpdir) / "out"),
                    "--dry-run",
                ])
            self.assertEqual(code, 0)
        finally:
            fake_bin.unlink(missing_ok=True)

    def test_bundle_pack(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            src = Path(tmp_dir) / "src"
            src.mkdir()
            (src / "test.html").write_text("<p>Hello</p>", encoding="utf-8")
            tar_path = Path(tmp_dir) / "bundle.tar.gz"

            code = cli_main([
                "bundle",
                "--source", str(src),
                "--output", str(tar_path),
            ])
            self.assertEqual(code, 0)
            self.assertTrue(tar_path.exists())

    def test_fuzz_status(self):
        code = cli_main(["fuzz", "--status"])
        self.assertEqual(code, 0)

    def test_nightly_print_target(self):
        code = cli_main(["nightly", "--print-target", "--os", "linux", "--arch", "x86_64"])
        self.assertEqual(code, 0)

    def test_triage_requires_input(self):
        code = cli_main(["triage"])
        self.assertEqual(code, 1)

    def test_triage_from_triage_dir(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            sig_file = tmp / "rust-panic.json"
            sig_file.write_text('{"schema_version": 1, "signatures": []}', encoding="utf-8")

            triage = tmp / "triage"
            c1 = triage / "new_crashes" / "crash1"
            c1.mkdir(parents=True)
            (c1 / "test.html").write_text("<p>crash</p>")
            (c1 / "signature_draft.json").write_text(json.dumps({
                "id": "foo-sig",
                "message": "panic foo",
                "source_file": "components/foo.rs",
            }))

            code = cli_main([
                "triage",
                "--from-triage", str(triage),
                "--signatures", str(sig_file),
                "--no-reduce",
            ])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(sig_file.read_text(encoding="utf-8"))["signatures"], [])
            drafts = json.loads((triage / "draft-signatures.json").read_text(encoding="utf-8"))
            self.assertEqual([d["id"] for d in drafts["signatures"]], ["foo-sig"])

    def test_triage_from_proposals_file_issues(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            proposals = tmp / "proposals"
            proposals.mkdir()
            with patch("servo_fuzzing.cli.file_upstream_issues", return_value=[]) as mock_file:
                code = cli_main([
                    "triage",
                    "--from-proposals", str(proposals),
                    "--file-issues",
                    "--repo", "tannal/servo-fuzzing",
                    "--dry-run",
                ])
            self.assertEqual(code, 0)
            mock_file.assert_called_once()
            self.assertTrue(mock_file.call_args.kwargs["dry_run"])
            self.assertEqual(mock_file.call_args.kwargs["repo"], "tannal/servo-fuzzing")


if __name__ == "__main__":
    unittest.main()

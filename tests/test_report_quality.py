import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from servo_fuzzing.evidence import trimmed_backtrace
from servo_fuzzing.executor import TestResult, TestStatus
from servo_fuzzing.parser import CrashInfo
from servo_fuzzing.reducer import _reduce_intraline, minimize_pref_args


class TestReportQualityV2(unittest.TestCase):
    def test_intraline_reducer_shrinks_css_attrs_base64_and_try_catch(self):
        bloated = (
            "<style>\n"
            "div { color: red; margin: 1px; display: inline-table; padding: 2px; border: 1px solid; opacity: 0.5 }\n"
            "</style>\n"
            '<iframe id="x1" border="1" class="c1" muted="muted" '
            'src="data:image/gif;base64,R0lGODlhIAAgAPIBAGbMzP///wAAADOZZpn/zAAAAAAAAAAAACH5BAAAAAAALAAAAAAgACAAAA==" '
            'title="AAAAAAAAAAAAAAAAAAAAAAAAAAAA" role="definition"></iframe>\n'
            "<script>\n"
            "try { /* noisy */ document.body.offsetWidth; } catch(e) { }\n"
            "</script>\n"
        )
        saved = []

        def crashes(text: str) -> bool:
            return "display: inline-table" in text and "<iframe" in text and "offsetWidth" in text

        reduced = _reduce_intraline(
            bloated,
            test_text=crashes,
            save_text=saved.append,
            budget_expired=lambda: False,
        )
        self.assertLess(len(reduced), len(bloated) // 2)
        self.assertIn("display: inline-table", reduced)
        self.assertNotIn("margin: 1px", reduced)
        self.assertNotIn("muted=", reduced)
        self.assertNotIn("R0lGODlhIAAg", reduced)
        self.assertNotIn("try {", reduced)
        self.assertNotIn("/* noisy */", reduced)

    def test_minimize_pref_args_drops_unrelated_prefs(self):
        args = [
            "-xfz",
            "--temporary-storage",
            "--pref=network_connection_timeout=1",
            "--pref=dom_adoptedstylesheet_enabled=true",
            "--pref=dom_web_animations_enabled=true",
            "--pref=dom_servoparser_async_html_tokenizer_enabled=true",
            "--pref=dom_webrtc_enabled=true",
        ]

        def fake_run(binary, testcase, servo_args, timeout, engine="servo"):
            if "--pref=dom_servoparser_async_html_tokenizer_enabled=true" in servo_args:
                return TestResult(
                    testcase=testcase,
                    status=TestStatus.NEW_CRASH,
                    crash_info=CrashInfo(message="SendError", source_file="async_html.rs"),
                )
            return TestResult(testcase=testcase, status=TestStatus.PASS)

        with tempfile.TemporaryDirectory() as tmp:
            tc = Path(tmp) / "repro.html"
            tc.write_text("<iframe></iframe>")
            with patch("servo_fuzzing.reducer.run_single_test", side_effect=fake_run):
                minimal = minimize_pref_args("servoshell", tc, None, args)
        self.assertEqual(
            minimal,
            [
                "-xfz",
                "--temporary-storage",
                "--pref=network_connection_timeout=1",
                "--pref=dom_servoparser_async_html_tokenizer_enabled=true",
            ],
        )

    def test_trimmed_backtrace_strips_ladybird_rustpanic_spam_and_keeps_header(self):
        raw = """FIXME: noise
thread '<unnamed>' (3104) panicked at Libraries/LibWeb/Rust/src/css/computed_values.rs:3185:18:
a computed value held as bits is a keyword
stack backtrace:
   0:     0x5599a8baa9a1 - std[5167731717db2e51]::backtrace_rs::backtrace::libunwind::trace
                               at /rustc/88d9e12ae178fab0fb5cc050a94da85685d449ea/library/std/src/backtrace.rs:117:9
   1:     0x5599a8baa9a1 - std[5167731717db2e51]::sys::backtrace::_print_fmt
                               at /rustc/88d9e12ae178fab0fb5cc050a94da85685d449ea/library/std/src/sys/backtrace.rs:74:9
  11:     0x5599a8f3ded1 - call<(&std::panic::PanicHookInfo), (dyn Fn), alloc::alloc::Global>
                               at /rustc/88d9e12ae178fab0fb5cc050a94da85685d449ea/library/alloc/src/boxed.rs:2333:9
  12:     0x5599a8f3ded1 - {closure#0}
                               at /__w/ladybird/ladybird/Libraries/LibCompositing/Rust/src/../../../RustPanic.rs:65:13
  32:     0x5599a9111111 - libweb_rust::css::computed_values::drive_property_computation
                               at /__w/ladybird/ladybird/Libraries/LibWeb/Rust/src/css/computed_values.rs:3185:18
  33:     0x5599a9222222 - libweb_rust::css::style::recalc_style
                               at /__w/ladybird/ladybird/Libraries/LibWeb/Rust/src/css/style.rs:100:5
"""
        bt = trimmed_backtrace(raw, max_frames=20)
        self.assertIn("computed_values.rs:3185:18", bt)
        self.assertIn("a computed value held as bits is a keyword", bt)
        self.assertIn("drive_property_computation", bt)
        self.assertIn("recalc_style", bt)
        self.assertNotIn("RustPanic.rs", bt)
        self.assertNotIn("backtrace_rs", bt)
        self.assertNotIn("PanicHookInfo", bt)


if __name__ == "__main__":
    unittest.main()

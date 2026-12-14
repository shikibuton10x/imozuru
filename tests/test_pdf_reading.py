"""PDF の原文・引用・取得記録と、検索用の読み順版の境界を調べる。"""

import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/imozuru/scripts"))
import fetch
import ingest
import pdf_reading


class ReadingTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.topic = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.src = self.topic / "sources"
        self.input = self.topic / "example.pdf"
        self.input.write_bytes(b"%PDF-1.7 fake")
        self.view = self.topic / "derived/paper.v2.reading.md"
        self.txt = self.src / "paper.v2.txt"
        self.log = self.topic / "fetch-log.jsonl"
        self.layout = "Left column.        Other column.\n" * 100 + "\fActual second page.\n\f"
        self.flow = "Left column.\n" * 100 + "Other column.\n" * 100 + "\fActual second page.\n\f"
        self.stdout = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stderr = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        stack.enter_context(patch.object(fetch, "missing", return_value=[]))
        stack.enter_context(patch.object(fetch, "is_poppler_pdftotext", return_value=True))
        self.tool = stack.enter_context(patch.object(fetch, "run_tool", side_effect=self.extract))

    def extract(self, cmd, **kwargs):
        self.assertEqual(cmd[0], "pdftotext")
        text = self.layout if "-layout" in cmd else self.flow
        if text is None:
            return None
        Path(cmd[-1]).write_bytes(text.encode())
        return subprocess.CompletedProcess(cmd, 0)

    def ingest(self):
        return ingest.ingest_file(self.input, self.src, name="paper.v2")

    def test_fetch_keeps_layout_and_quote_numbers(self):
        args = ["fetch.py", str(self.src), "paper.v2", "https://example.test/paper"]
        with patch.object(sys, "argv", args), patch.object(fetch, "resolve", return_value=["93.184.215.14"]), \
                patch.object(fetch, "download", return_value=(self.input.read_bytes(), "application/pdf")):
            self.assertEqual(fetch.main(), 0)
        self.assertEqual(len(self.stdout.getvalue().splitlines()), 1)
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertEqual([call.args[0][:-2] for call in self.tool.call_args_list],
                         [["pdftotext", "-layout", "-enc", "UTF-8"], ["pdftotext", "-enc", "UTF-8"]])
        self.assertEqual(self.txt.read_bytes(), self.layout.encode())
        self.assertEqual(sorted(p.name for p in self.src.iterdir()),
                         ["paper.v2.pages.json", "paper.v2.pdf", "paper.v2.txt"])
        record = json.loads(self.log.read_bytes())
        self.assertEqual(record["file"], self.txt.name)
        self.assertEqual(record["sha256"], hashlib.sha256(self.layout.encode()).hexdigest())
        self.assertEqual(record["pdf_state"], "page_index_available")
        view = self.view.read_text(encoding="utf-8")
        self.assertIn("<!-- imozuru paper.v2.txt L1-L100 -->\n\nLeft column.\nLeft column.", view)
        self.assertIn("<!-- p. 2 -->\n<!-- imozuru paper.v2.txt L101-L101 -->\n\nActual second page.", view)
        quote = dict(file=self.txt.name, line=101, text="Actual second page.")
        self.assertTrue(fetch._core.verify_quote_file(self.src, quote).ok)
        quote["file"] = "../derived/" + self.view.name
        self.assertFalse(fetch._core.verify_quote_file(self.src, quote).ok)

    def test_ingest_then_rebuild_is_offline_and_idempotent(self):
        self.assertEqual(self.ingest(), 0)
        original = self.view.read_bytes()
        self.view.unlink()
        snapshot = fetch._core.sources_snapshot_tuple(self.src), self.log.read_bytes()
        self.tool.reset_mock()
        with patch.object(fetch, "download", side_effect=AssertionError("network")):
            self.assertEqual(pdf_reading.main([str(self.topic)]), 0)
            self.assertEqual(pdf_reading.main([str(self.topic)]), 0)
        self.tool.assert_called_once()
        self.assertIn("CACHED", self.stdout.getvalue())
        self.assertEqual(self.view.read_bytes(), original)
        self.assertEqual(snapshot, (fetch._core.sources_snapshot_tuple(self.src), self.log.read_bytes()))

    def test_failed_refetch_preserves_view_then_changed_pdf_invalidates_it(self):
        self.assertEqual(self.ingest(), 0)
        original = self.view.read_bytes()
        self.input.write_bytes(b"broken")
        self.assertEqual(self.ingest(), 1)
        self.assertEqual(self.view.read_bytes(), original)
        self.input.write_bytes(b"%PDF-1.7 new")
        self.flow = None
        self.assertEqual(self.ingest(), 0)
        self.assertFalse(self.view.exists())
        self.assertIn("読み順", self.stderr.getvalue())
        self.assertEqual(self.txt.read_bytes(), self.layout.encode())

    def test_page_mismatch_or_empty_page_does_not_publish(self):
        for self.flow in ("One page only.\f", "First page.\f\f", ""):
            with self.subTest(flow=self.flow):
                self.assertEqual(self.ingest(), 0)
                self.assertFalse(self.view.exists())
                self.assertEqual(self.txt.read_bytes(), self.layout.encode())

    def test_reextract_only_when_pdf_or_layout_changes(self):
        self.assertEqual(self.ingest(), 0)
        original = self.view.read_bytes()
        self.tool.reset_mock()
        self.assertEqual(self.ingest(), 0)
        self.tool.assert_called_once()  # 引用用の抽出だけ
        self.assertEqual(self.view.read_bytes(), original)
        self.layout = self.layout.replace("Actual", "Changed")
        self.flow = self.flow.replace("Actual", "Changed")
        self.assertEqual(self.ingest(), 0)
        self.assertIn(b"Changed second page.", self.view.read_bytes())
        self.assertNotIn(b"Actual second page.", self.view.read_bytes())

    def test_file_created_while_extracting_is_preserved(self):
        def race(cmd, **kwargs):
            if "-layout" not in cmd:
                self.view.parent.mkdir()
                self.view.write_bytes(b"manual")
            return self.extract(cmd, **kwargs)

        self.tool.side_effect = race
        self.assertEqual(self.ingest(), 0)
        self.assertEqual(self.view.read_bytes(), b"manual")
        self.assertIn("同名", self.stderr.getvalue())

    def test_reading_write_error_keeps_verified_source_and_log(self):
        with patch.object(fetch._core, "atomic_write_bytes", side_effect=OSError("disk full")):
            self.assertEqual(self.ingest(), 0)
        self.assertEqual(json.loads(self.log.read_bytes())["status"], "OK")
        self.assertEqual(self.txt.read_bytes(), self.layout.encode())
        self.assertFalse(self.view.exists())
        self.assertIn("disk full", self.stderr.getvalue())

    def test_blank_page_does_not_shift_following_page(self):
        self.layout = self.layout.replace("\fActual", "\f\fActual")
        self.flow = self.flow.replace("\fActual", "\f\fActual")
        self.assertEqual(self.ingest(), 0)
        self.assertIn("<!-- p. 3 -->\n<!-- imozuru paper.v2.txt L101-L101 -->",
                      self.view.read_text(encoding="utf-8"))

    def test_no_page_index_does_not_attempt_a_second_extraction(self):
        self.layout = self.layout.replace("\f", "")
        self.assertEqual(self.ingest(), 0)
        self.tool.assert_called_once()
        self.assertFalse(self.view.exists())

    def test_skip_if_index_or_txt_was_changed(self):
        self.assertEqual(self.ingest(), 0)
        self.view.unlink()
        self.tool.reset_mock()
        sidecar = self.txt.with_suffix(".pages.json")
        index = json.loads(sidecar.read_bytes())
        index["pages"][0]["end_line"] -= 1
        sidecar.write_bytes(json.dumps(index).encode())
        self.assertEqual(pdf_reading.main([str(self.topic)]), 1)
        self.assertIn("ページ索引", self.stderr.getvalue())
        self.txt.write_bytes(b"different")
        self.assertEqual(pdf_reading.main([str(self.topic)]), 1)
        self.assertIn("ハッシュ", self.stderr.getvalue())
        self.tool.assert_not_called()
        self.assertFalse(self.view.exists())

    def test_preserve_manual_changes(self):
        self.assertEqual(self.ingest(), 0)
        self.input.write_bytes(b"%PDF-1.7 replacement")
        for manual in (self.view.read_bytes() + b"my notes", b"unrelated file"):
            self.view.write_bytes(manual)
            self.assertEqual(self.ingest(), 0)
            self.assertEqual(self.view.read_bytes(), manual)

    def test_do_not_write_through_symlinks(self):
        self.src.mkdir()
        try:
            self.view.parent.symlink_to(self.src, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        self.assertEqual(self.ingest(), 0)
        self.assertFalse((self.src / self.view.name).exists())
        self.view.parent.unlink()
        self.view.parent.mkdir()
        self.view.symlink_to(self.input)
        self.assertEqual(self.ingest(), 0)
        self.assertTrue(self.view.is_symlink())
        self.assertEqual(self.input.read_bytes(), b"%PDF-1.7 fake")

    def test_non_topic_destination_is_untouched(self):
        self.src = self.topic / "standalone"
        self.assertEqual(self.ingest(), 0)
        self.tool.assert_called_once()
        self.assertFalse(self.view.parent.exists())

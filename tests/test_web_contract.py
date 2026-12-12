"""Slice C web contract tests: files exist, no external resources,
scoring constants and kill/reroute hooks present (see CONTRACT.md)."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
FILES = {
    "index": WEB / "index.html",
    "css": WEB / "smartroute.css",
    "js": WEB / "smartroute.js",
}


def read(name):
    return FILES[name].read_text(encoding="utf-8")


class TestWebFilesExist(unittest.TestCase):
    def test_files_exist_and_nonempty(self):
        for name, path in FILES.items():
            with self.subTest(file=name):
                self.assertTrue(path.is_file(), f"missing {path}")
                self.assertGreater(path.stat().st_size, 200)

    def test_index_references_local_assets(self):
        html = read("index")
        self.assertIn("smartroute.css", html)
        self.assertIn("smartroute.js", html)
        self.assertIn("<canvas", html)


class TestNoExternalResources(unittest.TestCase):
    def test_no_external_urls(self):
        for name in FILES:
            with self.subTest(file=name):
                text = read(name)
                self.assertNotIn("http://", text)
                self.assertNotIn("https://", text)
                self.assertNotRegex(text, r'(?:src|href)\s*=\s*["\']//')
                self.assertNotIn("@import", text)
                self.assertNotRegex(text, r"url\(\s*['\"]?https?:")


class TestScoringAndRouting(unittest.TestCase):
    def test_scoring_constants(self):
        js = read("js")
        # cost = latency + 2*queue + 400*loss + 0.5*jitter
        self.assertRegex(js, r"2(?:\.0)?\s*\*\s*queue")
        self.assertRegex(js, r"400\s*\*\s*loss")
        self.assertRegex(js, r"0\.5\s*\*\s*jitter")
        self.assertRegex(js, r"latency\s*\+")
        self.assertIn("Infinity", js)  # down link cost

    def test_ewma_and_dijkstra(self):
        js = read("js")
        self.assertRegex(js, r"0\.3")  # EWMA alpha
        self.assertIn("ewma", js.lower())
        self.assertIn("dijkstra", js.lower())

    def test_static_baseline_cadence(self):
        js = read("js")
        self.assertRegex(js, r">=\s*30|every 30")
        self.assertIn("static", js)


class TestHooksAndHonesty(unittest.TestCase):
    def test_verification_hooks(self):
        js = read("js")
        self.assertIn("window.__smartroute", js)
        self.assertIn("killLink", js)
        self.assertRegex(js, r"state\s*:")

    def test_kill_controls(self):
        html = read("index")
        js = read("js")
        self.assertIn("Kill busiest link", html)
        self.assertIn("Reset", html)
        self.assertIn("addEventListener", js)  # click-a-link + buttons

    def test_honest_label(self):
        self.assertIn("Simulation — not a real network stack", read("index"))

    def test_loading_and_accessibility(self):
        html = read("index")
        js = read("js")
        css = read("css")
        self.assertIn("Loading", html)
        self.assertIn("aria-pressed", html)
        self.assertIn("tabindex", html)
        self.assertIn("prefers-reduced-motion", js + css)
        self.assertIn("keydown", js)


if __name__ == "__main__":
    unittest.main()

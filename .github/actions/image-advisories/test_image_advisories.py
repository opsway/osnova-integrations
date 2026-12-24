"""python3 -m unittest discover -s .github/actions/image-advisories"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import image_advisories as a

DIGEST = "@sha256:" + "0" * 64


class Covers(unittest.TestCase):
    def test_the_forms_projects_write_a_range_in(self):
        for affected, patched, pinned, flawed in [
            (">= 4.0.0, <= 4.20.2", "4.20.3", "4.19.5", True),
            (">= 4.0.0, <= 4.20.2", "4.20.3", "4.20.3", False),
            (">= 4.20.0, <= 4.20.2", "4.20.3", "4.19.5", False),
            ("4.0.0 - 4.19.4", "4.19.5", "4.19.5", False),
            ("<=2.71.19 , 3.0.0 - 3.4.10", "3.4.11", "4.19.5", False),
            ("< v2.11.5", "v.2.11.5", "2.11.4", True),
            ("2.10.2", "v2.11.0", "2.10.2", True),
            # Fixed in its own release line, though a later line's range holds it.
            ("<2.71.6, <2.70.8", "2.71.6, 2.70.8", "2.70.9", False),
            # A range in words.
            ("v2.4.0 and later", "v2.11.3", "2.11.2", True),
            ("v2.4.0 and later", "v2.11.3", "2.11.7", False),
            # No fix yet.
            (">= 4.0.0, <= 4.17.3", "", "4.17.3", True),
            ("3.0.0 - 3.4.15", None, "4.19.5", False),
        ]:
            with self.subTest(affected=affected, pinned=pinned):
                self.assertIs(a.covers(a.number(pinned), affected, patched), flawed)


class OsvFlaw(unittest.TestCase):
    def vuln(self, *fixed):
        return {"id": "BIT-x-1", "aliases": ["CVE-1"], "summary": "s", "database_specific": {"severity": "High"},
                "affected": [{"ranges": [{"events": [{"introduced": "0"}, *({"fixed": f} for f in fixed)]}]}]}

    def test_the_fix_is_the_release_line_s(self):
        flaw = a.osv_flaw(self.vuln("3.12.16", "3.13.18", "3.14.9"), (3, 13, 16), 2)
        self.assertEqual((flaw["id"], flaw["severity"], flaw["fixed"]), ("CVE-1", "high", (3, 13, 18)))

    def test_no_fix_in_the_release_line_is_no_flaw_to_act_on(self):
        self.assertIsNone(a.osv_flaw(self.vuln("3.16.0"), (3, 13, 16), 2))


class Issues(unittest.TestCase):
    def wanted(self, text, flaws):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "compose.yaml"
            file.write_text(text)
            with mock.patch.object(a, "from_github", return_value=flaws):
                return a.wanted([str(file)])

    def flaw(self, severity):
        return {"id": "GHSA-1", "severity": severity, "url": "u", "summary": "s", "fixed": (4, 23, 2)}

    def test_two_images_of_one_product_share_an_issue(self):
        text = f"image: ghcr.io/zitadel/zitadel:v4.19.5{DIGEST}\nimage: ghcr.io/zitadel/zitadel-login:v4.19.5{DIGEST}\n"
        issues = self.wanted(text, [self.flaw("critical"), self.flaw("medium")])
        self.assertEqual(len(issues), 1)
        self.assertIn("4.23.2", next(iter(issues)))

    def test_a_medium_flaw_opens_none(self):
        self.assertEqual(self.wanted(f"image: caddy:2.11.7-alpine{DIGEST}\n", [self.flaw("medium")]), {})

    def test_an_image_without_a_source_fails(self):
        with self.assertRaises(ValueError):
            self.wanted(f"FROM debian:trixie{DIGEST}\n", [])

    def test_a_file_that_pins_nothing_fails(self):
        with self.assertRaises(ValueError):
            self.wanted("services: {}\n", [])


class Main(unittest.TestCase):
    def main(self, want, have):
        calls = []
        with (mock.patch.object(a, "wanted", **want), mock.patch.object(a, "opened", return_value=have),
              mock.patch.object(a, "open_issue", side_effect=lambda t, b: calls.append(("open", t))),
              mock.patch.object(a, "run", side_effect=lambda *c: calls.append(c[1:4]) or ""),
              mock.patch.dict(os.environ, GITHUB_SERVER_URL="s", GITHUB_REPOSITORY="r", GITHUB_RUN_ID="1")):
            try:
                a.main([])
            except OSError:
                calls.append("raised")
        return calls

    def test_an_issue_that_stands_is_left(self):
        self.assertEqual(self.main({"return_value": {"t": "b"}}, {7: ("t", "b")}), [])

    def test_new_advisories_close_the_issue_and_open_another(self):
        self.assertEqual(self.main({"return_value": {"t": "new"}}, {7: ("t", "old")}),
                         [("issue", "close", "7"), ("open", "t")])

    def test_a_failed_run_says_so_once_and_closes_nothing(self):
        failing = {"side_effect": OSError}
        self.assertEqual(self.main(failing, {7: ("t", "b")}), [("open", a.FAILED), "raised"])
        self.assertEqual(self.main(failing, {8: (a.FAILED, "b")}), ["raised"])


if __name__ == "__main__":
    unittest.main()

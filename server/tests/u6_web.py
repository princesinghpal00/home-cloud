"""U6 tests: static checks of the page (web\\index.html, web\\hub.js, web\\hub.css).

No browser here, so these check the rules the spec sets for the page: no external assets, server text only via
textContent (no HTML parsing APIs), every POST through the helper that sends X-HUB: 1, every element the script looks
up exists in the page, every tab has its section, the H11 progress bars are present, phone-width CSS, UTF-8 files."""
from __future__ import annotations

import re
import unittest

import u6_support as S

WEB = S.CODE_ROOT / "web"
TABS = ["home", "computers", "apps", "files", "chat", "activity", "storage"]


def read(name: str) -> str:
    raw = (WEB / name).read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{name} has a BOM"
    return raw.decode("utf-8")


class Page(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read("index.html")
        cls.js = read("hub.js")
        cls.css = read("hub.css")
        cls.ids = set(re.findall(r'\bid="([^"]+)"', cls.html))

    def test_no_external_assets(self):
        for name, text in (("index.html", self.html), ("hub.css", self.css)):
            self.assertIsNone(re.search(r"(?i)(https?:)?//[a-z0-9.-]+\.[a-z]{2,}", text), name)
            self.assertNotIn("@import", text)
        self.assertIsNone(re.search(r"(?i)\burl\((?!['\"]?data:)", self.css), "no url() except data:")
        srcs = re.findall(r'(?:src|href)="([^"]+)"', self.html)
        for s in srcs:
            self.assertTrue(s.startswith(("/web/", "#", "data:")), s)
        # the only absolute URL the script builds is the app "Open" link on the page's own host
        for m in re.finditer(r"https?://", self.js):
            line = self.js[self.js.rfind("\n", 0, m.start()) + 1:self.js.find("\n", m.start())]
            self.assertIn("'http://' + host", line, line.strip())

    def test_no_html_parsing_of_server_text(self):
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
                    "DOMParser", "createContextualFragment", "srcdoc", "javascript:", "setTimeout('",
                    'setTimeout("'):
            self.assertNotIn(bad, self.js, bad)
            self.assertNotIn(bad, self.html, bad)
        self.assertIn("textContent", self.js)
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>", self.html), "no inline scripts")
        self.assertIsNone(re.search(r"(?i)<[^>]+\son[a-z]+\s*=", self.html), "no inline event handlers")
        self.assertIsNone(re.search(r"(?i)<[^>]+\sstyle\s*=", self.html), "no inline styles")

    def test_every_post_sends_x_hub(self):
        self.assertEqual(self.js.count("fetch("), 2, "fetch only in api() and the GET preview")
        m = re.search(r"if \(method === 'POST'\) \{\s*init\.headers\['X-HUB'\] = '1';", self.js)
        self.assertIsNotNone(m, "api() adds X-HUB: 1 to every POST")
        self.assertNotIn("XMLHttpRequest", self.js)
        self.assertNotIn("sendBeacon", self.js)
        preview = self.js[self.js.index("fetch('/api/files/get?"):][:200]
        self.assertNotIn("POST", preview)
        for route in ("/api/files/delete", "/api/files/mkdir", "/api/chat/send", "/api/chat/answer",
                      "/api/join/new-code", "/api/pending/ignore", "/api/versions/restore", "/api/files/trash/restore"):
            self.assertRegex(self.js, r"(api\('POST', |post\()'" + re.escape(route), route)
        self.assertIn("api('POST', uploadUrl(job, offset), buf)", self.js)
        self.assertIn("'/api/files/upload?'", self.js)
        self.assertIn("post('/api/devices/' + enc(d.device_id) + '/remove'", self.js)
        self.assertIn("return post('/api/apps/' + enc(a.id) + '/' + verb", self.js)
        # post() is the only other way to POST, and it goes through api()
        self.assertIn("function post(url, body, okText) {\n    return api('POST', url, body)", self.js)

    def test_ids_used_by_the_script_exist(self):
        used = set(re.findall(r"\$\('([^']+)'\)", self.js))
        self.assertGreater(len(used), 50)
        missing = sorted(used - self.ids)
        self.assertEqual(missing, [], f"hub.js looks up ids that index.html lacks: {missing}")
        dynamic = set(re.findall(r"\$\('tab-' \+", self.js))
        self.assertTrue(dynamic)

    def test_tabs(self):
        for t in TABS:
            self.assertIn(f"tab-{t}", self.ids, t)
            self.assertRegex(self.html, rf'<a [^>]*href="#{t}"[^>]*data-tab="{t}"', t)
        m = re.search(r"var TABS = \[([^\]]+)\]", self.js)
        self.assertEqual([x.strip(" '") for x in m.group(1).split(",")], TABS)

    def test_progress_bars_h11(self):
        for i in ("upload-total", "total-fill", "total-text", "total-sub", "uploads", "up-total-fill",
                  "up-total-text", "up-list"):
            self.assertIn(i, self.ids, i)
        self.assertIn("Files left to upload", self.html)
        for s in ("'Upload to '", "'Download from '", "(server view)", "'Receiving from computers'",
                  "'Sending to computers'", "estimating time left", "upload_total", "batch_pct", "'Up to date'"):
            self.assertIn(s, self.js, s)
        self.assertRegex(self.css, r"\.fill\s*\{[^}]*transition:\s*width", "bars animate")

    def test_phone_width_and_viewport(self):
        self.assertIn('name="viewport" content="width=device-width', self.html)
        self.assertRegex(self.css, r"@media \(max-width: ?\d+px\)")
        self.assertIn("prefers-reduced-motion", self.css)

    def test_chat_limits(self):
        self.assertIn('id="chat-input"', self.html)
        self.assertRegex(self.html, r'id="chat-input"[^>]*maxlength="4000"')
        self.assertIn("text.slice(0, 4000)", self.js)

    def test_upload_chunk_and_download_caps_match_the_server(self):
        from hub import files as F
        self.assertIn("var CHUNK = 4 * 1024 * 1024;", self.js)
        self.assertEqual(F.MAX_CHUNK, 4 * 1024 * 1024)
        self.assertIn("var MAX_DOWNLOAD = 100 * 1024 * 1024;", self.js)
        self.assertEqual(F.MAX_DOWNLOAD, 100 * 1024 * 1024)

    def test_balanced_braces(self):
        """A cheap syntax sanity check without a JS engine: brackets balance outside strings, comments, regexes."""
        stack = []
        pairs = {")": "(", "]": "[", "}": "{"}
        i, s, n = 0, self.js, len(self.js)
        prev = ""
        while i < n:
            c = s[i]
            if c in "'\"":
                j = i + 1
                while s[j] != c:
                    j += 2 if s[j] == "\\" else 1
                i = j + 1
                prev = "x"
                continue
            if s.startswith("//", i):
                i = s.index("\n", i)
                continue
            if s.startswith("/*", i):
                i = s.index("*/", i) + 2
                continue
            if c == "/" and prev in "(,=:[!&|?{};" :        # a regex literal
                j = i + 1
                in_class = False
                while True:
                    if s[j] == "\\":
                        j += 2
                        continue
                    if s[j] == "[":
                        in_class = True
                    elif s[j] == "]":
                        in_class = False
                    elif s[j] == "/" and not in_class:
                        break
                    j += 1
                i = j + 1
                prev = "x"
                continue
            if c in "([{":
                stack.append(c)
            elif c in ")]}":
                self.assertTrue(stack and stack[-1] == pairs[c], f"unbalanced {c} at offset {i}")
                stack.pop()
            if not c.isspace():
                prev = c
            i += 1
        self.assertEqual(stack, [])


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("search_web", ROOT / "web/server.py")
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)


class WebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.corpus = [
            {"_id": "d0", "title": "Climate change", "text": "climate change effects"},
            {"_id": "d1", "title": "Effects", "text": "effects of climate change"},
            {"_id": "d2", "title": "<script>window.attacked=true</script>", "text": "unrelated topic"},
        ]
        (cls.root / "corpus.jsonl").write_text("\n".join(json.dumps(row) for row in cls.corpus) + "\n")
        (cls.root / "corpus.tsv").write_text("\n".join(row["_id"] + "\t" + row["text"] for row in cls.corpus) + "\n")
        subprocess.run([str(ROOT / "build/release/l0"), "build-text", "--input", str(cls.root / "corpus.tsv"),
                        "--output", str(cls.root / "index")], capture_output=True, check=True)
        cls.app = web.SearchApp(ROOT / "build/release/l0", [cls.root / "index"], ROOT / "models/nfcorpus.weights")
        cls.app.indexes["0"].corpus = web.CorpusText(cls.root / "corpus.jsonl")
        cls.server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        cls.server.app = cls.app
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        for index in cls.app.indexes.values():
            index.close()
        cls.temp.cleanup()

    def call(self, path, payload=None, headers=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers=headers or {})
        try:
            response = urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, response.read()

    def test_real_search_and_parameters(self):
        code, raw = self.call("/api/search", {"index": "0", "query": "climate change effects", "limit": 2,
                                             "candidates": 10, "weights": [0, 0, 0, 0, 1]})
        self.assertEqual(code, 200)
        result = json.loads(raw)
        self.assertEqual(result["hits"][0]["id"], "d0")
        self.assertEqual(result["hits"][0]["title"], "Climate change")
        self.assertIn("climate change", result["hits"][0]["snippet"])
        code, raw = self.call("/api/search", {"query": "climate AND NOT unrelated", "mode": "boolean", "count": True})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["matches"], 2)
        for payload in ({"query": ""}, {"query": "x", "index": "unknown"}, {"query": "x", "b": 2},
                        {"query": "x", "weights": [1]}, {"query": "x", "limit": 20, "candidates": 1},
                        {"query": "x", "mode": "shell"}, {"query": "x", "limit": True}):
            self.assertEqual(self.call("/api/search", payload)[0], 400)

    def test_preview_local_and_metadata(self):
        code, raw = self.call("/api/preview?index=0&doc=0")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["origin"], "local")
        self.assertEqual(json.loads(raw)["text"], "climate change effects")
        self.assertEqual(self.call("/api/preview?index=0&doc=-1")[0], 400)
        self.assertEqual(self.call("/api/preview?index=0&doc=999")[0], 400)
        store = self.app.indexes["0"]
        local = store.corpus
        try:
            store.corpus = None
            row = self.app.preview("0", 2)
            self.assertEqual(row["origin"], "metadata")
            self.assertTrue(row["notice"])
        finally:
            store.corpus = local

    def test_host_origin_and_static_boundary(self):
        self.assertEqual(self.call("/api/config", headers={"Host": "attacker.example"})[0], 403)
        self.assertEqual(self.call("/api/search", {"query": "x"}, {"Origin": "https://attacker.example"})[0], 403)
        self.assertEqual(self.call("/../models/nfcorpus.weights")[0], 404)
        self.assertEqual(self.call("/")[0], 200)
        self.assertEqual(self.call("/app.js")[0], 200)

    def test_full_document_page_preserves_text_and_escapes_html(self):
        text = ('first paragraph\n\n' + 'long document ' * 1000 + '\n<script>alert(1)</script>')
        with patch.object(self.app.indexes['0'].corpus, 'get', return_value={
                'title':'<img src=x onerror=alert(1)>', 'text':text, 'origin':'local'}), \
                patch.object(web, 'fetch_page', side_effect=AssertionError('must stay local')):
            code, raw = self.call('/document?index=0&doc=0')
        self.assertEqual(code, 200)
        html = raw.decode()
        self.assertIn('first paragraph\n\n', html)
        self.assertIn('long document ' * 1000, html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)
        self.assertNotIn('<script>', html)
        self.assertNotIn('<img src=x', html)
        self.assertEqual(self.call('/document?index=unknown&doc=0')[0], 400)
        self.assertEqual(self.call('/document?doc=-1')[0], 400)

    def test_compressed_corpus_random_access(self):
        from corpus_store import CorpusData, compact
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = b"".join((json.dumps({"_id": str(i), "text": "document " + str(i)}) + "\n").encode() for i in range(301))
            (root / "corpus.jsonl").write_bytes(raw)
            compact(root, remove_original=True)
            data = CorpusData(root)
            self.assertEqual(b"".join(data.lines()), raw)
            for docid in (0, 127, 128, 255, 256, 300):
                self.assertEqual(data.document(docid)["_id"], str(docid))
            self.assertIsNone(data.document(301))
            preview = web.ArchivedText(root).get(128, "128")
            self.assertEqual(preview["text"], "document 128")
            self.assertIsNone(web.ArchivedText(root).get(128, "wrong-id"))

    def test_public_preview_rejects_private_networks(self):
        private = [(2, 1, 6, "", ("127.0.0.1", 80))]
        with patch.object(web.socket, "getaddrinfo", return_value=private):
            with self.assertRaises(ValueError):
                web.public_address("http://example.com")
        for url in ("file:///etc/passwd", "http://user:pass@example.com", "http://example.com:8080"):
            with self.assertRaises(ValueError):
                web.public_address(url)
        parser = web.PageHTML()
        parser.feed('<title>Example</title><meta name="description" content="Hello &amp; world"><script>secret()</script>')
        self.assertEqual(parser.title, "Example")
        self.assertEqual(parser.description, "Hello & world")
        self.assertNotIn("secret()", parser.text)


if __name__ == "__main__":
    unittest.main()

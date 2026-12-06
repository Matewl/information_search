#!/usr/bin/env python3
"""Local, dependency-free HTTP interface to the native L0/L1 engine."""
import argparse
from collections import OrderedDict
import hashlib
from html import escape
from html.parser import HTMLParser
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import math
import mmap
from pathlib import Path
import socket
import ssl
import struct
import subprocess
import threading
import time
import sys
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))
from corpus_store import CorpusData


class IndexStore:
    """Read the existing offset table; opening does not copy document metadata into RAM."""
    def __init__(self, path, key):
        self.path, self.key = path.resolve(), key
        lines = (path / "manifest").read_text().splitlines()
        magic, version = lines[0].split()
        if magic != "L0INDEX" or version not in ("2", "3"):
            raise ValueError("unsupported index format")
        self.text_ready = version == "3"
        _, self.count, self.tokens, self.segments = map(int, lines[3].split())
        self.files = [open(path / name, "rb") for name in ("documents.idx", "documents.bin")]
        self.offsets = mmap.mmap(self.files[0].fileno(), 0, access=mmap.ACCESS_READ)
        self.data = mmap.mmap(self.files[1].fileno(), 0, access=mmap.ACCESS_READ) if self.count else None
        self.corpus = None
        try:
            relative = self.path.relative_to(ROOT / "indexes/beir")
            candidate = ROOT / "data/beir" / relative / "corpus.jsonl"
            if candidate.exists():
                self.corpus = CorpusText(candidate)
            elif candidate.with_name("corpus.sqlite3").exists():
                self.corpus = ArchivedText(candidate.parent)
        except ValueError:
            pass

    def close(self):
        self.offsets.close()
        if self.data is not None:
            self.data.close()
        for f in self.files:
            f.close()

    def document(self, docid):
        if not isinstance(docid, int) or isinstance(docid, bool) or not 0 <= docid < self.count:
            raise ValueError("Некорректный номер документа")
        a, b = struct.unpack_from("<QQ", self.offsets, docid * 8)
        raw = self.data[a:b]
        pos, fields = 0, []
        for _ in range(3):
            length, = struct.unpack_from("<I", raw, pos)
            pos += 4
            fields.append(raw[pos:pos + length].decode("utf8"))
            pos += length
        row, score = struct.unpack_from("<Qd", raw, pos)
        if pos + 16 != len(raw) or not math.isfinite(score):
            raise ValueError("Повреждённая запись документа")
        return dict(zip(("id", "url", "source"), fields), row=row, source_score=score, doc_id=docid)


class CorpusText:
    """Small disk offset cache (8 bytes/document), preserving original corpus line order."""
    def __init__(self, path):
        self.path, self.lock, self.ready = path, threading.Lock(), False
        stat = path.stat()
        key = hashlib.sha256(f"{path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}".encode()).hexdigest()
        self.offsets = ROOT / ".web-cache" / (key + ".offsets")

    def prepare(self):
        with self.lock:
            if self.ready:
                return
            if not self.offsets.exists():
                self.offsets.parent.mkdir(parents=True, exist_ok=True)
                temporary = self.offsets.with_suffix(".tmp")
                with self.path.open("rb") as source, temporary.open("wb") as output:
                    position = 0
                    for line in source:
                        output.write(struct.pack("<Q", position))
                        position += len(line)
                temporary.replace(self.offsets)
            self.ready = True

    def get(self, docid, external_id):
        self.prepare()
        with self.offsets.open("rb") as offsets:
            offsets.seek(docid * 8)
            raw = offsets.read(8)
        if len(raw) != 8:
            return None
        position, = struct.unpack("<Q", raw)
        with self.path.open("rb") as source:
            source.seek(position)
            raw = source.readline(2 * 1024 ** 2)
        row = json.loads(raw)
        if str(row["_id"]) != external_id:
            return None  # Never display text from a different document after a corpus change.
        return {"title": str(row.get("title") or ""), "text": str(row.get("text") or ""), "origin": "local"}


class ArchivedText:
    def __init__(self, root):
        self.data = CorpusData(root)

    def get(self, docid, external_id):
        row = self.data.document(docid)
        if not row or str(row["_id"]) != external_id:
            return None
        return {"title": str(row.get("title") or ""), "text": str(row.get("text") or ""), "origin": "local"}


def url_title(url, fallback):
    try:
        parsed = urlsplit(url)
        tail = unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1]).replace("-", "_").replace("_", " ")
        return tail or parsed.hostname or fallback
    except ValueError:
        return fallback


def safe_url(url):
    try:
        parsed = urlsplit(url)
        return url if parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username else ""
    except ValueError:
        return ""


class PageHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.description, self.text = "", "", ""
        self.in_title, self.ignore = False, 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self.in_title = True
        if tag in ("script", "style", "noscript"):
            self.ignore += 1
        if tag == "meta" and attrs.get("property", attrs.get("name", "")).lower() in ("description", "og:description"):
            self.description = attrs.get("content", "")[:3000]
        if tag == "meta" and attrs.get("property", "").lower() == "og:title":
            self.title = attrs.get("content", "")[:500]

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag in ("script", "style", "noscript"):
            self.ignore = max(0, self.ignore - 1)

    def handle_data(self, text):
        if self.in_title and len(self.title) < 500:
            self.title += text
        if not self.ignore and len(self.text) < 6000:
            self.text += " " + text


def public_address(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Неподдерживаемый адрес страницы")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port not in (80, 443):
        raise ValueError("Предпросмотр доступен для обычных HTTP/HTTPS-страниц")
    host = parsed.hostname.encode("idna").decode("ascii")
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError("Предпросмотр локальных сетевых адресов отключён")
    return parsed, host, port, addresses[0][4][0]


def fetch_page(url):
    """Connect to the validated IP (including TLS SNI), revalidate every redirect.

    No cookies, credentials, scripts, subresources or user-supplied arbitrary URLs.
    """
    for _ in range(4):
        parsed, host, port, address = public_address(url)
        connection = http.client.HTTPConnection(host, port, timeout=6)
        # Pin the socket to the already-validated address to prevent DNS rebinding.
        connection.sock = socket.create_connection((address, port), timeout=6)
        if parsed.scheme == "https":
            connection.sock = ssl.create_default_context().wrap_socket(connection.sock, server_hostname=host)
        try:
            path = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
            connection.request("GET", path, headers={"Host": host, "User-Agent": "LocalSearchPreview/1.0",
                                                      "Accept": "text/html", "Accept-Encoding": "identity"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                url = urljoin(url, response.getheader("Location", ""))
                continue
            if response.status != 200 or "text/html" not in response.getheader("Content-Type", "").lower():
                raise ValueError(f"Страница не вернула HTML (HTTP {response.status})")
            raw = response.read(512 * 1024)
            parser = PageHTML()
            parser.feed(raw.decode("utf8", errors="replace"))
            return {"title": " ".join(parser.title.split())[:500],
                    "text": " ".join((parser.description or parser.text).split())[:2400],
                    "origin": "live", "resolved_url": safe_url(url)}
        finally:
            connection.close()
    raise ValueError("Слишком много перенаправлений")


def parquet_text(metadata, source_root=None):
    path = Path(metadata["source"])
    if not path.is_file() and source_root:
        path = source_root / path.name
    if not path.is_file() or path.suffix != ".parquet":
        return None
    import pyarrow.parquet as pq
    parquet = pq.ParquetFile(path)
    row = metadata["row"]
    for group in range(parquet.num_row_groups):
        count = parquet.metadata.row_group(group).num_rows
        if row < count:
            table = parquet.read_row_group(group, columns=["id", "text"])
            if str(table["id"][row].as_py()) != metadata["id"]:
                return None
            return {"title": "", "text": table["text"][row].as_py() or "", "origin": "local"}
        row -= count
    return None


class SearchApp:
    def __init__(self, binary, indexes, model, source_root=None):
        self.binary, self.source_root = binary.resolve(), source_root
        self.indexes = {str(i): IndexStore(path, str(i)) for i, path in enumerate(indexes)}
        if not self.indexes:
            raise ValueError("Не найдено ни одного готового индекса")
        self.weights = list(map(float, model.read_text().split())) if model.exists() else [1, 0, 0, 0, 0]
        if len(self.weights) != 5 or not all(math.isfinite(v) for v in self.weights):
            raise ValueError("Некорректная модель")
        self.semaphore = threading.BoundedSemaphore(2)
        self.cache, self.cache_lock = OrderedDict(), threading.Lock()

    def index(self, key):
        if str(key) not in self.indexes:
            raise ValueError("Индекс не найден")
        return self.indexes[str(key)]

    def config(self):
        return {"indexes": [{"key": key, "name": index.path.name, "documents": index.count,
                             "tokens": index.tokens, "text_ready": index.text_ready,
                             "local_text": index.corpus is not None} for key, index in self.indexes.items()],
                "weights": self.weights, "default_index": next(iter(self.indexes))}

    @staticmethod
    def number(payload, key, default, low, high, integer=False):
        value = payload.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"Некорректный параметр {key}")
        if not low <= value <= high or (integer and int(value) != value):
            raise ValueError(f"Параметр {key} должен быть от {low} до {high}")
        return int(value) if integer else float(value)

    def search(self, payload):
        index = self.index(payload.get("index", "0"))
        query = payload.get("query", "")
        if not isinstance(query, str) or not query.strip() or len(query.encode("utf8")) > 65536:
            raise ValueError("Введите непустой запрос длиной не более 64 КиБ")
        mode = payload.get("mode", "l1")
        if mode not in ("l1", "bm25", "boolean"):
            raise ValueError("Неизвестный режим поиска")
        limit = self.number(payload, "limit", 20, 1, 100, True)
        command = [str(self.binary), "search" if mode == "boolean" else "search-text",
                   "--index", str(index.path), "--query", query, "--limit", str(limit)]
        if mode == "boolean":
            command.append("--json")
            if payload.get("count") is True:
                command.append("--count")
        else:
            if not index.text_ready:
                raise ValueError("Для текстового поиска сначала выполните rebuild-text")
            candidates = self.number(payload, "candidates", 1000, limit, 20000, True)
            k1 = self.number(payload, "k1", 1.2, 0.01, 10)
            b = self.number(payload, "b", 0.75, 0, 1)
            weights = [1, 0, 0, 0, 0] if mode == "bm25" else payload.get("weights", self.weights)
            if not isinstance(weights, list) or len(weights) != 5 or any(
                    isinstance(w, bool) or not isinstance(w, (int, float)) or not math.isfinite(w) or abs(w) > 100 for w in weights):
                raise ValueError("Нужно пять конечных весов от −100 до 100")
            command += ["--candidates", str(candidates), "--k1", str(k1), "--b", str(b),
                        "--weights", ",".join(map(str, weights))]
        if not self.semaphore.acquire(blocking=False):
            raise RuntimeError("Движок занят. Повторите запрос через несколько секунд.")
        start = time.perf_counter()
        try:
            process = subprocess.run(command, text=True, capture_output=True, timeout=90)
            if process.returncode:
                raise ValueError(process.stderr.strip()[:500])
            result = json.loads(process.stdout)
            for hit in result["hits"]:
                metadata = index.document(hit["doc_id"])
                hit.update({"url": safe_url(metadata["url"]), "source_score": metadata["source_score"],
                            "title": url_title(metadata["url"], metadata["id"]), "snippet": ""})
                if index.corpus:
                    local = index.corpus.get(hit["doc_id"], metadata["id"])
                    if local:
                        hit["title"] = local["title"] or local["text"][:140] or metadata["id"]
                        hit["snippet"] = " ".join(local["text"].split())[:550]
            result.update(index=index.key, mode=mode, request_ms=(time.perf_counter() - start) * 1000)
            return result
        finally:
            self.semaphore.release()

    def document_page(self, index_key, docid):
        index = self.index(index_key)
        metadata = index.document(docid)
        local = index.corpus.get(docid, metadata['id']) if index.corpus else parquet_text(metadata, self.source_root)
        title = (local.get('title') if local else '') or url_title(metadata['url'], metadata['id'])
        text = local['text'] if local else 'Локальный текст документа недоступен.'
        url = safe_url(metadata['url'])
        original = f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">Оригинал на сайте ↗</a>' if url else ''
        return f'''<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)} — Текст документа</title><link rel="stylesheet" href="/style.css"></head>
<body><header class="topbar"><a class="brand" href="/">⌕ Поиск</a><span class="local-status">Текст из корпуса</span></header>
<main class="document-reader"><nav><a href="/">← К поиску</a>{original}</nav>
<h1>{escape(title)}</h1><p class="muted document-meta">{escape(index.path.name)} · Документ #{docid} · {escape(metadata['id'])}</p>
<article id="document-text" class="document-text">{escape(text)}</article></main></body></html>'''.encode('utf8')

    def preview(self, index_key, docid, live=False):
        index = self.index(index_key)
        key = (index.key, docid, live)
        with self.cache_lock:
            cached = self.cache.get(key)
            if cached and time.monotonic() - cached[0] < 900:
                self.cache.move_to_end(key)
                return cached[1]
        metadata = index.document(docid)
        result = {"doc_id": docid, "id": metadata["id"], "url": safe_url(metadata["url"]),
                  "title": url_title(metadata["url"], metadata["id"]), "text": "", "origin": "metadata",
                  "source_score": metadata["source_score"], "notice": ""}
        local = index.corpus.get(docid, metadata["id"]) if index.corpus else parquet_text(metadata, self.source_root)
        if local:
            result.update(local)
            result["title"] = local["title"] or local["text"][:140] or metadata["id"]
        elif live and result["url"]:
            try:
                remote = fetch_page(result["url"])
                result.update(remote)
                result["title"] = remote["title"] or url_title(result["url"], metadata["id"])
                result["notice"] = "Описание с текущей страницы; оно может отличаться от версии в индексе."
            except (OSError, ValueError, http.client.HTTPException) as error:
                result["notice"] = "Страница недоступна для предпросмотра: " + str(error)[:180]
        else:
            result["notice"] = "Исходный текст отсутствует. Можно загрузить описание с сайта или открыть оригинал."
        result["text"] = " ".join(result["text"].split())[:5000]
        with self.cache_lock:
            self.cache[key] = (time.monotonic(), result)
            while len(self.cache) > 128:
                self.cache.popitem(last=False)
        return result


class Handler(BaseHTTPRequestHandler):
    server_version = "LocalSearch/1.0"

    def trusted(self):
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host") not in allowed:
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin in {"http://" + host for host in allowed}

    def send(self, status, body, content_type="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-src 'none'; object-src 'none'; base-uri 'none'")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if not self.trusted():
            return self.send(403, {"error": "Доступ разрешён только с локального интерфейса"})
        parsed = urlsplit(self.path)
        try:
            if parsed.path == "/api/config":
                return self.send(200, self.server.app.config())
            if parsed.path == "/document":
                params = parse_qs(parsed.query)
                return self.send(200, self.server.app.document_page(params.get('index', ['0'])[0],
                                 int(params.get('doc', ['-1'])[0])), 'text/html; charset=utf-8')
            if parsed.path == "/api/preview":
                params = parse_qs(parsed.query)
                result = self.server.app.preview(params.get("index", ["0"])[0],
                                                 int(params.get("doc", ["-1"])[0]), params.get("live", ["0"])[0] == "1")
                return self.send(200, result)
            files = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                     "/style.css": ("style.css", "text/css")}
            if parsed.path in files:
                name, mime = files[parsed.path]
                return self.send(200, (STATIC / name).read_bytes(), mime + "; charset=utf-8")
            return self.send(404, {"error": "Страница не найдена"})
        except (ValueError, OSError, KeyError, struct.error) as error:
            return self.send(400, {"error": str(error)[:500]})

    def do_POST(self):
        if not self.trusted():
            return self.send(403, {"error": "Недопустимый источник запроса"})
        if self.path != "/api/search":
            return self.send(404, {"error": "Маршрут не найден"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 262144:
                return self.send(413, {"error": "Слишком большой запрос"})
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("Ожидается JSON-объект")
            return self.send(200, self.server.app.search(payload))
        except (ValueError, KeyError, struct.error) as error:
            return self.send(400, {"error": str(error)[:500]})
        except subprocess.TimeoutExpired:
            return self.send(504, {"error": "Поиск превысил 90 секунд. Сократите запрос или выберите меньший индекс."})
        except RuntimeError as error:
            return self.send(503, {"error": str(error)[:500]})
        except OSError:
            return self.send(500, {"error": "Не удалось прочитать индекс или запустить движок"})


def discover():
    paths = sorted({p.parent.resolve() for p in (ROOT / "indexes").rglob("manifest")})
    full = (ROOT / "indexes/full-l1").resolve()
    return sorted(paths, key=lambda p: (p != full, p.name))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--index", type=Path, action="append", help="repeat to expose selected indexes; default: discover indexes/")
    parser.add_argument("--binary", type=Path, default=ROOT / "build/release/l0")
    parser.add_argument("--model", type=Path, default=ROOT / "models/nfcorpus.weights")
    parser.add_argument("--source-root", type=Path, help="directory containing relocated FineWeb Parquet files")
    args = parser.parse_args()
    app = SearchApp(args.binary, args.index or discover(), args.model, args.source_root)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.app = app
    print(f"Local search: http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        for index in app.indexes.values():
            index.close()


if __name__ == "__main__":
    main()

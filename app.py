#!/usr/bin/env python3
"""
Web server for the Prezi -> PDF Instant Android Mini-App.
Embeddable in Notion (/embed) and Google Sites, or opened directly via link with zero install.
"""
import json
import os
import shutil
import struct
import tempfile
import threading
import time
import urllib.parse
import uuid
import zlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prezi_engine import convert_prezi_to_pdf, validate_and_normalize_prezi_url

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_INDEX = (
    os.path.join(BASE_DIR, "index.html")
    if os.path.exists(os.path.join(BASE_DIR, "index.html"))
    else os.path.join(BASE_DIR, "static", "index.html")
)

DEFAULT_MANIFEST = {
    "id": "/",
    "name": "Prezi → PDF",
    "short_name": "Prezi2PDF",
    "description": "Converti qualsiasi presentazione Prezi pubblica in PDF ad alta definizione.",
    "lang": "it-IT",
    "start_url": "/?source=pwa",
    "scope": "/",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#0b1120",
    "theme_color": "#0f172a",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
    ],
    "share_target": {
        "action": "/",
        "method": "GET",
        "params": {"title": "title", "text": "text", "url": "url"},
    },
}

DEFAULT_SW_JS = b"""const CACHE_NAME = "prezi2pdf-shell-v1";
const SHELL_ASSETS = ["/", "/manifest.json", "/icon-192.png", "/icon-512.png"];
self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE_NAME).then((c) => c.addAll(SHELL_ASSETS)).catch(() => {}));
  self.skipWaiting();
});
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((ks) => Promise.all(ks.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))));
  self.clients.claim();
});
self.addEventListener("fetch", (e) => {
  if (e.request.method !== "GET" || e.request.url.includes("/api/")) return;
  e.respondWith(fetch(e.request).catch(() => caches.match(e.request).then((r) => r || caches.match("/"))));
});
"""

_FALLBACK_ICON_CACHE: dict[int, bytes] = {}


def _get_icon_bytes(size: int) -> bytes:
    fname = f"icon-{size}.png"
    fpath = os.path.join(BASE_DIR, fname)
    if os.path.exists(fpath):
        with open(fpath, "rb") as f:
            return f.read()
    if size in _FALLBACK_ICON_CACHE:
        return _FALLBACK_ICON_CACHE[size]
    # Pure-Python solid gradient PNG generator fallback if PNG wasn't uploaded to GitHub
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            # Indigo-blue gradient with white center document card
            in_card = (size * 0.28 <= x <= size * 0.72) and (size * 0.22 <= y <= size * 0.78)
            if in_card:
                row.extend((248, 250, 252, 255))
            else:
                t = (x + y) / float(2 * size)
                r = int(35 + 55 * t)
                g = int(95 - 30 * t)
                b = int(235 - 10 * t)
                row.extend((r, g, b, 255))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )
    _FALLBACK_ICON_CACHE[size] = png
    return png
JOBS_ROOT = os.path.join(tempfile.gettempdir(), "prezi_miniapp_jobs")
os.makedirs(JOBS_ROOT, exist_ok=True)

JOB_TTL_SECONDS = 25 * 60  # Auto-delete temporary PDFs after 25 minutes
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "1"))

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
WORKER_SEMAPHORE = threading.Semaphore(MAX_CONCURRENT_JOBS)


def cleanup_expired_jobs():
    now = time.time()
    expired = []
    with JOBS_LOCK:
        for jid, j in list(JOBS.items()):
            if now - j["created_at"] > JOB_TTL_SECONDS and j["status"] in ("done", "error"):
                expired.append((jid, j["dir"]))
                JOBS.pop(jid, None)
    for _, jdir in expired:
        shutil.rmtree(jdir, ignore_errors=True)


def run_conversion_job(job_id: str, url: str, quality: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        job["message"] = "In coda (attesa slot libero)..."

    with WORKER_SEMAPHORE:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job:
                return
            job["status"] = "running"
            job_dir = job["dir"]

        def on_progress(ev: dict):
            with JOBS_LOCK:
                j = JOBS.get(job_id)
                if not j:
                    return
                j["stage"] = ev.get("stage", "")
                j["message"] = ev.get("message", "")
                j["percent"] = ev.get("percent", j["percent"])
                j["slides"] = ev.get("slides", j["slides"])
                if ev.get("title"):
                    j["title"] = ev["title"]
                if ev.get("preview"):
                    j["preview_bytes"] = ev["preview"]
                    j["preview_seq"] += 1

        try:
            res = convert_prezi_to_pdf(url, output_dir=job_dir, quality_mode=quality, on_progress=on_progress)
            with JOBS_LOCK:
                j = JOBS.get(job_id)
                if j:
                    j["status"] = "done"
                    j["percent"] = 100
                    j["result"] = res
                    j["message"] = f"Completato! {res['pages']} pagine ({res['size_mb']} MB)"
        except Exception as exc:
            with JOBS_LOCK:
                j = JOBS.get(job_id)
                if j:
                    j["status"] = "error"
                    j["error"] = str(exc)
                    j["message"] = f"Errore: {exc}"


class MiniAppHandler(BaseHTTPRequestHandler):
    server_version = "Prezi2PDFMiniApp/1.0"

    def log_message(self, fmt, *args):
        # Compact single-line access logs excluding noisy polling if desired
        if "/api/jobs/" in self.path and not self.path.endswith("/download"):
            return
        super().log_message(fmt, *args)

    def _add_embed_and_cors_headers(self):
        # Allow embedding inside Notion (/embed) and Google Sites iframes
        self.send_header("Content-Security-Policy", "frame-ancestors *")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send_json(self, payload: dict, status: int = 200):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self._add_embed_and_cors_headers()
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self):
        self.send_response(HTTPStatus.NO_CONTENT)
        self._add_embed_and_cors_headers()
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            with open(STATIC_INDEX, "rb") as f:
                body = f.read()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._add_embed_and_cors_headers()
            self.end_headers()
            self.wfile.write(body)
            return

        if path in ("/manifest.json", "/manifest.webmanifest"):
            mpath = os.path.join(BASE_DIR, "manifest.json")
            if os.path.exists(mpath):
                with open(mpath, "rb") as f:
                    body = f.read()
            else:
                body = json.dumps(DEFAULT_MANIFEST, ensure_ascii=False).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self._add_embed_and_cors_headers()
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/sw.js":
            swpath = os.path.join(BASE_DIR, "sw.js")
            if os.path.exists(swpath):
                with open(swpath, "rb") as f:
                    body = f.read()
            else:
                body = DEFAULT_SW_JS
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Service-Worker-Allowed", "/")
            self.send_header("Cache-Control", "no-cache")
            self._add_embed_and_cors_headers()
            self.end_headers()
            self.wfile.write(body)
            return

        if path in ("/icon-192.png", "/apple-touch-icon.png", "/favicon.ico"):
            body = _get_icon_bytes(192)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self._add_embed_and_cors_headers()
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/icon-512.png":
            body = _get_icon_bytes(512)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self._add_embed_and_cors_headers()
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/healthz":
            self._send_json({"ok": True})
            return

        if path.startswith("/api/jobs/"):
            parts = path.strip("/").split("/")
            # /api/jobs/<job_id> [ /preview.jpg | /download ]
            if len(parts) >= 3:
                job_id = parts[2]
                action = parts[3] if len(parts) > 3 else ""
                with JOBS_LOCK:
                    job = JOBS.get(job_id)

                if not job:
                    self._send_json({"error": "Sessione scaduta o non trovata."}, status=404)
                    return

                if action == "":
                    resp = {
                        "job_id": job_id,
                        "status": job["status"],
                        "stage": job["stage"],
                        "message": job["message"],
                        "percent": job["percent"],
                        "slides": job["slides"],
                        "title": job["title"],
                        "preview_seq": job["preview_seq"],
                        "error": job["error"],
                        "result": (
                            {
                                "filename": job["result"]["filename"],
                                "title": job["result"]["title"],
                                "pages": job["result"]["pages"],
                                "size_mb": job["result"]["size_mb"],
                                "resolution": job["result"]["resolution"],
                            }
                            if job["result"]
                            else None
                        ),
                    }
                    self._send_json(resp)
                    return

                if action == "preview.jpg":
                    img = job.get("preview_bytes")
                    if not img:
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(img)))
                    self.send_header("Cache-Control", "no-cache")
                    self._add_embed_and_cors_headers()
                    self.end_headers()
                    self.wfile.write(img)
                    return

                if action == "download":
                    res = job.get("result")
                    if not res or not os.path.exists(res["pdf_path"]):
                        self._send_json({"error": "PDF non ancora pronto."}, status=404)
                        return
                    pdf_path = res["pdf_path"]
                    fname = res["filename"]
                    size = os.path.getsize(pdf_path)
                    quoted = urllib.parse.quote(fname)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header("Content-Length", str(size))
                    self.send_header(
                        "Content-Disposition",
                        f"attachment; filename=\"{fname}\"; filename*=UTF-8''{quoted}",
                    )
                    self._add_embed_and_cors_headers()
                    self.end_headers()
                    with open(pdf_path, "rb") as pf:
                        shutil.copyfileobj(pf, self.wfile)
                    return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/jobs":
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        cleanup_expired_jobs()
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(min(length, 16384)).decode("utf-8")
            body = json.loads(raw or "{}")
            url = (body.get("url") or "").strip()
            quality = (body.get("quality") or "auto").strip().lower()
            if quality not in ("auto", "hd", "4k"):
                quality = "auto"
            validate_and_normalize_prezi_url(url)
        except ValueError as ve:
            self._send_json({"error": str(ve)}, status=400)
            return
        except Exception:
            self._send_json({"error": "Richiesta non valida."}, status=400)
            return

        job_id = uuid.uuid4().hex[:12]
        job_dir = os.path.join(JOBS_ROOT, job_id)
        os.makedirs(job_dir, exist_ok=True)

        with JOBS_LOCK:
            JOBS[job_id] = {
                "id": job_id,
                "dir": job_dir,
                "created_at": time.time(),
                "status": "queued",
                "stage": "queued",
                "message": "Avvio conversione...",
                "percent": 2,
                "slides": 0,
                "title": "",
                "preview_bytes": None,
                "preview_seq": 0,
                "result": None,
                "error": None,
            }

        t = threading.Thread(target=run_conversion_job, args=(job_id, url, quality), daemon=True)
        t.start()
        self._send_json({"job_id": job_id}, status=202)


def main():
    port = int(os.environ.get("PORT", "8080"))
    host = os.environ.get("HOST", "0.0.0.0")
    srv = ThreadingHTTPServer((host, port), MiniAppHandler)
    print(f"Prezi -> PDF Instant Mini-App pronta su http://localhost:{port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()

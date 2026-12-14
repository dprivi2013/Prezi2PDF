#!/usr/bin/env python3
"""
Web server for the Prezi -> PDF Instant Android Mini-App.
Embeddable in Notion (/embed) and Google Sites, or opened directly via link with zero install.
"""
import json
import os
import shutil
import tempfile
import threading
import time
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prezi_engine import convert_prezi_to_pdf, validate_and_normalize_prezi_url

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_INDEX = (
    os.path.join(BASE_DIR, "index.html")
    if os.path.exists(os.path.join(BASE_DIR, "index.html"))
    else os.path.join(BASE_DIR, "static", "index.html")
)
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

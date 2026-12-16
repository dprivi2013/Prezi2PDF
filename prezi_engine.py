#!/usr/bin/env python3
"""
Core Prezi-to-PDF conversion engine (Headless Chromium CDP + Lossless DCTDecode PDF).
Zero external Python dependencies — runs on macOS and Linux/Docker out of the box.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.request
from urllib.parse import urlparse

IGNORE_NET_PATTERNS = (
    "stripe.com",
    "cookieyes",
    "google-analytics",
    "googletagmanager",
    "sentry.io",
    "datadog",
    "segment.",
    "hotjar",
    "doubleclick",
    "facebook.",
    "/log/",
    "analytics",
    "telemetry",
)


def find_chrome_binary() -> str:
    env_bin = os.environ.get("CHROME_BIN")
    if env_bin and os.path.exists(env_bin):
        return env_bin
    candidates = [
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/google-chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    found = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
    if found:
        return found
    raise RuntimeError("Chromium / Google Chrome binary not found. Set CHROME_BIN.")


def detect_total_ram_mb() -> int:
    try:
        if os.path.exists("/sys/fs/cgroup/memory.max"):
            val = open("/sys/fs/cgroup/memory.max").read().strip()
            if val.isdigit():
                mb = int(val) // (1024 * 1024)
                if 64 <= mb <= 1048576:
                    return mb
        if os.path.exists("/proc/meminfo"):
            for line in open("/proc/meminfo"):
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return kb // 1024
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and page_size > 0:
            return (pages * page_size) // (1024 * 1024)
    except Exception:
        pass
    return 2048


def validate_and_normalize_prezi_url(raw_url: str) -> tuple[str, str]:
    raw_url = (raw_url or "").strip()
    if not raw_url:
        raise ValueError("Inserisci un link Prezi valido.")
    if not raw_url.startswith(("http://", "https://")):
        raw_url = "https://" + raw_url
    u = urlparse(raw_url)
    host = (u.hostname or "").lower()
    if not (host == "prezi.com" or host.endswith(".prezi.com")):
        raise ValueError("Il link deve appartenere a prezi.com (es. https://prezi.com/view/...).")
    m = re.search(r"/(?:view|p|v)/([A-Za-z0-9_-]{6,64})", u.path)
    if not m:
        raise ValueError("Formato link Prezi non riconosciuto. Usa un link del tipo https://prezi.com/view/CODICE/")
    pres_id = m.group(1)
    embed_url = f"https://prezi.com/view/{pres_id}/embed/"
    if u.query:
        embed_url += f"?{u.query}"
    return pres_id, embed_url


def sanitize_filename(title: str, fallback: str = "Presentazione_Prezi") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "-", (title or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._- ")
    return (cleaned[:80] if cleaned else fallback) + ".pdf"


def get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class CDPClient:
    def __init__(self, ws_url: str):
        u = urlparse(ws_url)
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or 9222
        self.path = u.path + (("?" + u.query) if u.query else "")
        self.sock = socket.create_connection((self.host, self.port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake closed early")
            buf += chunk
        header, self.extra = buf.split(b"\r\n\r\n", 1)
        if b"101" not in header.splitlines()[0]:
            raise RuntimeError(f"Handshake failed: {header!r}")
        self.msg_id = 0
        self.in_flight = {}
        self.last_net_activity = time.time()

    def _recv_exact(self, n: int) -> bytes:
        out = b""
        if self.extra:
            take = min(len(self.extra), n)
            out += self.extra[:take]
            self.extra = self.extra[take:]
        while len(out) < n:
            chunk = self.sock.recv(min(65536, n - len(out)))
            if not chunk:
                raise RuntimeError("Socket closed")
            out += chunk
        return out

    def recv_frame(self) -> str:
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise RuntimeError("WebSocket closed by peer")
            elif opcode == 0x9:
                self.send_raw(payload, opcode=0xA)
                continue
            elif opcode in (0x1, 0x2):
                return payload.decode("utf-8")

    def send_raw(self, payload_bytes: bytes, opcode: int = 0x1):
        mask = os.urandom(4)
        header = bytearray([0x80 | opcode])
        n = len(payload_bytes)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload_bytes))
        self.sock.sendall(bytes(header) + masked)

    def _handle_event(self, data: dict):
        method = data.get("method", "")
        params = data.get("params", {})
        now = time.time()
        if method == "Network.requestWillBeSent":
            req_id = params.get("requestId")
            url = params.get("request", {}).get("url", "")
            if url.startswith("data:") or any(p in url.lower() for p in IGNORE_NET_PATTERNS):
                return
            if req_id:
                self.in_flight[req_id] = (now, url)
                self.last_net_activity = now
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            req_id = params.get("requestId")
            if req_id and req_id in self.in_flight:
                self.in_flight.pop(req_id, None)
                self.last_net_activity = now

    def pump_events(self, duration: float):
        end_t = time.time() + duration
        old_timeout = self.sock.gettimeout()
        try:
            while True:
                rem = end_t - time.time()
                if rem <= 0 and not self.extra:
                    break
                self.sock.settimeout(max(0.05, min(0.2, rem if rem > 0 else 0.05)))
                try:
                    raw = self.recv_frame()
                    self.sock.settimeout(30)
                    data = json.loads(raw)
                    if "id" not in data:
                        self._handle_event(data)
                except socket.timeout:
                    if time.time() >= end_t:
                        break
        finally:
            self.sock.settimeout(old_timeout)

    def active_requests(self) -> dict:
        now = time.time()
        stale = [k for k, (ts, _) in self.in_flight.items() if now - ts > 10.0]
        for k in stale:
            self.in_flight.pop(k, None)
        return self.in_flight

    def call(self, method: str, params: dict = None) -> dict:
        self.msg_id += 1
        cid = self.msg_id
        msg = json.dumps({"id": cid, "method": method, "params": params or {}}).encode("utf-8")
        self.send_raw(msg)
        while True:
            raw = self.recv_frame()
            data = json.loads(raw)
            if data.get("id") == cid:
                if "error" in data:
                    raise RuntimeError(f"CDP error in {method}: {data['error']}")
                return data.get("result", {})
            elif "id" not in data:
                self._handle_event(data)

    def eval_js(self, expr: str):
        res = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def press_key(self, key: str, code: str, vk: int):
        for ev in ("rawKeyDown", "keyUp"):
            self.call(
                "Input.dispatchKeyEvent",
                {
                    "type": ev,
                    "key": key,
                    "code": code,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                },
            )

    def click(self, x: int, y: int):
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        self.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
        self.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})

    def screenshot_jpeg(self, quality: int = 90) -> bytes:
        shot = self.call("Page.captureScreenshot", {"format": "jpeg", "quality": quality})
        return base64.b64decode(shot["data"])

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def get_jpeg_dimensions(data: bytes):
    if data[:2] != b"\xff\xd8":
        raise ValueError("Not a JPEG file")
    i = 2
    n = len(data)
    while i < n:
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
            continue
        seg_len = struct.unpack(">H", data[i : i + 2])[0]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            precision = data[i + 2]
            height, width = struct.unpack(">HH", data[i + 3 : i + 7])
            components = data[i + 7]
            return width, height, components, precision
        i += seg_len
    raise ValueError("Could not parse JPEG SOF header")


def build_lossless_pdf(slides: list[tuple[bytes, bool]], output_pdf_path: str, title: str, crop_bottom_px: int):
    """
    slides: list of (jpeg_bytes, is_top_left_quadrant)
    """
    objects = []

    def add_obj(content: bytes) -> int:
        objects.append(content)
        return len(objects)

    catalog_id = add_obj(b"")
    pages_id = add_obj(b"")

    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    info_id = add_obj(
        f"<< /Title ({esc(title)}) /Creator (Prezi2PDF Instant Mini-App) /Producer (PurePython Lossless DCTDecode PDF) >>".encode(
            "latin-1", "replace"
        )
    )

    page_ids = []
    for jpg, is_quadrant in slides:
        w, h, comps, bpc = get_jpeg_dimensions(jpg)
        cs = "/DeviceRGB" if comps == 3 else ("/DeviceGray" if comps == 1 else "/DeviceCMYK")

        pt_w = 960.0
        scale = pt_w / float(w)
        full_pt_h = round(h * scale, 4)
        crop_pt_bottom = round(crop_bottom_px * scale, 4) if crop_bottom_px > 0 else 0.0
        visible_pt_h = round(full_pt_h - crop_pt_bottom, 4)

        img_header = (
            f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
            f"/ColorSpace {cs} /BitsPerComponent {bpc} /Filter /DCTDecode /Length {len(jpg)} >>\nstream\n"
        ).encode("ascii")
        img_id = add_obj(img_header + jpg + b"\nendstream")

        if is_quadrant:
            draw_w = round(2.0 * pt_w, 4)
            draw_h = round(2.0 * full_pt_h, 4)
            shift_y = round(visible_pt_h - draw_h, 4)
            content_stream = (
                f"q 0 0 {pt_w} {visible_pt_h} re W n {draw_w} 0 0 {draw_h} 0 {shift_y} cm /Im0 Do Q"
            ).encode("ascii")
        else:
            content_stream = (
                f"q 0 0 {pt_w} {visible_pt_h} re W n {pt_w} 0 0 {full_pt_h} 0 -{crop_pt_bottom} cm /Im0 Do Q"
            ).encode("ascii")

        content_id = add_obj(
            f"<< /Length {len(content_stream)} >>\nstream\n".encode("ascii") + content_stream + b"\nendstream"
        )

        page_obj = (
            f"<< /Type /Page /Parent {pages_id} 0 R "
            f"/MediaBox [0 0 {pt_w} {visible_pt_h}] "
            f"/CropBox [0 0 {pt_w} {visible_pt_h}] "
            f"/Resources << /XObject << /Im0 {img_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")
        page_ids.append(add_obj(page_obj))

    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids_str}] /Count {len(page_ids)} >>".encode("ascii")
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R /PageLayout /SinglePage >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for obj_idx, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{obj_idx} 0 obj\n".encode("ascii"))
        out.extend(obj)
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    out.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R /Info {info_id} 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )

    with open(output_pdf_path, "wb") as f:
        f.write(out)


def _get_player_state(cdp: CDPClient) -> dict:
    raw = cdp.eval_js("""(() => {
        const nextBtn = document.querySelector('button.webgl-viewer-navbar-button-next');
        const prog = document.querySelector('.webgl-viewer-navbar-progress-foreground');
        const bg = document.querySelector('.webgl-viewer-navbar-progress-container');
        const canvas = document.querySelector('canvas');
        // Check if an active video iframe occupies only the 1x quadrant while dpr=2
        let isQuadrantIframe = false;
        const iframes = Array.from(document.querySelectorAll('#webgl-viewer-app iframe, .next-webgl-viewer-container iframe'));
        for (const f of iframes) {
            const r = f.getBoundingClientRect();
            if (r.width > 400 && r.width <= 1020 && r.height > 200 && r.height <= 600 && window.devicePixelRatio > 1.5) {
                isQuadrantIframe = true;
            }
        }
        let pct = 0;
        if (prog && bg) {
            const pw = parseFloat(prog.style.width || '0');
            const bw = bg.getBoundingClientRect().width || 1920;
            if (bw > 0 && pw >= 0) {
                pct = Math.min(100, Math.round((pw / bw) * 100));
            }
        }
        return JSON.stringify({
            nextExists: !!nextBtn,
            nextDisabled: nextBtn ? !!(nextBtn.disabled || nextBtn.hasAttribute('disabled')) : null,
            progressStyle: prog ? (prog.getAttribute('style') || '') : '',
            progressPct: pct,
            cw: canvas ? canvas.width : 0,
            ch: canvas ? canvas.height : 0,
            isQuadrantIframe
        });
    })()""")
    return json.loads(raw)


def _wait_until_settled(cdp: CDPClient, quality: int, min_wait: float = 1.7, max_wait: float = 13.0) -> bytes:
    t0 = time.time()
    cdp.pump_events(min_wait)
    prev_img = None
    stable_count = 0
    net_quiet_since = None

    while time.time() - t0 < max_wait:
        cdp.pump_events(0.45)
        active = cdp.active_requests()
        now = time.time()

        if len(active) > 0 or (now - cdp.last_net_activity) < 0.65:
            net_quiet_since = None
            prev_img = None
            stable_count = 0
            continue

        if net_quiet_since is None:
            net_quiet_since = now

        cur_img = cdp.screenshot_jpeg(quality=quality)
        if prev_img is not None:
            if cur_img == prev_img:
                return cur_img
            if (now - net_quiet_since) > 4.2 and abs(len(cur_img) - len(prev_img)) <= max(150, int(0.0003 * len(cur_img))):
                stable_count += 1
                if stable_count >= 2:
                    return cur_img
            else:
                stable_count = 0
        prev_img = cur_img

    return cdp.screenshot_jpeg(quality=quality)


def convert_prezi_to_pdf(raw_url: str, output_dir: str, quality_mode: str = "auto", on_progress=None) -> dict:
    """
    Runs headless Chromium on raw_url, captures all Prezi slides, and writes the final PDF into output_dir.
    Calls on_progress(dict) on every state update.
    """
    def emit(stage: str, message: str, pct: int = 0, slide_count: int = 0, preview_bytes: bytes = None, title: str = ""):
        if on_progress:
            on_progress(
                {
                    "stage": stage,
                    "message": message,
                    "percent": pct,
                    "slides": slide_count,
                    "preview": preview_bytes,
                    "title": title,
                }
            )

    pres_id, embed_url = validate_and_normalize_prezi_url(raw_url)
    chrome_bin = find_chrome_binary()
    ram_mb = detect_total_ram_mb()

    if quality_mode == "4k":
        dpr = 2
    elif quality_mode == "hd":
        dpr = 1
    else:
        # Auto: 4K Retina when >= 1200 MB RAM, Full HD 1080p on 512MB-1GB free cloud containers
        dpr = 2 if ram_mb >= 1200 else 1

    jpeg_quality = 91 if dpr == 2 else 92
    port = get_free_port()
    user_dir = tempfile.mkdtemp(prefix=f"prezi_chrome_{port}_")

    emit("starting", "Avvio motore grafico Chromium...", pct=3)

    chrome_args = [
        chrome_bin,
        "--headless=new",
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={user_dir}",
        "--window-size=1920,1080",
        f"--force-device-scale-factor={dpr}",
        "--hide-scrollbars",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-dev-shm-usage",
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--enable-webgl",
        "--ignore-gpu-blocklist",
        "--use-gl=angle",
        embed_url,
    ]
    if ram_mb < 1200:
        chrome_args.insert(-1, "--js-flags=--max-old-space-size=256")

    proc = subprocess.Popen(chrome_args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    try:
        ws_url = None
        for _ in range(40):
            if proc.poll() is not None:
                raise RuntimeError(f"Chromium terminato prematuramente (codice {proc.returncode}).")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                    for t in targets:
                        if t.get("type") == "page":
                            ws_url = t["webSocketDebuggerUrl"]
                            break
                if ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.4)

        if not ws_url:
            raise RuntimeError("Impossibile connettersi a Chromium DevTools.")

        cdp = CDPClient(ws_url)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Network.enable")
        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1920, "height": 1080, "deviceScaleFactor": dpr, "mobile": False},
        )

        emit("loading", "Apertura presentazione Prezi...", pct=7)
        found_present = False
        for _ in range(50):
            found_present = bool(cdp.eval_js("""!!document.querySelector('.viewer-common-info-overlay-button-filled')"""))
            if found_present:
                break
            cdp.pump_events(0.5)

        title = cdp.eval_js("document.title || ''") or ""
        title = re.sub(r"\s*\|\s*Prezi\s*$", "", title, flags=re.I).strip() or f"Prezi_{pres_id}"

        emit("loading", f'Caricamento canvas WebGL: "{title}"...', pct=10, title=title)
        cdp.eval_js("""document.querySelector('.viewer-common-info-overlay-button-filled')?.click()""")
        cdp.click(960, 480)

        mounted = False
        for _ in range(55):
            st = _get_player_state(cdp)
            overlay = cdp.eval_js("""!!document.querySelector('.viewer-common-info-overlay')""")
            if st["cw"] > 800 and st["nextExists"] and not overlay:
                mounted = True
                break
            cdp.pump_events(1.0)

        if not mounted:
            raise RuntimeError("La presentazione Prezi non si è caricata o richiede accesso privato.")

        cdp.eval_js("""(() => {
            const style = document.createElement('style');
            style.id = 'clean-prezi-export-css';
            style.textContent = `
                .referral-popup,
                [data-lookup="view-page-referral-popup"],
                #cookieyes-container,
                .cky-consent-container,
                .viewer-common-info-overlay,
                .webgl-viewer-on-screen-navigation,
                .webgl-viewer-navbar-container {
                    position: fixed !important;
                    bottom: -600px !important;
                    right: -600px !important;
                    height: 0px !important;
                    opacity: 0 !important;
                    pointer-events: none !important;
                    z-index: -9999 !important;
                }
            `;
            document.head.appendChild(style);
            window.dispatchEvent(new Event('resize'));
        })()""")

        slides: list[tuple[bytes, bool]] = []
        img0 = _wait_until_settled(cdp, quality=jpeg_quality, min_wait=3.2, max_wait=18.0)
        st0 = _get_player_state(cdp)
        slides.append((img0, False))
        emit("capturing", "Slide 1 acquisita (panoramica iniziale)", pct=14, slide_count=1, preview_bytes=img0, title=title)

        prev_slide_bytes = img0
        canvas_ch = st0["ch"] or (1046 * dpr)
        max_steps = 250

        for step in range(1, max_steps + 1):
            st_before = _get_player_state(cdp)
            if st_before["nextDisabled"]:
                break

            cdp.eval_js("""document.querySelector('button.webgl-viewer-navbar-button-next')?.click()""")
            cdp.pump_events(0.5)
            st_check = _get_player_state(cdp)
            if st_check["progressStyle"] == st_before["progressStyle"] and not st_check["nextDisabled"]:
                cdp.press_key("ArrowRight", "ArrowRight", 39)

            img = _wait_until_settled(cdp, quality=jpeg_quality, min_wait=1.7, max_wait=14.0)
            st_after = _get_player_state(cdp)

            if img == prev_slide_bytes and st_after["progressStyle"] == st_before["progressStyle"]:
                break

            is_quad = bool(st_after.get("isQuadrantIframe")) and dpr == 2
            slides.append((img, is_quad))
            prev_slide_bytes = img
            if st_after["ch"]:
                canvas_ch = st_after["ch"]

            # Estimate overall % from Prezi's navbar progress bar (mapped into 14%..92%)
            bar_pct = st_after.get("progressPct") or min(95, step * 3)
            overall_pct = min(92, max(15, 14 + int(bar_pct * 0.78)))
            emit(
                "capturing",
                f"Slide {len(slides)} acquisita...",
                pct=overall_pct,
                slide_count=len(slides),
                preview_bytes=img,
                title=title,
            )

            if st_after["nextDisabled"] or st_after["nextDisabled"] is None:
                break

        cdp.close()

        emit("compiling", f"Compilazione PDF lossless ({len(slides)} pagine)...", pct=95, slide_count=len(slides), title=title)
        full_screenshot_h = 1080 * dpr
        crop_bottom_px = max(0, full_screenshot_h - canvas_ch)

        filename = sanitize_filename(title, fallback=f"Prezi_{pres_id}")
        os.makedirs(output_dir, exist_ok=True)
        pdf_path = os.path.join(output_dir, filename)
        build_lossless_pdf(slides, pdf_path, title=title, crop_bottom_px=crop_bottom_px)

        size_mb = round(os.path.getsize(pdf_path) / (1024 * 1024), 2)
        emit("done", f"PDF pronto! ({len(slides)} pagine, {size_mb} MB)", pct=100, slide_count=len(slides), title=title)
        return {
            "pdf_path": pdf_path,
            "filename": filename,
            "title": title,
            "pages": len(slides),
            "size_mb": size_mb,
            "resolution": "4K Retina" if dpr == 2 else "Full HD 1080p",
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        shutil.rmtree(user_dir, ignore_errors=True)

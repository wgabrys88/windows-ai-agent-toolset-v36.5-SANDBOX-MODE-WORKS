import json, queue, threading, time, webbrowser, subprocess, sys, re
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

HOST, PORT, UP_HOST, UP_PORT, UP_TIMEOUT = "0.0.0.0", 1234, "127.0.0.1", 1235, 300
HTML_PATH = Path(__file__).with_name("panel.html")
MAIN_PY = Path(__file__).with_name("main.py")
upstream_url = f"http://{UP_HOST}:{UP_PORT}/v1/chat/completions"

edited_request: queue.Queue[str] = queue.Queue(maxsize=1)
edited_response: queue.Queue[str] = queue.Queue(maxsize=1)
sse_clients: list[queue.Queue[str]] = []
sse_lock = threading.Lock()
turn_counter = 0

def broadcast(event: str, data: dict) -> None:
    p = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
    with sse_lock:
        dead = [q for q in sse_clients if _try_put(q, p)]
        for q in dead:
            sse_clients.remove(q)

def _try_put(q, p):
    try: q.put_nowait(p); return False
    except queue.Full: return True

def drain(q):
    while not q.empty():
        try: q.get_nowait()
        except queue.Empty: break

B64_PNG_PREFIX = "data:image/png;base64,"
B64_JPG_PREFIX = "data:image/jpeg;base64,"

def extract_display(body):
    msgs, model, ss, story = body.get("messages", []), body.get("model", ""), "", ""
    for m in msgs:
        if m.get("role") != "user": continue
        c = m.get("content", "")
        if isinstance(c, list):
            for p in c:
                if not isinstance(p, dict): continue
                if p.get("type") == "text": story = p.get("text", "")
                elif p.get("type") == "image_url":
                    u = p.get("image_url", {}).get("url", "")
                    for pfx in (B64_PNG_PREFIX, B64_JPG_PREFIX):
                        if u.startswith(pfx): ss = u[len(pfx):]; break
        elif isinstance(c, str): story = c
    return {"model": model, "story": story, "screenshot_b64": ss}

def strip_b64_from_body(raw_str):
    return re.sub(r'data:image/[a-z]+;base64,[A-Za-z0-9+/=]+', '<IMAGE_ON_CANVAS>', raw_str)

def inject_b64_into_body(body_str, b64, original_raw):
    m = re.search(r'data:image/(png|jpeg);base64,', original_raw)
    prefix = "data:image/png;base64," if not m else m.group(0)
    return body_str.replace("<IMAGE_ON_CANVAS>", prefix + b64)

def forward_upstream(body_str):
    raw = body_str.encode("utf-8")
    req = Request(upstream_url, data=raw, headers={"Content-Type": "application/json", "Content-Length": str(len(raw))}, method="POST")
    try:
        with urlopen(req, timeout=UP_TIMEOUT) as r: return r.status, r.read().decode("utf-8")
    except HTTPError as e: return e.code, e.read().decode("utf-8", errors="replace")
    except URLError as e: return 502, json.dumps({"error": f"upstream failed: {e.reason}"})
    except Exception as e: return 502, json.dumps({"error": str(e)})

class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        m = fmt % a
        if "/v1/" in m or "error" in m.lower(): print(f"  [HTTP] {m}")

    def do_GET(self):
        p = urlparse(self.path).path
        if p == "/events": return self._sse()
        self._html()

    def do_POST(self):
        p = urlparse(self.path).path
        routes = {"/v1/chat/completions": self._completions, "/forward_request": self._fwd_req,
                  "/forward_response": self._fwd_resp, "/skip_upstream": self._skip}
        handler = routes.get(p)
        if handler: return handler()
        self.send_response(404); self.end_headers()

    def _completions(self):
        global turn_counter
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try: body = json.loads(raw)
        except json.JSONDecodeError: return self._json(400, {"error": "bad json"})
        turn_counter += 1
        raw_str = raw.decode("utf-8")
        d = extract_display(body)
        drain(edited_request); drain(edited_response)
        stripped = strip_b64_from_body(raw_str)
        broadcast("incoming_request", {
            "turn": turn_counter, "model": d["model"], "story": d["story"],
            "screenshot_b64": d["screenshot_b64"], "raw_body_stripped": stripped
        })
        print(f"  [T{turn_counter}] Request intercepted, waiting for browser...")
        edited = edited_request.get()
        try:
            sig = json.loads(edited)
            if sig.get("__skip"):
                mc = sig.get("content", "")
                print(f"  [T{turn_counter}] Manual response ({len(mc)}c)")
                resp = {"id": f"franz-{turn_counter}", "object": "chat.completion", "created": int(time.time()),
                        "model": d["model"] or "human", "choices": [{"index": 0, "message": {"role": "assistant", "content": mc}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
                self._json(200, resp)
                broadcast("turn_complete", {"turn": turn_counter, "mode": "manual"}); return
        except (json.JSONDecodeError, AttributeError): pass
        try:
            edit_data = json.loads(edited)
            edited_body_stripped = edit_data.get("raw_body_stripped", stripped)
            canvas_b64 = edit_data.get("canvas_b64", d["screenshot_b64"])
        except (json.JSONDecodeError, AttributeError):
            edited_body_stripped = edited
            canvas_b64 = d["screenshot_b64"]
        final_body = inject_b64_into_body(edited_body_stripped, canvas_b64, raw_str)
        broadcast("forwarding", {"turn": turn_counter})
        print(f"  [T{turn_counter}] Forwarding to upstream...")
        sc, up_resp = forward_upstream(final_body)
        print(f"  [T{turn_counter}] Upstream HTTP {sc} ({len(up_resp)}c)")
        ac = ""
        try:
            ro = json.loads(up_resp)
            ch = ro.get("choices", [])
            if ch: ac = ch[0].get("message", {}).get("content", "")
        except: pass
        broadcast("incoming_response", {"turn": turn_counter, "status": sc, "assistant_content": ac, "raw_body": up_resp})
        print(f"  [T{turn_counter}] Response intercepted, waiting for browser...")
        final = edited_response.get()
        print(f"  [T{turn_counter}] Returning to main.py ({len(final)}c)")
        p = final.encode("utf-8")
        self.send_response(sc); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(p))); self.end_headers(); self.wfile.write(p)
        broadcast("turn_complete", {"turn": turn_counter, "mode": "proxy"})

    def _fwd_req(self):
        b = self._read_json(); edited_request.put(json.dumps(b)); self._json(200, {"ok": True})
    def _fwd_resp(self):
        b = self._read_json(); edited_response.put(b.get("raw_body", "{}")); self._json(200, {"ok": True})
    def _skip(self):
        b = self._read_json()
        edited_request.put(json.dumps({"__skip": True, "content": b.get("content", "")}))
        self._json(200, {"ok": True})

    def _read_json(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n)) if n else {}

    def _html(self):
        try: p = HTML_PATH.read_bytes()
        except FileNotFoundError:
            e = f"panel.html not found at {HTML_PATH}".encode(); self.send_response(500)
            self.send_header("Content-Type","text/plain"); self.send_header("Content-Length",str(len(e)))
            self.end_headers(); self.wfile.write(e); return
        self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8")
        self.send_header("Content-Length",str(len(p))); self.send_header("Cache-Control","no-cache")
        self.end_headers(); self.wfile.write(p)

    def _sse(self):
        self.send_response(200)
        for k, v in [("Content-Type","text/event-stream"),("Cache-Control","no-cache"),
                      ("Connection","keep-alive"),("Access-Control-Allow-Origin","*")]:
            self.send_header(k, v)
        self.end_headers()
        q: queue.Queue[str] = queue.Queue(maxsize=100)
        with sse_lock: sse_clients.append(q)
        try:
            while True:
                try:
                    d = q.get(timeout=15); self.wfile.write(d.encode("utf-8")); self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b"event: ping\ndata: {}\n\n"); self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError): pass
        finally:
            with sse_lock:
                if q in sse_clients: sse_clients.remove(q)

    def _json(self, s, o):
        p = json.dumps(o, ensure_ascii=False).encode("utf-8"); self.send_response(s)
        self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(p)))
        self.end_headers(); self.wfile.write(p)

class Server(HTTPServer):
    def process_request(self, req, addr):
        threading.Thread(target=self._t, args=(req, addr), daemon=True).start()
    def _t(self, req, addr):
        try: self.finish_request(req, addr)
        except: self.handle_error(req, addr)
        finally: self.shutdown_request(req)

def launch_main():
    if not MAIN_PY.is_file():
        print(f"  WARNING: {MAIN_PY} not found, skipping auto-launch"); return
    print(f"  Launching {MAIN_PY}...")
    subprocess.Popen([sys.executable, str(MAIN_PY)], cwd=str(MAIN_PY.parent))

def main():
    if not HTML_PATH.is_file(): print(f"ERROR: {HTML_PATH} not found"); raise SystemExit(1)
    srv = Server((HOST, PORT), H)
    url = f"http://localhost:{PORT}"
    print(f"\n  FRANZ MITM Debug Panel")
    print(f"  Proxy:    {url}")
    print(f"  Upstream: http://{UP_HOST}:{UP_PORT}")
    print(f"  Ctrl+C to stop\n")
    try: threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    except: pass
    threading.Timer(2.0, launch_main).start()
    try: srv.serve_forever()
    except KeyboardInterrupt: print("\nStopped."); srv.server_close()

if __name__ == "__main__": main()

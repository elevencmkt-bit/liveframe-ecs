"""Stands in for the Quo (ex-OpenPhone) messages API: POST /v1/messages, Authorization: <key>."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

QUO_KEY = "quo_test_" + "q" * 24


class FakeQuo:
    def __init__(self):
        self.sent: list[dict] = []
        self.fail_next = 0
        quo = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
                if self.headers.get("authorization") != QUO_KEY:
                    code, out = 401, {"message": "Unauthorized"}
                elif quo.fail_next:
                    quo.fail_next -= 1
                    code, out = 500, {"message": "temporary"}
                else:
                    quo.sent.append(body)
                    code, out = 202, {"data": {"id": f"AC{len(quo.sent)}", "status": "queued"}}
                raw = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1/messages"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

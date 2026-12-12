"""Bounded HTTP transport for the isolated guest's WineBot qualification client."""

import json
import urllib.error
import urllib.request

MAX_BODY = 1048576


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate response key")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError("non-finite response constant")


def request(path, token, body=None, *, port=8000, timeout=30):
    if (not path.startswith("/") or path.startswith("//") or "#" in path
            or any(ord(char) < 33 or ord(char) > 126 for char in path)):
        raise ValueError("invalid loopback request path")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid loopback port")
    headers = {"X-API-Key": token} if token else {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    query = urllib.request.Request(
        f"http://127.0.0.1:{port}" + path,
        data=None if body is None else json.dumps(body, allow_nan=False).encode(),
        headers=headers,
    )
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with client.open(query, timeout=timeout) as response:
            if response.status != 200:
                return response.status, None
            raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise ValueError("response exceeds qualification limit")
            value = json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)
            if not isinstance(value, dict):
                raise ValueError("response is not an object")
            return response.status, value
    except urllib.error.HTTPError as error:
        with error:
            return error.code, None


def self_test():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    seen = []
    responses = {
        "/ok": (200, b'{"ready":true}'),
        "/created": (201, b'{"ready":true}'),
        "/deny": (403, b'not-json'),
        "/stop": (423, b'not-json'),
        "/redirect": (302, b''),
        "/target": (200, b'{"ready":true}'),
        "/array": (200, b'[]'),
        "/duplicate": (200, b'{"ready":false,"ready":true}'),
        "/nan": (200, b'{"ready":NaN}'),
        "/malformed": (200, b'{'),
        "/oversize": (200, b'{"ready":true}' + b' ' * MAX_BODY + b'x'),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("X-API-Key")))
            status, data = responses[self.path]
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/target")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers.get("X-API-Key"), json.loads(data)))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    count = 0

    def check(condition):
        nonlocal count
        if not condition:
            raise ValueError("synthetic transport control failed")
        count += 1

    try:
        def get(path, token="synthetic-test"):
            return request(path, token, port=server.server_port, timeout=2)

        check(get("/ok") == (200, {"ready": True}))
        check(get("/ok", None) == (200, {"ready": True}) and seen[-1] == ("/ok", None))
        for path, code in (("/created", 201), ("/deny", 403), ("/stop", 423), ("/redirect", 302)):
            check(get(path) == (code, None))
        check(not any(item[0] == "/target" for item in seen))
        check(request("/input/key", "synthetic-test", {"keys": "fixture"},
                      port=server.server_port, timeout=2) == (200, {})
              and seen[-1] == ("/input/key", "synthetic-test", {"keys": "fixture"}))
        for path in ("/array", "/duplicate", "/nan", "/malformed", "/oversize", "//target", "/ok#x", "/a\nb"):
            try:
                get(path)
            except ValueError:
                check(True)
            else:
                raise ValueError("invalid transport control accepted")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    print(f"WB_SERVICE_HTTP_SELF_TEST count={count} scope=synthetic")


if __name__ == "__main__":
    import sys

    if sys.argv[1:] != ["--self-test"]:
        raise SystemExit(2)
    self_test()

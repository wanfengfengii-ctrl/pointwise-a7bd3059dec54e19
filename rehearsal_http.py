import argparse
import json
import selectors
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException, RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from records.service import create_server


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    content_type: str

    def document(self):
        return json.loads(self.body)


def _exchange(port, method, path, body=None):
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body, {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            return Response(response.status, response.read(), response.getheader("Content-Type", "application/json"))
    finally:
        connection.close()


def call(port, method, path, document=None):
    body = None if document is None else json.dumps(document, ensure_ascii=False).encode("utf-8")
    return _exchange(port, method, path, body)


@dataclass
class Rule:
    method: str
    path: str
    drop: bool
    replay: Response | None
    done: threading.Event = field(default_factory=threading.Event)
    result: Response | None = None


class Relay:
    def __init__(self, target=None):
        self._target = target
        self._rule = None
        self._lock = threading.Lock()
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else None
                response = relay._forward(self.command, self.path, body)
                if response is None:
                    self.close_connection = True
                    return
                self.send_response(response.status)
                self.send_header("Content-Type", response.content_type)
                self.send_header("Content-Length", str(len(response.body)))
                self.end_headers()
                try:
                    self.wfile.write(response.body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_POST = do_GET

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        self._worker = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02})

    def __enter__(self):
        self._worker.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._worker.join()

    def retarget(self, port):
        with self._lock:
            self._target = port

    def arm(self, method, path, *, drop=False, replay=None):
        with self._lock:
            if self._rule is not None:
                raise RuntimeError("a relay rule is already armed")
            self._rule = Rule(method, path, drop, replay)
            return self._rule

    def _forward(self, method, path, body):
        with self._lock:
            target = self._target
            rule = self._rule
            if rule and (rule.method, rule.path) == (method, path):
                self._rule = None
            else:
                rule = None
        response = rule.replay if rule else None
        if response is None:
            try:
                if target is None:
                    raise ConnectionError("relay has no upstream")
                response = _exchange(target, method, path, body)
            except (OSError, HTTPException):
                response = Response(503, b"{\"error\":\"upstream_unavailable\"}", "application/json")
        if rule:
            rule.result = response
            rule.done.set()
            if rule.drop:
                return None
        return response


class ServiceProcess:
    def __init__(self, argv):
        self.argv = argv
        self.process = None
        self.port = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()

    def start(self):
        if self.process is not None:
            raise RuntimeError("service already started")
        self.process = subprocess.Popen(self.argv, stdout=subprocess.PIPE)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.process.stdout, selectors.EVENT_READ)
                if not selector.select(timeout=8):
                    raise RuntimeError("no service address on stdout")
            address = urlsplit(self.process.stdout.readline().decode("utf-8").strip())
            if address.scheme != "http" or address.hostname != "127.0.0.1" or not address.port:
                raise RuntimeError("expected the service loopback address on stdout")
            self.port = address.port
        except BaseException:
            self.stop()
            raise

    def stop(self):
        process, self.process = self.process, None
        self.port = None
        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            finally:
                process.stdout.close()


def serve(args):
    with create_server(args.db, port=args.port, desk_url=args.desk,
                       read_policy=args.read_policy) as server:
        class Handler(server.RequestHandlerClass):
            def do_GET(self):
                if self.path == "/health":
                    self._respond(200, {"status": "ready"})
                    return
                super().do_GET()

        server.RequestHandlerClass = Handler
        print(f"http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def expect(response, status):
    if response.status != status:
        raise AssertionError(f"expected HTTP {status}, got {response}")
    return response.document()


def fixture_check():
    script = "practice"
    current = f"/revisions/{script}/current"
    scenes = [{"scene": "I", "lines": [{"role": role, "text": text}
                                       for role, text in zip("甲乙甲", "ABC")]},
              {"scene": "II", "lines": []}]
    with tempfile.TemporaryDirectory() as directory:
        argv = [sys.executable, "-B", str(Path(__file__).resolve()), "serve",
                "--db", str(Path(directory) / "publisher.sqlite3"), "--port", "0"]
        with ServiceProcess(argv) as service, Relay(service.port) as relay:
            expect(call(relay.port, "GET", "/health"), 200)
            expect(call(relay.port, "POST", "/import", {"script": script, "scenes": scenes}), 200)
            expect(call(relay.port, "POST", "/publish", {"script": script, "base": None, "actions": []}), 200)
            page = expect(call(relay.port, "POST", "/issue", {"round": "table", "script": script,
                                                             "revision": 1, "scene": "I"}), 200)
            page_id = page["page"]
            review = {"request_id": "ordinary-ab", "page": page_id, "positions": [1, 2]}
            lost = relay.arm("POST", "/review", drop=True)
            try:
                call(relay.port, "POST", "/review", review)
            except RemoteDisconnected:
                pass
            else:
                raise AssertionError("review response reached the client")
            assert lost.done.wait(2)
            first = expect(lost.result, 200)
            assert first["applicable"] is True
            service.stop()
            relay.retarget(None)
            expect(call(relay.port, "GET", current), 503)
            service.start()
            relay.retarget(service.port)
            assert expect(call(relay.port, "POST", "/review", review), 200) == first
            earlier = relay.arm("GET", current)
            assert expect(call(relay.port, "GET", current), 200)["revision"] == 1
            edit = {"op": "delete", "scene": "I", "start": 3, "count": 1}
            published = expect(call(relay.port, "POST", "/publish", {"script": script, "base": 1,
                                                                    "actions": [edit]}), 200)
            assert earlier.done.wait(2)
            relay.arm("GET", current, replay=earlier.result)
            assert expect(call(relay.port, "GET", current), 200)["revision"] == 1
            head = expect(call(relay.port, "GET", current), 200)["revision"]
            lines = expect(call(relay.port, "GET", f"/pages/{page_id}"), 200)["lines"]
            texts = [line["text"] for line in lines]
            assert (published["revision"], head, texts) == (2, 2, ["A", "B", "C"])
            print(json.dumps({"published": published, "head": head, "fixed_page": texts,
                              "ordinary_review": first}, ensure_ascii=False, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description="Launch the rehearsal API or exercise its HTTP fixture")
    commands = parser.add_subparsers(dest="command", required=True)
    launch = commands.add_parser("serve")
    launch.add_argument("--host", choices=["127.0.0.1"], default="127.0.0.1")
    launch.add_argument("--port", type=int, default=8765)
    launch.add_argument("--db", required=True)
    launch.add_argument("--desk", default=None)
    launch.add_argument("--read-policy", default="on_open", choices=["on_issue", "on_open"])
    commands.add_parser("fixture-check")
    args = parser.parse_args()
    if args.command == "serve":
        serve(args)
    else:
        fixture_check()


if __name__ == "__main__":
    main()

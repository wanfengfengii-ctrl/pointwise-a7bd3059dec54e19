import argparse
import json
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from catalog.scenes import fields, identifier, positive_integer
from catalog.store import Problem, connect_database, json_text, transaction
from reading.common import Accepted, Peer, parse_policy
from reading.desk import ensure_desk_schema, get_run, open_run, receive_handoff, step_run


def initialize_database(path):
    with closing(connect_database(path)) as db, transaction(db):
        ensure_desk_schema(db)


def _post(db, peer, policy, path, request):
    match path:
        case '/read-open':
            fields(request, ('run',))
            return open_run(db, peer, policy, identifier(request['run']))
        case '/read-step':
            fields(request, ('run', 'request_id', 'position'))
            return step_run(db, identifier(request['run']), identifier(request['request_id']),
                            positive_integer(request['position']))
        case '/read-handoff':
            return receive_handoff(db, policy, request)
        case _:
            raise Problem(404, 'unknown_route', 'route was not found')


def _get(db, policy, path):
    parts = [unquote(part, errors='strict') for part in path.removeprefix('/').split('/')]
    match parts:
        case ['read-runs', run_id]:
            return get_run(db, policy, identifier(run_id))
        case ['health']:
            return {'status': 'ready'}
        case _:
            raise Problem(404, 'unknown_route', 'route was not found')


def _json_object(pairs):
    document = {}
    for key, value in pairs:
        if key in document:
            raise ValueError('duplicate JSON field')
        document[key] = value
    return document


def _invalid_constant(value):
    raise ValueError('invalid JSON constant: ' + value)


class _RequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _body(self):
        length = self.headers.get('Content-Length', '')
        if (self.headers.get('Transfer-Encoding') or not length.isascii()
                or not length.isdecimal() or len(length) > 7):
            raise ValueError('expected a bounded JSON request with Content-Length')
        size = int(length)
        if not 0 < size <= 1_048_576:
            raise ValueError('request body must be between 1 byte and 1 MiB')
        return json.loads(self.rfile.read(size).decode('utf-8'),
                          object_pairs_hook=_json_object, parse_constant=_invalid_constant)

    def _respond(self, status, document):
        payload = json_text(document).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _dispatch(self, *, post):
        try:
            address = urlsplit(self.path)
            if address.query or address.fragment:
                raise ValueError('this API accepts parameters in paths and JSON bodies')
            path = address.path
            with closing(connect_database(self.server.database)) as db:
                if post:
                    document = _post(db, self.server.peer, self.server.read_policy, path, self._body())
                else:
                    document = _get(db, self.server.read_policy, path)
        except Accepted as accepted:
            self._respond(202, accepted.document)
        except Problem as error:
            self._respond(error.status, {'error': error.code, 'message': str(error)})
        except (ValueError, RecursionError) as error:
            self._respond(400, {'error': 'invalid_request', 'message': str(error)})
        except sqlite3.Error:
            self._respond(500, {'error': 'storage_error', 'message': 'storage operation failed'})
        else:
            self._respond(200, document)

    def do_POST(self):
        self._dispatch(post=True)

    def do_GET(self):
        self._dispatch(post=False)


def create_server(path, *, port=8766, publisher_url=None, read_policy='on_open'):
    initialize_database(path)
    server = ThreadingHTTPServer(('127.0.0.1', port), _RequestHandler)
    server.database = path
    server.peer = Peer(publisher_url)
    server.read_policy = parse_policy(read_policy)
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run the Qinghuai reading desk HTTP service')
    parser.add_argument('--db', required=True)
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--publisher', default=None,
                        help='publisher base URL, e.g. http://127.0.0.1:8765')
    parser.add_argument('--read-policy', default='on_open', choices=('on_issue', 'on_open'))
    args = parser.parse_args(argv)
    with create_server(args.db, port=args.port, publisher_url=args.publisher,
                       read_policy=args.read_policy) as server:
        print(f'http://127.0.0.1:{server.server_port}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

import json
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

from catalog.scenes import fields, identifier, positive_integer
from catalog.store import Problem

POLICIES = ('on_issue', 'on_open')
STATES = ('pending', 'prepared', 'open', 'finished', 'invalidated')


class Accepted(Exception):
    """Carries a status document to be answered with HTTP 202."""

    def __init__(self, document):
        super().__init__('request is accepted but not confirmed')
        self.document = document


def parse_policy(value):
    if value not in POLICIES:
        raise ValueError('expected a read protection policy: ' + ', '.join(POLICIES))
    return value


class Peer:
    """Synchronous JSON client for the other desk, or silent when unconfigured."""

    def __init__(self, url):
        self.url = url
        self.host = None
        self.port = None
        if url is not None:
            address = urlsplit(url)
            if (address.scheme != 'http' or not address.hostname or not address.port
                    or address.path not in ('', '/') or address.query or address.fragment):
                raise ValueError('expected an http://host:port peer address')
            self.host = address.hostname
            self.port = address.port

    def exchange(self, method, path, document=None):
        """Return (status, document); None when the peer cannot be confirmed."""
        if self.url is None:
            return None
        body = None if document is None else json.dumps(document, ensure_ascii=False).encode('utf-8')
        try:
            connection = HTTPConnection(self.host, self.port, timeout=5)
            try:
                connection.request(method, path, body, {'Content-Type': 'application/json'})
                with connection.getresponse() as response:
                    payload = response.read()
                    if response.status >= 500:
                        return None
                    return response.status, json.loads(payload.decode('utf-8'))
            finally:
                connection.close()
        except (OSError, HTTPException, ValueError):
            return None

    def get(self, path):
        return self.exchange('GET', path)

    def post(self, path, document):
        return self.exchange('POST', path, document)


def parse_positions(raw_positions):
    try:
        if not isinstance(raw_positions, list) or len(raw_positions) < 2:
            raise ValueError('expected two or more page positions')
        positions = tuple(positive_integer(position) for position in raw_positions)
        start = positions[0]
        if any(position != start + offset for offset, position in enumerate(positions)):
            raise ValueError('positions must be consecutive in source page order')
        return positions
    except ValueError as error:
        raise Problem(400, 'invalid_selection', str(error)) from error


def parse_source(raw_source, failure):
    try:
        fields(raw_source, ('page', 'script', 'revision', 'scene', 'positions', 'lines'))
        source = {'page': positive_integer(raw_source['page']), 'script': identifier(raw_source['script']),
                  'revision': positive_integer(raw_source['revision']), 'scene': identifier(raw_source['scene']),
                  'positions': list(parse_positions(raw_source['positions']))}
        lines = raw_source['lines']
        if not isinstance(lines, list) or len(lines) != len(source['positions']):
            raise ValueError('selected lines must cover the positions')
        selected = []
        for position, raw_line in zip(source['positions'], lines):
            fields(raw_line, ('position', 'role', 'text'))
            if raw_line['position'] != position:
                raise ValueError('selected lines must follow the source page order')
            selected.append({'position': position, 'role': identifier(raw_line['role']),
                             'text': identifier(raw_line['text'])})
        source['lines'] = selected
        return source
    except Problem:
        raise
    except ValueError as error:
        raise Problem(failure[0], failure[1], str(error)) from error


def parse_receipts(raw_receipts, source, prefix, failure):
    try:
        if not isinstance(raw_receipts, list) or len(raw_receipts) < prefix:
            raise ValueError('receipts must cover the reported prefix')
        receipts = []
        for offset in range(prefix):
            raw_receipt = raw_receipts[offset]
            fields(raw_receipt, ('run', 'request_id', 'page', 'revision', 'position', 'read_seq'))
            receipt = {'run': identifier(raw_receipt['run']),
                       'request_id': identifier(raw_receipt['request_id']),
                       'page': positive_integer(raw_receipt['page']),
                       'revision': positive_integer(raw_receipt['revision']),
                       'position': positive_integer(raw_receipt['position']),
                       'read_seq': positive_integer(raw_receipt['read_seq'])}
            if receipt['read_seq'] != offset + 1:
                raise ValueError('read receipts must follow the read order')
            if receipt['position'] != source['positions'][offset]:
                raise ValueError('read receipts must follow the selected positions')
            if (receipt['page'], receipt['revision']) != (source['page'], source['revision']):
                raise ValueError('read receipts must keep the source page and revision')
            receipts.append(receipt)
        return receipts
    except ValueError as error:
        raise Problem(failure[0], failure[1], str(error)) from error


def parse_run_document(document, expect_run=None, failure=(409, 'read_sync_conflict')):
    """Validate a status document received from the peer desk."""
    try:
        fields(document, ('run', 'policy', 'state', 'source', 'prefix', 'receipts'))
        run_id = identifier(document['run'])
        if expect_run is not None and run_id != expect_run:
            raise ValueError('status document names another run')
        policy = parse_policy(document['policy'])
        state = document['state']
        if state not in STATES:
            raise ValueError('unknown run state')
        source = parse_source(document['source'], failure)
        prefix = document['prefix']
        if type(prefix) is not int or not 0 <= prefix <= len(source['positions']):
            raise ValueError('prefix must fit the selected positions')
        receipts = parse_receipts(document['receipts'], source, prefix, failure)
        if any(receipt['run'] != run_id for receipt in receipts):
            raise ValueError('read receipts must name the run')
        return {'run': run_id, 'policy': policy, 'state': state,
                'source': source, 'prefix': prefix, 'receipts': receipts}
    except Problem:
        raise
    except ValueError as error:
        raise Problem(failure[0], failure[1], str(error)) from error

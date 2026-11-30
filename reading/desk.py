import json
from urllib.parse import quote

from catalog.store import Problem, transaction
from reading.common import Accepted, parse_run_document
from reading.model import RunRecord, encode_json

_COLUMNS = 'run, script, source, state, prefix, receipts'


def ensure_desk_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS read_run (
        run TEXT PRIMARY KEY,
        script TEXT NOT NULL,
        source TEXT NOT NULL,
        state TEXT NOT NULL,
        prefix INTEGER NOT NULL,
        receipts TEXT NOT NULL
    )''')


def _restore(row):
    run_id, script, source, state, prefix, receipts = row
    return RunRecord(run_id, script, json.loads(source), state, prefix, tuple(json.loads(receipts)))


def _find_run(db, run_id):
    row = db.execute(f'SELECT {_COLUMNS} FROM read_run WHERE run = ?', (run_id,)).fetchone()
    return None if row is None else _restore(row)


def _insert_run(db, run):
    db.execute('INSERT INTO read_run VALUES (?, ?, ?, ?, ?, ?)',
               (run.run, run.script, encode_json(run.source), run.state, run.prefix,
                encode_json(list(run.receipts))))


def _update_run(db, run):
    db.execute('UPDATE read_run SET state = ?, prefix = ?, receipts = ? WHERE run = ?',
               (run.state, run.prefix, encode_json(list(run.receipts)), run.run))


def _pending_document(run_id, policy, run):
    if run is not None:
        return run.document(policy)
    return {'run': run_id, 'policy': policy, 'state': 'pending',
            'source': None, 'prefix': 0, 'receipts': []}


def receive_handoff(db, policy, document):
    """Take a prepared run from the publisher; the desk keeps its own progress."""
    delivered = parse_run_document(document, failure=(400, 'invalid_run'))
    if delivered['policy'] != policy:
        raise Problem(409, 'policy_conflict', 'the handoff names a different read policy')
    if delivered['state'] not in ('prepared', 'open', 'finished'):
        raise Problem(400, 'invalid_run', 'the handoff must offer a live run')
    source = delivered['source']
    with transaction(db):
        existing = _find_run(db, delivered['run'])
        if existing is not None:
            if existing.source != source:
                raise Problem(409, 'read_run_conflict', 'run number already has a different source')
            run = existing
        else:
            taken = db.execute('''SELECT 1 FROM read_run
                WHERE script = ? AND state IN ('pending', 'open')''', (source['script'],)).fetchone()
            if taken is not None:
                raise Problem(409, 'read_run_conflict', 'script already has an unfinished read run')
            run = RunRecord(delivered['run'], source['script'], source, 'pending', 0, ())
            _insert_run(db, run)
    return run.document(policy)


def open_run(db, peer, policy, run_id):
    with transaction(db, write=False):
        run = _find_run(db, run_id)
    if run is not None and run.state == 'invalidated':
        raise Problem(409, 'run_invalidated', 'read run was permanently invalidated')
    if run is not None and run.state in ('open', 'finished'):
        return run.document(policy)
    answer = peer.get('/read-runs/' + quote(run_id))
    if answer is None:
        raise Accepted(_pending_document(run_id, policy, run))
    status, document = answer
    if status == 404:
        raise Problem(404, 'unknown_run', 'read run was not found')
    if status != 200:
        raise Accepted(_pending_document(run_id, policy, run))
    pulled = parse_run_document(document, expect_run=run_id)
    if pulled['policy'] != policy:
        raise Problem(409, 'policy_conflict', 'the publisher reports a different read policy')
    if pulled['state'] == 'invalidated':
        with transaction(db):
            current = _find_run(db, run_id)
            if current is None:
                _insert_run(db, RunRecord(run_id, pulled['source']['script'],
                                          pulled['source'], 'invalidated', 0, ()))
            elif current.state == 'pending':
                _update_run(db, RunRecord(run_id, current.script, current.source, 'invalidated', 0, ()))
        raise Problem(409, 'run_invalidated', 'read run was permanently invalidated')
    with transaction(db):
        current = _find_run(db, run_id)
        if current is None:
            _insert_run(db, RunRecord(run_id, pulled['source']['script'], pulled['source'], 'open', 0, ()))
        elif current.state == 'pending':
            if current.source != pulled['source']:
                raise Problem(409, 'read_run_conflict', 'the publisher reports a different source segment')
            _update_run(db, RunRecord(run_id, current.script, current.source, 'open', 0, ()))
    with transaction(db, write=False):
        run = _find_run(db, run_id)
    return run.document(policy)


def step_run(db, run_id, request_id, position):
    with transaction(db):
        run = _find_run(db, run_id)
        if run is None:
            raise Problem(404, 'unknown_run', 'read run was not found')
        if run.state == 'invalidated':
            raise Problem(409, 'run_invalidated', 'read run was permanently invalidated')
        if run.state == 'pending':
            raise Problem(409, 'run_not_open', 'read run has not been opened')
        for receipt in run.receipts:
            if receipt['request_id'] == request_id:
                if receipt['position'] != position:
                    raise Problem(409, 'read_conflict', 'request number already has a different position')
                return dict(receipt)
        positions = run.positions
        if run.prefix >= len(positions) or position != positions[run.prefix]:
            raise Problem(409, 'read_out_of_order', 'reads must follow the selected page order')
        receipt = {'run': run_id, 'request_id': request_id, 'page': run.source['page'],
                   'revision': run.source['revision'], 'position': position, 'read_seq': run.prefix + 1}
        receipts = tuple(run.receipts) + (receipt,)
        state = 'finished' if len(receipts) == len(positions) else 'open'
        _update_run(db, RunRecord(run.run, run.script, run.source, state, len(receipts), receipts))
        return dict(receipt)


def get_run(db, policy, run_id):
    with transaction(db, write=False):
        run = _find_run(db, run_id)
    if run is None:
        raise Problem(404, 'unknown_run', 'read run was not found')
    return run.document(policy)

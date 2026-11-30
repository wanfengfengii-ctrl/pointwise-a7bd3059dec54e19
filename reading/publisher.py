import json
from urllib.parse import quote

from catalog.scenes import positive_integer
from catalog.store import Problem, transaction
from edition.changes import apply_edit_batch
from edition.revisions import get_current_revision
from pages.lookup import get_issued_page
from reading.common import Accepted, parse_positions, parse_run_document
from reading.model import RunRecord, encode_json, protected_identities, segment_intact
from review.applicability import assess_selection
from review.selection import resolve_page_selection

_COLUMNS = 'run, script, source, identities, state, prefix, receipts'


def ensure_read_run_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS read_run (
        run TEXT PRIMARY KEY,
        script TEXT NOT NULL,
        page INTEGER NOT NULL REFERENCES issued_page(page),
        source TEXT NOT NULL,
        identities TEXT NOT NULL,
        state TEXT NOT NULL,
        prefix INTEGER NOT NULL,
        receipts TEXT NOT NULL
    )''')


def _restore(row):
    run_id, script, source, identities, state, prefix, receipts = row
    return RunRecord(run_id, script, json.loads(source), state, prefix,
                     tuple(json.loads(receipts)), tuple(json.loads(identities)))


def _find_run(db, run_id):
    row = db.execute(f'SELECT {_COLUMNS} FROM read_run WHERE run = ?', (run_id,)).fetchone()
    return None if row is None else _restore(row)


def _find_active_run(db, script):
    row = db.execute(f'''SELECT {_COLUMNS} FROM read_run
        WHERE script = ? AND state IN ('prepared', 'open')''', (script,)).fetchone()
    return None if row is None else _restore(row)


def _insert_run(db, run):
    db.execute('''INSERT INTO read_run(run, script, page, source, identities, state, prefix, receipts)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
               (run.run, run.script, run.source['page'], encode_json(run.source),
                encode_json(list(run.identities)), run.state, run.prefix,
                encode_json(list(run.receipts))))


def _update_run(db, run):
    db.execute('UPDATE read_run SET state = ?, prefix = ?, receipts = ? WHERE run = ?',
               (run.state, run.prefix, encode_json(list(run.receipts)), run.run))


def _apply_desk_progress(db, run, desk):
    """Advance the publisher's confirmed prefix from a verified desk document.
    Confirmed progress only moves forward; late reports never roll it back."""
    prefix = max(run.prefix, desk['prefix'])
    state = 'finished' if prefix == len(run.positions) else 'open'
    if prefix == run.prefix and state == run.state:
        return run
    if prefix > run.prefix:
        receipts = tuple(run.receipts) + tuple(desk['receipts'][run.prefix:prefix])
    else:
        receipts = run.receipts
    updated = RunRecord(run.run, run.script, run.source, state, prefix, receipts, run.identities)
    with transaction(db):
        _update_run(db, updated)
    return updated


def _check_peer_document(run, pulled, policy):
    if pulled['policy'] != policy:
        raise Problem(409, 'policy_conflict', 'the peer desk reports a different read policy')
    if pulled['source'] != run.source:
        raise Problem(409, 'read_sync_conflict', 'the peer desk reports a different source segment')


def prepare_run(db, peer, policy, run_id, page_id, raw_positions):
    positions = parse_positions(raw_positions)
    selection = resolve_page_selection(db, page_id, positions)
    with transaction(db):
        existing = _find_run(db, run_id)
        if existing is not None:
            if existing.state == 'invalidated':
                raise Problem(409, 'run_invalidated', 'read run was permanently invalidated')
            if (existing.source['page'], tuple(existing.source['positions'])) != (page_id, positions):
                raise Problem(409, 'run_conflict', 'run number already has a different selection')
            run = existing
        else:
            if _find_active_run(db, selection.script) is not None:
                raise Problem(409, 'run_active', 'script already has an unfinished read run')
            current = get_current_revision(db, selection.script)
            assessment = assess_selection(db, selection, current)
            if not assessment.applicable:
                raise Problem(400, 'invalid_selection',
                              'the segment must sit in one scene of the current revision, '
                              'in source order and adjacent')
            page = get_issued_page(db, page_id)
            lines = {line.position: line for line in page.layout.lines}
            source = {'page': page_id, 'script': selection.script, 'revision': selection.revision,
                      'scene': selection.scene, 'positions': list(positions),
                      'lines': [{'position': position, 'role': lines[position].role,
                                 'text': lines[position].text} for position in positions]}
            identities = tuple(line.occurrence.identity for line in assessment.positions)
            run = RunRecord(run_id, selection.script, source, 'prepared', 0, (), identities)
            _insert_run(db, run)
    document = run.document(policy)
    answer = peer.post('/read-handoff', document)
    if answer is None or answer[0] != 200:
        raise Accepted(document)
    return document


def get_run(db, policy, run_id):
    with transaction(db, write=False):
        run = _find_run(db, run_id)
    if run is None:
        raise Problem(404, 'unknown_run', 'read run was not found')
    return run.document(policy)


def sync_run(db, peer, policy, run_id):
    with transaction(db, write=False):
        run = _find_run(db, run_id)
    if run is None:
        raise Problem(404, 'unknown_run', 'read run was not found')
    if run.state == 'invalidated':
        raise Problem(409, 'run_invalidated', 'read run was permanently invalidated')
    answer = peer.get('/read-runs/' + quote(run_id))
    if answer is None:
        if run.state == 'finished':
            return run.document(policy)
        raise Accepted(run.document(policy))
    status, document = answer
    if status == 404:
        return run.document(policy)
    if status != 200:
        if run.state == 'finished':
            return run.document(policy)
        raise Accepted(run.document(policy))
    pulled = parse_run_document(document, expect_run=run_id)
    _check_peer_document(run, pulled, policy)
    if pulled['state'] == 'invalidated':
        raise Problem(409, 'read_sync_conflict', 'the peer desk reports an invalidated run')
    if pulled['state'] not in ('open', 'finished'):
        return run.document(policy)
    if pulled['state'] == 'open' and run.state == 'finished':
        return run.document(policy)
    updated = _apply_desk_progress(db, run, pulled)
    return updated.document(policy)


def adjudicate_publish(db, peer, policy, script, base, actions):
    """Guard one publish against the active read run of the script.

    Known conflicts raise 409, an unconfirmed ruling that could change the
    qualification raises 202, and neither touches the revision head. A desk
    that verifiably has not opened loses the run to the publication."""
    if base is None:
        return
    base = positive_integer(base)
    with transaction(db, write=False):
        current = get_current_revision(db, script)
        if current.revision != base:
            return
        run = _find_active_run(db, script)
        if run is None:
            return
        scenes = apply_edit_batch(db, current, base + 1, actions)
    if segment_intact(scenes, protected_identities(run)):
        return
    if policy == 'on_issue' or run.state == 'open':
        raise Problem(409, 'read_run_conflict', 'publication would break the protected read segment')
    answer = peer.get('/read-runs/' + quote(run.run))
    if answer is None:
        raise Problem(202, 'ruling_pending', 'the read run ruling is unconfirmed and may affect publication')
    status, document = answer
    if status == 404:
        desk = None
    elif status == 200:
        desk = parse_run_document(document, expect_run=run.run)
        _check_peer_document(run, desk, policy)
    else:
        raise Problem(202, 'ruling_pending', 'the read run ruling is unconfirmed and may affect publication')
    if desk is not None and desk['state'] in ('open', 'finished'):
        _apply_desk_progress(db, run, desk)
        raise Problem(409, 'read_run_conflict', 'publication would break the protected read segment')
    with transaction(db):
        _update_run(db, RunRecord(run.run, run.script, run.source, 'invalidated',
                                  run.prefix, run.receipts, run.identities))

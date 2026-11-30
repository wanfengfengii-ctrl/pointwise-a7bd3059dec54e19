import argparse
import json
import tempfile
import threading
import unittest
from http.client import RemoteDisconnected
from pathlib import Path

from reading.service import create_server as create_desk
from records.service import create_server as create_publisher
from rehearsal_http import Relay, call, expect

SCENES = [{'scene': 'I', 'lines': [{'role': '甲', 'text': 'A'}, {'role': '乙', 'text': 'B'},
                                   {'role': '甲', 'text': 'C'}]},
          {'scene': 'II', 'lines': []}]


def delete(scene, start, count=1):
    return {'op': 'delete', 'scene': scene, 'start': start, 'count': count}


def insert(scene, at, role, text):
    return {'op': 'insert', 'scene': scene, 'at': at, 'role': role, 'text': text}


def move(scene, start, count, target, at):
    return {'op': 'move', 'scene': scene, 'start': start, 'count': count, 'target': target, 'at': at}


class Server:
    def __init__(self, factory):
        self._factory = factory
        self.server = None
        self.worker = None
        self.port = None

    def start(self):
        self.server = self._factory()
        self.port = self.server.server_port
        self.worker = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.02})
        self.worker.start()

    def stop(self):
        server, self.server = self.server, None
        self.port = None
        if server is not None:
            server.shutdown()
            server.server_close()
            self.worker.join()
            self.worker = None

    def restart(self):
        self.stop()
        self.start()


class Rig:
    """One publisher and one reading desk, each behind its own relay."""

    def __init__(self, directory, policy):
        self.policy = policy
        self.trace = False
        publisher_db = str(Path(directory) / 'publisher.sqlite3')
        desk_db = str(Path(directory) / 'desk.sqlite3')
        self.pub_relay = Relay()
        self.desk_relay = Relay()
        self.publisher = Server(lambda: create_publisher(
            publisher_db, port=0, desk_url=f'http://127.0.0.1:{self.desk_relay.port}',
            read_policy=policy))
        self.desk = Server(lambda: create_desk(
            desk_db, port=0, publisher_url=f'http://127.0.0.1:{self.pub_relay.port}',
            read_policy=policy))

    def __enter__(self):
        self.pub_relay.__enter__()
        self.desk_relay.__enter__()
        self.publisher.start()
        self.desk.start()
        self.pub_relay.retarget(self.publisher.port)
        self.desk_relay.retarget(self.desk.port)
        return self

    def __exit__(self, *exc):
        self.publisher.stop()
        self.desk.stop()
        self.pub_relay.__exit__(None, None, None)
        self.desk_relay.__exit__(None, None, None)

    def stop_publisher(self):
        self.publisher.stop()
        self.pub_relay.retarget(None)

    def start_publisher(self):
        self.publisher.start()
        self.pub_relay.retarget(self.publisher.port)

    def stop_desk(self):
        self.desk.stop()
        self.desk_relay.retarget(None)

    def start_desk(self):
        self.desk.start()
        self.desk_relay.retarget(self.desk.port)

    def _log(self, desk, method, path, body, status, document):
        if self.trace:
            print(json.dumps({'service': 'desk' if desk else 'publisher', 'method': method,
                              'path': path, 'body': body, 'status': status, 'result': document},
                             ensure_ascii=False, sort_keys=True))

    def pub(self, method, path, body=None, status=200):
        document = expect(call(self.pub_relay.port, method, path, body), status)
        self._log(False, method, path, body, status, document)
        return document

    def field(self, method, path, body=None, status=200):
        document = expect(call(self.desk_relay.port, method, path, body), status)
        self._log(True, method, path, body, status, document)
        return document


def prepare_script(rig):
    rig.pub('POST', '/import', {'script': 'practice', 'scenes': SCENES})
    rig.pub('POST', '/publish', {'script': 'practice', 'base': None, 'actions': []})
    page = rig.pub('POST', '/issue', {'round': 'table', 'script': 'practice', 'revision': 1, 'scene': 'I'})
    return page['page']


def prepare_run(rig, page_id, run='read-1'):
    return rig.pub('POST', '/read-runs', {'run': run, 'page': page_id, 'positions': [1, 2, 3]})


def drill_main_flow(rig, t):
    """The full rehearsal drill: prepare, open, read, protect, restart, finish."""
    page_id = prepare_script(rig)
    prepared = prepare_run(rig, page_id)
    t.assertEqual((prepared['state'], prepared['prefix']), ('prepared', 0))
    t.assertEqual(prepared['policy'], rig.policy)
    t.assertEqual(prepared['source']['positions'], [1, 2, 3])
    t.assertEqual([line['text'] for line in prepared['source']['lines']], ['A', 'B', 'C'])
    t.assertEqual(prepared['source']['scene'], 'I')
    handed = rig.field('GET', '/read-runs/read-1')
    t.assertEqual((handed['state'], handed['prefix']), ('pending', 0))
    opened = rig.field('POST', '/read-open', {'run': 'read-1'})
    t.assertEqual(opened['state'], 'open')
    first = rig.field('POST', '/read-step', {'run': 'read-1', 'request_id': 'read-a', 'position': 1})
    t.assertEqual((first['read_seq'], first['position'], first['page']), (1, 1, page_id))
    second = rig.field('POST', '/read-step', {'run': 'read-1', 'request_id': 'read-b', 'position': 2})
    t.assertEqual((second['read_seq'], second['position']), (2, 2))
    captured = rig.desk_relay.arm('GET', '/read-runs/read-1')
    t.assertEqual(rig.field('GET', '/read-runs/read-1')['prefix'], 2)
    t.assertTrue(captured.done.wait(2))
    synced = rig.pub('POST', '/read-sync', {'run': 'read-1'})
    t.assertEqual((synced['state'], synced['prefix']), ('open', 2))
    t.assertEqual([receipt['request_id'] for receipt in synced['receipts']], ['read-a', 'read-b'])
    # A and B are confirmed; B and the rest stay protected.
    rig.pub('POST', '/publish', {'script': 'practice', 'base': 1, 'actions': [delete('I', 3)]}, status=409)
    rig.pub('POST', '/publish', {'script': 'practice', 'base': 1,
                                 'actions': [delete('I', 3), insert('I', 3, '甲', 'C')]}, status=409)
    rig.pub('POST', '/publish', {'script': 'practice', 'base': 1,
                                 'actions': [insert('I', 3, '丙', 'X')]}, status=409)
    t.assertEqual(rig.pub('GET', '/revisions/practice/current')['revision'], 1)
    published = rig.pub('POST', '/publish', {'script': 'practice', 'base': 1, 'actions': [delete('I', 1)]})
    t.assertEqual(published['revision'], 2)
    published = rig.pub('POST', '/publish', {'script': 'practice', 'base': 2,
                                             'actions': [move('I', 1, 2, 'II', 1)]})
    t.assertEqual(published['revision'], 3)
    rig.pub('POST', '/publish', {'script': 'practice', 'base': 3,
                                 'actions': [insert('II', 2, '丙', 'X')]}, status=409)
    rig.pub('POST', '/publish', {'script': 'practice', 'base': 3,
                                 'actions': [move('II', 1, 1, 'I', 1)]}, status=409)
    # The publisher stops; the opened desk keeps reading from the fixed page.
    rig.stop_publisher()
    lost = rig.desk_relay.arm('POST', '/read-step', drop=True)
    try:
        call(rig.desk_relay.port, 'POST', '/read-step',
             {'run': 'read-1', 'request_id': 'read-c', 'position': 3})
        raise AssertionError('the read-c response reached the client')
    except RemoteDisconnected:
        pass
    t.assertTrue(lost.done.wait(2))
    third = expect(lost.result, 200)
    t.assertEqual((third['read_seq'], third['position']), (3, 3))
    rig.desk.restart()
    rig.desk_relay.retarget(rig.desk.port)
    reclaimed = rig.field('POST', '/read-step', {'run': 'read-1', 'request_id': 'read-c', 'position': 3})
    t.assertEqual(reclaimed, third)
    t.assertEqual(rig.field('GET', '/read-runs/read-1')['state'], 'finished')
    # The publisher returns; before the sync it still protects B and C.
    rig.start_publisher()
    view = rig.pub('GET', '/read-runs/read-1')
    t.assertEqual((view['state'], view['prefix']), ('open', 2))
    rig.pub('POST', '/publish', {'script': 'practice', 'base': 3, 'actions': [delete('II', 2)]}, status=409)
    finished = rig.pub('POST', '/read-sync', {'run': 'read-1'})
    t.assertEqual((finished['state'], finished['prefix']), ('finished', 3))
    t.assertEqual([receipt['request_id'] for receipt in finished['receipts']],
                  ['read-a', 'read-b', 'read-c'])
    published = rig.pub('POST', '/publish', {'script': 'practice', 'base': 3, 'actions': [delete('II', 2)]})
    t.assertEqual(published['revision'], 4)
    # A late, older report must not roll the confirmed prefix back.
    rig.desk_relay.arm('GET', '/read-runs/read-1', replay=captured.result)
    stale = rig.pub('POST', '/read-sync', {'run': 'read-1'})
    t.assertEqual((stale['state'], stale['prefix']), ('finished', 3))
    t.assertEqual(len(stale['receipts']), 3)
    page = rig.pub('GET', f'/pages/{page_id}')
    t.assertEqual([line['text'] for line in page['lines']], ['A', 'B', 'C'])
    return {'prepared': prepared, 'synced': synced, 'finished': finished, 'stale': stale,
            'third': third, 'page': page}


def drill_on_issue(rig, t):
    """Under on_issue the prepared segment is protected before any open."""
    page_id = prepare_script(rig)
    prepared = prepare_run(rig, page_id)
    t.assertEqual(prepared['state'], 'prepared')
    rig.pub('POST', '/publish', {'script': 'practice', 'base': 1, 'actions': [delete('I', 3)]}, status=409)
    t.assertEqual(rig.field('POST', '/read-open', {'run': 'read-1'})['state'], 'open')
    for seq, (request_id, position) in enumerate((('read-a', 1), ('read-b', 2), ('read-c', 3)), 1):
        receipt = rig.field('POST', '/read-step',
                            {'run': 'read-1', 'request_id': request_id, 'position': position})
        t.assertEqual(receipt['read_seq'], seq)
    synced = rig.pub('POST', '/read-sync', {'run': 'read-1'})
    t.assertEqual((synced['state'], synced['prefix']), ('finished', 3))
    published = rig.pub('POST', '/publish', {'script': 'practice', 'base': 1, 'actions': [delete('I', 3)]})
    t.assertEqual(published['revision'], 2)
    return {'synced': synced}


def drill_on_open_publish_first(rig, t):
    """Under on_open a destructive publish that wins first invalidates the run."""
    page_id = prepare_script(rig)
    prepare_run(rig, page_id)
    published = rig.pub('POST', '/publish', {'script': 'practice', 'base': 1, 'actions': [delete('I', 3)]})
    t.assertEqual(published['revision'], 2)
    t.assertEqual(rig.pub('GET', '/read-runs/read-1')['state'], 'invalidated')
    rig.publisher.restart()
    rig.pub_relay.retarget(rig.publisher.port)
    rig.desk.restart()
    rig.desk_relay.retarget(rig.desk.port)
    rig.field('POST', '/read-open', {'run': 'read-1'}, status=409)
    t.assertEqual(rig.field('GET', '/read-runs/read-1')['state'], 'invalidated')
    t.assertEqual(rig.pub('GET', '/read-runs/read-1')['state'], 'invalidated')
    return {'published': published}


def drill_on_open_open_first(rig, t):
    """Under on_open an unconfirmed open blocks the destructive publish with 202."""
    page_id = prepare_script(rig)
    prepare_run(rig, page_id)
    lost = rig.desk_relay.arm('POST', '/read-open', drop=True)
    try:
        call(rig.desk_relay.port, 'POST', '/read-open', {'run': 'read-1'})
        raise AssertionError('the open response reached the client')
    except RemoteDisconnected:
        pass
    t.assertTrue(lost.done.wait(2))
    t.assertEqual(expect(lost.result, 200)['state'], 'open')
    rig.desk_relay.retarget(None)
    rig.pub('POST', '/publish', {'script': 'practice', 'base': 1, 'actions': [delete('I', 3)]}, status=202)
    t.assertEqual(rig.pub('GET', '/revisions/practice/current')['revision'], 1)
    published = rig.pub('POST', '/publish', {'script': 'practice', 'base': 1,
                                             'actions': [insert('II', 1, '丙', 'X')]})
    t.assertEqual(published['revision'], 2)
    rig.desk_relay.retarget(rig.desk.port)
    synced = rig.pub('POST', '/read-sync', {'run': 'read-1'})
    t.assertEqual((synced['state'], synced['prefix']), ('open', 0))
    rig.pub('POST', '/publish', {'script': 'practice', 'base': 2, 'actions': [delete('I', 3)]}, status=409)
    t.assertEqual(rig.pub('GET', '/revisions/practice/current')['revision'], 2)
    return {'synced': synced}


def drill_edges(rig, t):
    page_id = prepare_script(rig)
    rig.pub('POST', '/read-runs', {'run': 'bad-1', 'page': page_id, 'positions': [1]}, status=400)
    rig.pub('POST', '/read-runs', {'run': 'bad-2', 'page': page_id, 'positions': [1, 3]}, status=400)
    rig.pub('POST', '/read-runs', {'run': 'bad-3', 'page': page_id, 'positions': [2, 3, 4]}, status=400)
    rig.pub('POST', '/read-runs', {'run': 'bad-4', 'page': 999, 'positions': [1, 2]}, status=404)
    rig.pub('GET', '/read-runs/nope', status=404)
    rig.field('GET', '/read-runs/nope', status=404)
    rig.pub('POST', '/read-sync', {'run': 'nope'}, status=404)
    rig.field('POST', '/read-open', {'run': 'nope'}, status=404)
    rig.field('POST', '/read-step', {'run': 'nope', 'request_id': 'x', 'position': 1}, status=404)
    prepare_run(rig, page_id)
    rig.pub('POST', '/read-runs', {'run': 'read-1', 'page': page_id, 'positions': [1, 2]}, status=409)
    rig.pub('POST', '/read-runs', {'run': 'read-2', 'page': page_id, 'positions': [1, 2, 3]}, status=409)
    rig.field('POST', '/read-step', {'run': 'read-1', 'request_id': 'read-a', 'position': 1}, status=409)
    rig.field('POST', '/read-open', {'run': 'read-1'})
    rig.field('POST', '/read-step', {'run': 'read-1', 'request_id': 'read-b', 'position': 2}, status=409)
    first = rig.field('POST', '/read-step', {'run': 'read-1', 'request_id': 'read-a', 'position': 1})
    rig.field('POST', '/read-step', {'run': 'read-1', 'request_id': 'read-a', 'position': 2}, status=409)
    rig.field('POST', '/read-step', {'run': 'read-1', 'request_id': 'read-c', 'position': 1}, status=409)
    t.assertEqual(rig.field('POST', '/read-step', {'run': 'read-1', 'request_id': 'read-a',
                                                  'position': 1}), first)
    rig.field('POST', '/read-step', {'run': 'read-1', 'request_id': 'read-b', 'position': 2})
    rig.field('POST', '/read-step', {'run': 'read-1', 'request_id': 'read-c', 'position': 3})
    t.assertEqual(rig.pub('POST', '/read-sync', {'run': 'read-1'})['state'], 'finished')
    rig.pub('POST', '/read-runs', {'run': 'read-1', 'page': page_id, 'positions': [1, 2, 3]})
    followup = rig.pub('POST', '/read-runs', {'run': 'read-2', 'page': page_id, 'positions': [2, 3]})
    t.assertEqual(followup['state'], 'prepared')
    t.assertEqual(followup['source']['positions'], [2, 3])
    t.assertEqual(rig.pub('GET', '/read-runs/read-2')['prefix'], 0)
    rig.field('POST', '/read-open', {'run': 'read-2'})
    third = rig.field('POST', '/read-step', {'run': 'read-2', 'request_id': 'read-x', 'position': 2})
    t.assertEqual((third['read_seq'], third['position']), (1, 2))
    rig.field('POST', '/read-step', {'run': 'read-2', 'request_id': 'read-y', 'position': 1}, status=409)
    fourth = rig.field('POST', '/read-step', {'run': 'read-2', 'request_id': 'read-y', 'position': 3})
    t.assertEqual((fourth['read_seq'], fourth['position']), (2, 3))
    synced = rig.pub('POST', '/read-sync', {'run': 'read-2'})
    t.assertEqual((synced['state'], synced['prefix']), ('finished', 2))
    t.assertEqual([receipt['position'] for receipt in synced['receipts']], [2, 3])


def drill_unconfirmed(rig, t):
    """Unconfirmed prepare, open and sync answer 202 and continue by number."""
    page_id = prepare_script(rig)
    rig.stop_desk()
    prepared = rig.pub('POST', '/read-runs', {'run': 'read-1', 'page': page_id,
                                              'positions': [1, 2, 3]}, status=202)
    t.assertEqual(prepared['state'], 'prepared')
    # Protection started at issuance even though the desk never confirmed.
    rig.pub('POST', '/publish', {'script': 'practice', 'base': 1, 'actions': [delete('I', 3)]}, status=409)
    rig.start_desk()
    confirmed = rig.pub('POST', '/read-runs', {'run': 'read-1', 'page': page_id, 'positions': [1, 2, 3]})
    t.assertEqual(confirmed['state'], 'prepared')
    rig.stop_publisher()
    pending = rig.field('POST', '/read-open', {'run': 'read-1'}, status=202)
    t.assertEqual(pending['state'], 'pending')
    rig.start_publisher()
    t.assertEqual(rig.field('POST', '/read-open', {'run': 'read-1'})['state'], 'open')
    rig.stop_desk()
    rig.pub('POST', '/read-sync', {'run': 'read-1'}, status=202)
    rig.start_desk()
    t.assertEqual(rig.pub('POST', '/read-sync', {'run': 'read-1'})['state'], 'open')


class ReadRunTests(unittest.TestCase):
    def test_main_flow(self):
        with tempfile.TemporaryDirectory() as directory, Rig(directory, 'on_open') as rig:
            drill_main_flow(rig, self)

    def test_on_issue_policy(self):
        with tempfile.TemporaryDirectory() as directory, Rig(directory, 'on_issue') as rig:
            drill_on_issue(rig, self)

    def test_on_open_publish_first(self):
        with tempfile.TemporaryDirectory() as directory, Rig(directory, 'on_open') as rig:
            drill_on_open_publish_first(rig, self)

    def test_on_open_open_first(self):
        with tempfile.TemporaryDirectory() as directory, Rig(directory, 'on_open') as rig:
            drill_on_open_open_first(rig, self)

    def test_edges(self):
        with tempfile.TemporaryDirectory() as directory, Rig(directory, 'on_open') as rig:
            drill_edges(rig, self)

    def test_unconfirmed(self):
        with tempfile.TemporaryDirectory() as directory, Rig(directory, 'on_issue') as rig:
            drill_unconfirmed(rig, self)


def main():
    parser = argparse.ArgumentParser(description='Run the joint publisher/desk read-run drill')
    parser.add_argument('--demo', required=True, action='store_true')
    parser.parse_args()
    drills = [('on_open', 'main_flow', drill_main_flow),
              ('on_issue', 'on_issue', drill_on_issue),
              ('on_open', 'publish_first', drill_on_open_publish_first),
              ('on_open', 'open_first', drill_on_open_open_first)]
    results = {}
    for policy, name, drill in drills:
        with tempfile.TemporaryDirectory() as directory, Rig(directory, policy) as rig:
            rig.trace = True
            results[name] = drill(rig, unittest.TestCase())
        print(f'drill {name} under {policy}: all assertions passed')
    main_flow = results['main_flow']
    evidence = {
        'case_id': 'rr1',
        'input': [{'run': 'read-1', 'page': main_flow['prepared']['source']['page'],
                   'positions': [1, 2, 3]}],
        'expected': {'state': 'open', 'prefix': 2},
        'actual': {'state': main_flow['synced']['state'], 'prefix': main_flow['synced']['prefix']},
        'downstream_expected': {'state': 'finished', 'prefix': 3},
        'downstream_actual': {'state': main_flow['finished']['state'],
                              'prefix': main_flow['finished']['prefix'],
                              'receipts': len(main_flow['finished']['receipts'])},
        'code_paths': ['reading/publisher.py', 'reading/desk.py', 'reading/common.py',
                       'records/service.py', 'reading/service.py'],
        'oracle': 'Two confirmed reads protect B and C until the sync of read-c finishes the run; '
                  'a stale two-sentence report afterwards cannot roll the prefix back.',
    }
    print('POINTWISE_SCENARIO ' + json.dumps(evidence, ensure_ascii=False, sort_keys=True))
    finished = main_flow['finished']
    print(f"Run read-1 finished with prefix {finished['prefix']} and "
          f"{len(finished['receipts'])} receipts; fixed page keeps "
          f"{[line['text'] for line in main_flow['page']['lines']]}.")


if __name__ == '__main__':
    main()

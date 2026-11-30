import json
from dataclasses import dataclass


@dataclass(frozen=True)
class RunRecord:
    run: str
    script: str
    source: dict
    state: str
    prefix: int
    receipts: tuple
    identities: tuple = ()

    @property
    def positions(self):
        return tuple(self.source['positions'])

    @property
    def active(self):
        return self.state in ('prepared', 'open')

    def document(self, policy):
        return {'run': self.run, 'policy': policy, 'state': self.state,
                'source': {'page': self.source['page'], 'script': self.source['script'],
                           'revision': self.source['revision'], 'scene': self.source['scene'],
                           'positions': list(self.source['positions']),
                           'lines': [dict(line) for line in self.source['lines']]},
                'prefix': self.prefix, 'receipts': [dict(receipt) for receipt in self.receipts]}


def source_positions(source):
    return tuple(source['positions'])


def protected_identities(run):
    """Original occurrences still protected: the whole segment before the first
    confirmed sentence, otherwise the last confirmed sentence and the rest."""
    total = len(run.identities)
    if run.prefix >= total:
        return ()
    start = run.prefix - 1 if run.prefix else 0
    return tuple(run.identities[start:])


def segment_intact(scenes, identities):
    """Whether the protected original occurrences still sit in one scene,
    in source order, on adjacent positions of the would-be revision."""
    wanted = dict.fromkeys(identities)
    found = {}
    for scene in scenes:
        for line in scene.lines:
            identity = line.occurrence.identity
            if identity in wanted:
                found[identity] = (scene.scene, line.position)
    if len(found) != len(wanted):
        return False
    scene, position = found[identities[0]]
    return all(found[identity] == (scene, position + offset)
               for offset, identity in enumerate(identities))


def encode_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

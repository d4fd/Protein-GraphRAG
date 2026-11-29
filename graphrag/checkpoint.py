"""Local restart data and single-writer protection for the graph runner."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os

from .literature import dump, load


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def brief_digest(brief):
    return digest({key: value for key, value in brief.items()
                   if key not in ('task', 'allow_external_supplied_text')})


@contextmanager
def run_lock(output):
    with (output / '.run.lock').open('a+b') as stream:
        try:
            if os.name == 'nt':
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError('The graph output directory is already in use.') from None
        yield
        # Closing the file releases the lock, including after process termination.


class CheckpointMismatch(ValueError):
    pass


class Checkpoint:
    def __init__(self, output, signature, brief):
        self.directory = output / 'checkpoint'
        self.state_path = self.directory / 'run.json'
        if self.state_path.exists():
            self.state = load(self.state_path)
            saved = self.state['signature']
            if saved == signature:
                return
            if saved.get('version') != 1:
                raise CheckpointMismatch('The brief, extraction prompt or source selection flags changed since checkpointing.')
            brief_path = output / 'brief.json'
            previous_brief = load(brief_path) if brief_path.is_file() else brief
            legacy = signature | {'version': 1, 'brief': digest(previous_brief)}
            if saved != legacy or brief_digest(previous_brief) != signature['brief']:
                raise CheckpointMismatch('The brief, extraction prompt or source selection flags changed since checkpointing.')
            self.state['signature'] = signature
            if 'generation' in self.state:
                self.state['allow_external_supplied_text'] = previous_brief.get('allow_external_supplied_text') is True
            dump(self.state_path, self.state)
        else:
            self.state = {'signature': signature}
            dump(self.state_path, self.state)

    def update(self, **fields):
        self.state.update(fields)
        dump(self.state_path, self.state)

    def load_papers(self, ids):
        return {key: load(path) for key in ids
                if (path := self.directory / 'papers' / (key + '.json')).exists()}

    def save_paper(self, pmcid, record):
        dump(self.directory / 'papers' / (pmcid + '.json'), record)

    def enrichment_path(self, graph_hash, stage, key):
        return self.directory / 'enrichment' / graph_hash / stage / (digest(key) + '.json')

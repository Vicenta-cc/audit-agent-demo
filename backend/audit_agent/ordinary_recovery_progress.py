"""Claim-fenced ordinary keyword progress, separate from READ/ingestion receipts."""
from dataclasses import asdict, fields
import hashlib
import json
from pathlib import Path

from backend.investigation_creation.execution_health import commit_guard, current_health, publish_json
from .triage import CandidateScore


class ProgressConflict(ValueError):
    """Persisted business state cannot safely be resumed or replaced."""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _safe(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or key.lower() in {
                'password', 'cookies', 'cookie', 'authorization', 'access_token',
                'refresh_token', 'secret', 'credentials', 'route_authorization',
            }:
                raise ProgressConflict('credentials or non-string keys forbidden in progress')
            _safe(item)
    elif isinstance(value, list):
        for item in value:
            _safe(item)


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ProgressConflict('duplicate JSON field')
        result[key] = value
    return result


class OrdinaryRecoveryProgress:
    def __init__(self, root, run_id, job_id, health, contract):
        self._initialize(root, run_id, job_id, health)
        if not isinstance(contract, dict):
            raise ProgressConflict('business contract must be an object')
        _safe(contract)
        self.contract = json.loads(_json(contract))
        self.contract_hash = _hash(self.contract)
        with commit_guard(self.health):
            self._check_root()
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            previous = self._read_contract()
            if previous is None:
                publish_json(self._path('contract.json'), dict(self._identity(),
                    contract=self.contract, contract_hash=self.contract_hash), health=self.health)
            elif previous != self.contract:
                raise ProgressConflict('frozen business contract changed')

    def _initialize(self, root, run_id, job_id, health):
        self.root = Path(root)
        self.run_id, self.job_id = run_id, job_id
        if any(not isinstance(v, str) or not v for v in (run_id, job_id)):
            raise ProgressConflict('Run and Job identities required')
        self.health = health if health is not None else current_health()
        if (self.health is None or self.health.run_id != run_id or
                (current_health() is not None and current_health() is not self.health)):
            raise ProgressConflict('matching execution health required')
        self.health.check()
        self._check_root()

    def _check_root(self):
        if not self.root.is_absolute() or self.root != self.root.resolve():
            raise ProgressConflict('canonical absolute progress directory required')
        if any(p.is_symlink() for p in (self.root, *self.root.parents)):
            raise ProgressConflict('symlink progress directory forbidden')
        if self.root.exists() and not self.root.is_dir():
            raise ProgressConflict('progress root must be a directory')

    def _path(self, name):
        self._check_root()
        path = self.root / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ProgressConflict('progress entry must be a regular file')
        return path

    def _identity(self):
        return dict(version=1, run_id=self.run_id, job_id=self.job_id)

    def _read(self, name):
        path = self._path(name)
        try:
            with path.open(encoding='utf-8') as source:
                data = json.load(source, object_pairs_hook=_pairs,
                                 parse_constant=lambda value: (_ for _ in ()).throw(ProgressConflict('invalid JSON number')))
        except FileNotFoundError:
            return None
        except (ValueError, UnicodeError) as error:
            raise ProgressConflict('corrupt progress JSON') from error
        if (not isinstance(data, dict) or type(data.get('version')) is not int or
                any(data.get(k) != v for k, v in self._identity().items())):
            raise ProgressConflict('progress version or identity mismatch')
        return data

    def _read_contract(self):
        data = self._read('contract.json')
        if data is None:
            if any(self.root.glob('keyword-*.json')):
                raise ProgressConflict('keyword progress exists without frozen contract')
            return None
        if (set(data) != {'version', 'run_id', 'job_id', 'contract', 'contract_hash'}
                or not isinstance(data['contract'], dict)
                or _hash(data['contract']) != data['contract_hash']):
            raise ProgressConflict('corrupt frozen business contract')
        _safe(data['contract'])
        return data['contract']

    @classmethod
    def read_contract(cls, root, run_id, job_id, health):
        reader = cls.__new__(cls)
        reader._initialize(root, run_id, job_id, health)
        with commit_guard(reader.health):
            return reader._read_contract()

    @staticmethod
    def _key(index, keyword):
        if type(index) is not int or index < 0 or not isinstance(keyword, str) or not keyword:
            raise ProgressConflict('keyword index and text required')
        return f'keyword-{index}.json'

    @staticmethod
    def _state(state, *, loading=False):
        required = {'ranked', 'scored', 'strategy', 'failed_picks', 'completed'}
        if (not isinstance(state, dict) or not required <= set(state)
                or set(state) - required - {'clean_skipped', 'previously_audited'}):
            raise ProgressConflict('incomplete keyword progress')
        if any(type(state.get(k, False)) is not bool for k in ('clean_skipped', 'previously_audited')):
            raise ProgressConflict('checked keyword outcome flags required')
        ranked = state['ranked']
        if (not isinstance(ranked, list) or type(state['scored']) is not int
                or state['scored'] != len(ranked) or not isinstance(state['strategy'], str)
                or not state['strategy'] or type(state['completed']) is not bool):
            raise ProgressConflict('invalid keyword progress fields')
        scores = []
        for value in ranked:
            if loading:
                if not isinstance(value, dict) or set(value) != {f.name for f in fields(CandidateScore)}:
                    raise ProgressConflict('invalid candidate schema')
                value = CandidateScore(**value)
            if not isinstance(value, CandidateScore):
                raise ProgressConflict('typed candidate required')
            if (any(not isinstance(getattr(value, k), str) for k in ('content_key', 'band', 'reason'))
                    or not value.content_key
                    or any(type(getattr(value, k)) is not int for k in ('rank', 'score', 'engagement'))
                    or not isinstance(value.hits, list) or any(not isinstance(h, dict) for h in value.hits)
                    or (value.model is not None and not isinstance(value.model, dict))
                    or (value.model_risk is not None and type(value.model_risk) is not int)):
                raise ProgressConflict('invalid candidate values')
            scores.append(value)
        keys = {s.content_key for s in scores}
        failed = state['failed_picks']
        if (len(keys) != len(scores) or not isinstance(failed, list if loading else set)
                or any(not isinstance(k, str) or k not in keys for k in failed)
                or (loading and len(set(failed)) != len(failed))):
            raise ProgressConflict('inconsistent candidate keys')
        result = dict(ranked=[asdict(s) for s in scores], scored=state['scored'],
                      strategy=state['strategy'], failed_picks=sorted(failed), completed=state['completed'],
                      clean_skipped=state.get('clean_skipped', False),
                      previously_audited=state.get('previously_audited', False))
        _safe(result)
        _json(result)
        return result if not loading else {**result, 'ranked': scores, 'failed_picks': set(failed)}

    def _load_keyword(self, index, keyword):
        data = self._read(self._key(index, keyword))
        if data is None:
            return None
        if (set(data) != {'version', 'run_id', 'job_id', 'contract_hash', 'index', 'keyword', 'state', 'state_hash'}
                or data['contract_hash'] != self.contract_hash or type(data['index']) is not int
                or data['index'] != index or data['keyword'] != keyword or _hash(data['state']) != data['state_hash']):
            raise ProgressConflict('keyword identity or payload mismatch')
        return self._state(data['state'], loading=True)

    def load_keyword(self, index, keyword):
        with commit_guard(self.health):
            if self._read_contract() != self.contract:
                raise ProgressConflict('frozen business contract missing or changed')
            return self._load_keyword(index, keyword)

    def save_keyword(self, index, keyword, state):
        name = self._key(index, keyword)
        payload = self._state(state)
        with commit_guard(self.health):
            if self._read_contract() != self.contract:
                raise ProgressConflict('frozen business contract missing or changed')
            previous = self._load_keyword(index, keyword)
            if previous is not None and previous['completed'] and self._state(previous) != payload:
                raise ProgressConflict('completed keyword progress cannot change')
            publish_json(self._path(name), dict(self._identity(), contract_hash=self.contract_hash,
                index=index, keyword=keyword, state=payload, state_hash=_hash(payload)), health=self.health)

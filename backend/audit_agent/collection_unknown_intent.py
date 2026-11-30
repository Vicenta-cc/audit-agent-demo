"""Exact unknown-mutation identities only; never permission to replay business work."""
import json
import re
from uuid import uuid4

_FIELDS = {'version', 'run_id', 'claim_token', 'operation_token', 'payload_hash',
           'event_token'}
_EVENT = re.compile(r'unknown-write:[0-9a-f]{32}')


class UnknownIntentInvalid(RuntimeError):
    pass


def validate_intent(value, run_id):
    if (not isinstance(value, dict) or set(value) != _FIELDS
            or type(value['version']) is not int or value['version'] != 1
            or value['run_id'] != run_id
            or any(not isinstance(value[key], str) or not value[key]
                   for key in ('run_id', 'claim_token', 'operation_token'))
            or not isinstance(value['payload_hash'], str)
            or re.fullmatch(r'[0-9a-f]{64}', value['payload_hash']) is None
            or not isinstance(value['event_token'], str)
            or _EVENT.fullmatch(value['event_token']) is None
):
        raise UnknownIntentInvalid('invalid unknown mutation accounting intent')
    return value


def make_intent(run_id, claim_token, operation_token, payload_hash):
    return validate_intent(dict(version=1, run_id=run_id, claim_token=claim_token,
        operation_token=operation_token, payload_hash=payload_hash,
        event_token='unknown-write:' + uuid4().hex), run_id)


from .collection_busy_intent import BusyIntentJournal


class UnknownIntentJournal(BusyIntentJournal):
    directory_name = 'unknown-intents'
    event_pattern = _EVENT
    invalid = UnknownIntentInvalid
    validate = staticmethod(validate_intent)

"""Bounded local-only visual review of one prepared comment attachment."""
from hashlib import sha256
import json
import math
from pathlib import Path
from time import monotonic

import requests

from backend.domain.comment_audit import validate_media_response
from .qwen_client import QwenClient, QwenContentBlockedError, QwenProviderError
from .config import settings


def audit_comment_media(prepared, *, comment_id, resource_id, context, frozen_config,
                        attempts_used, before_request, check_active, client=None):
    """before_request persists consumed attempt BEFORE HTTP, under caller's token.

    Caller retains this receipt with source/manifest binding. This function never
    downloads, acquires routes, changes account state, or mutates text judgments.
    """
    config = frozen_config
    for field in ('max_seconds', 'max_tokens', 'max_prompt_chars'):
        value = config[field]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError('invalid_media_budget')
    maximum = config['max_requests']
    if type(maximum) is not int or maximum not in (1, 2) or type(attempts_used) is not int or attempts_used < 0:
        raise ValueError('invalid_request_budget')
    if config['strategy'] != 'visual_only' or not config['model']:
        raise ValueError('invalid_media_configuration')
    path = Path(prepared['path'])
    if not path.is_file() or path.stat().st_size > config['decode_budget']['max_output_bytes']:
        raise ValueError('invalid_local_media')
    if sha256(path.read_bytes()).hexdigest() != prepared['input_hash']:
        raise ValueError('media_hash_mismatch')
    frames = [f['frame_id'] for f in prepared['frames']] if prepared['kind'] == 'animation' else []
    prompt = config['prompt'] + '\n' + json.dumps(dict(resource_id=resource_id, frame_ids=frames,
        comment_context=str(context)[:1000]), ensure_ascii=False)
    if len(prompt) > config['max_prompt_chars']:
        return dict(resource_id=resource_id, audit_status='failed', reason='prompt_budget', attempts_used=attempts_used)
    transport = config.get('transport') or {}
    current_mode = 'remote' if settings.use_remote_vlm else 'direct'
    current_url = settings.remote_inference_base_url if settings.use_remote_vlm else settings.dashscope_base_url
    if transport.get('mode') != current_mode or transport.get('base_url') != current_url:
        return dict(resource_id=resource_id, audit_status='failed', reason='configuration_gap', attempts_used=attempts_used)
    deadline = monotonic() + config['max_seconds']
    client = client or QwenClient()
    if settings.use_remote_vlm:
        if not client.remote.enabled:
            raise RuntimeError('comment media remote provider unavailable')
    elif not client.enabled:
        raise RuntimeError('comment media requires an authoritative provider')
    if settings.use_remote_vlm:
        check_active()
        try:
            supported = client.remote.supports_comment_media(
                provider_base_url=transport['provider_base_url'],
                timeout=min(10, config['max_seconds']))
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code in (401, 403):
                raise
            supported = False
        except (requests.RequestException, ValueError):
            supported = False
        check_active()
        if supported is not True:
            return dict(resource_id=resource_id, audit_status='failed', reason='configuration_gap', attempts_used=attempts_used)
    reason = 'request_budget'
    while attempts_used < maximum:
        check_active()
        remaining = deadline - monotonic()
        if remaining <= 0:
            reason = 'deadline'; break
        if sha256(path.read_bytes()).hexdigest() != prepared["input_hash"]:
            raise ValueError("media_hash_mismatch")
        attempts_used += 1
        before_request(attempts_used)
        check_active()
        try:
            response = client.analyze_image(path, prompt, model=config['model'], max_tokens=config['max_tokens'],
                compress_image=False, enable_thinking=False, request_timeout=remaining, max_attempts=1)
            check_active()
            raw = client.last_raw_response()
            if isinstance(raw, dict) and any(c.get('finish_reason') == 'length' for c in raw.get('choices', [])):
                raise ValueError('truncated_response')
            metadata = response.pop("_llm_meta", {}) if isinstance(response, dict) else {}
            if metadata.get("finish_reason") == "length":
                raise ValueError("truncated_response")
            if monotonic() > deadline:
                reason = "deadline"; break
            result = validate_media_response(response, comment_id=comment_id, resource_id=resource_id,
                frame_ids=frames, rule_ids=config['rule_ids'])
            return {**result, 'response': response, 'attempts_used': attempts_used,
                    'input_hash': prepared['input_hash'], 'coverage': prepared['coverage'],
                    'model_metadata': metadata}
        except QwenContentBlockedError:
            reason = 'content_blocked'; break
        except ValueError:
            reason = 'invalid_response'
        except (QwenProviderError, requests.RequestException) as exc:
            cause = exc
            retryable = False
            seen = set()
            while cause is not None and id(cause) not in seen:
                seen.add(id(cause))
                if isinstance(cause, (requests.Timeout, requests.ConnectionError)):
                    retryable = True
                reply = getattr(cause, 'response', None)
                if reply is not None:
                    if reply.status_code in (401, 403):
                        raise
                    retryable = reply.status_code in (408, 429, 500, 502, 503, 504)
                cause = cause.__cause__ or cause.__context__
            if not retryable:
                raise
            reason = 'retry_exhausted'
    check_active()
    return dict(resource_id=resource_id, audit_status='failed', reason=reason, attempts_used=attempts_used)

"""Verified target provenance; intent remains the conversation agent's job.

Reuse the current user/round boundary and persist in the existing draft revision.
No independent target store, URL-derived intent classifier or task execution path.
"""
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from backend.audit_agent.creator_url import (
    CreatorUrlValidationError, extract_share_urls, resolve_post_url, validate_post_url,
)
from .errors import ConfigurationValidationError
from .scope_intent import task_user_messages


class PostTargetPreservation(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    source_turn_id: StrictStr
    source_user_message_id: StrictStr
    source_sequence: StrictInt = Field(ge=1)
    source_quote: StrictStr = Field(min_length=1, max_length=4000)


class PostTargetSource(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    principal: StrictStr
    session_id: StrictStr
    source_turn_id: StrictStr
    source_user_message_id: StrictStr
    source_sequence: StrictInt = Field(ge=1)
    source_quote: StrictStr = Field(min_length=1)
    original_url: StrictStr
    preservation: PostTargetPreservation | None = Field(default=None, exclude_if=lambda value: value is None)


def latest_sequence(source):
    return max(source.source_sequence,
        source.preservation.source_sequence if source.preservation else 0)


def reject(code, message):
    raise ConfigurationValidationError(message, code=code, details={'mutation_applied': False})


def ensure_latest(messages, *, sequence, original_url, canonical):
    # URL presence alone never chooses a target. A later differing link makes
    # an older choice uncertain, so require clarification instead of guessing.
    for message in messages:
        if message['sequence'] <= sequence:
            continue
        for url in extract_share_urls(message['content']):
            if url == original_url:
                continue
            try:
                same_target = validate_post_url('dy', url) == canonical
            except CreatorUrlValidationError:
                same_target = False
            if not same_target:
                reject('POST_TARGET_SOURCE_SUPERSEDED',
                    '该选帖原话之后出现了其他链接，请核对用户最新选择。'
                    '若用户已明确说明链接只是示例或保留原视频，可引用该完整原话通过 post_keep_quote 更新现有草案，无需重复询问；'
                    '若已明确换帖则提交最新选帖原话；只有含义不明确时才澄清目标。')


def resolve_target(configuration, *, application, principal, previous=None,
                   session_id='', application_turn_id='', draft_id='', source_quote=None, keep_quote=None):
    target = getattr(configuration, 'investigation', None)
    if getattr(target, 'mode', None) != 'detail':
        if keep_quote is not None:
            reject('POST_TARGET_TOOL_REQUIRED', '只有已保存的单帖草案可以保留作品目标。')
        return configuration
    old = getattr(previous, 'investigation', None)
    old = old if getattr(old, 'mode', None) == 'detail' else None
    if keep_quote is not None:
        if (source_quote is not None or not old or not old.target_source
                or configuration.platform != 'dy' or target.post_url != old.post_url
                or target.target_source not in (None, old.target_source)):
            reject('POST_TARGET_TOOL_REQUIRED', '保留操作只能沿用已保存的作品，不能创建或切换目标。')
        messages = task_user_messages(application=application, principal=principal,
            session_id=session_id, application_turn_id=application_turn_id,
            draft_id=draft_id, error_code='POST_TARGET_SOURCE_INVALID')
        # Intent is the Agent's explicit keep decision. Verify the complete real
        # message and chronology; never infer intent from URL presence or words.
        matches = [m for m in messages if keep_quote.strip() == m['content'].strip()]
        matches = [m for m in matches if m['source_turn'] == application_turn_id] or matches
        if len(matches) != 1:
            reject('POST_TARGET_SOURCE_INVALID', '请引用用户澄清保留当前视频的完整原话。')
        source = matches[0]
        if source['sequence'] < latest_sequence(old.target_source):
            reject('POST_TARGET_SOURCE_SUPERSEDED', '该澄清早于已保存的目标选择，请核对最新目标。')
        ensure_latest(messages, sequence=source['sequence'],
            original_url=old.target_source.original_url, canonical=old.post_url)
        preservation = PostTargetPreservation(source_turn_id=source['source_turn'],
            source_user_message_id=source['id'], source_sequence=source['sequence'], source_quote=keep_quote)
        provenance = old.target_source.model_copy(update={'preservation': preservation})
        return configuration.model_copy(update={'investigation': old.model_copy(update={'target_source': provenance})})
    if source_quote is None:
        # Public round trips omit private provenance. Only an unchanged saved
        # target may inherit it; caller-provided identities never confer authority.
        if (old and old.target_source and target.post_url == old.post_url
                and target.target_source in (None, old.target_source)):
            if application_turn_id:
                messages = task_user_messages(application=application, principal=principal,
                    session_id=session_id, application_turn_id=application_turn_id,
                    draft_id=draft_id, error_code='POST_TARGET_SOURCE_INVALID')
                ensure_latest(messages, sequence=latest_sequence(old.target_source),
                    original_url=old.target_source.original_url, canonical=old.post_url)
            return configuration.model_copy(update={'investigation': old})
        reject('POST_TARGET_TOOL_REQUIRED', '请通过当前调查对话明确选择要调查的视频。')
    if target.target_source is not None:
        reject('POST_TARGET_SOURCE_INVALID', '目标来源由后台核验，不能自行填写来源身份。')
    if configuration.platform != 'dy':
        reject('PLATFORM_MISMATCH', '单条视频调查目前仅支持抖音。')
    messages = task_user_messages(application=application, principal=principal,
        session_id=session_id, application_turn_id=application_turn_id,
        draft_id=draft_id, error_code='POST_TARGET_SOURCE_INVALID')
    matches = [m for m in messages if source_quote in m['content']]
    matches = [m for m in matches if m['source_turn'] == application_turn_id] or matches
    if len(matches) != 1:
        reject('POST_TARGET_SOURCE_INVALID', '请引用本次调查中用户明确选择该视频的原话。')
    source = matches[0]
    if old and old.target_source and source['sequence'] < latest_sequence(old.target_source):
        reject('POST_TARGET_SOURCE_SUPERSEDED', '该链接要求早于本次已保存的目标变更，请沿用最新目标。')
    urls = extract_share_urls(source_quote)
    if len(urls) != 1 or extract_share_urls(source['content']) != urls:
        reject('POST_TARGET_SOURCE_INVALID', '选帖原话需要包含唯一作品链接；多个目标请先澄清。')
    try:
        # Re-reading the same verified choice must not re-resolve a mutable
        # short link. A new user selection gets a new message identity.
        if old and old.target_source and source['id'] == old.target_source.source_user_message_id:
            canonical = old.post_url
        else:
            canonical = resolve_post_url('dy', source_quote)
        if target.post_url.strip() not in (source_quote.strip(), urls[0]):
            if validate_post_url('dy', target.post_url) != canonical:
                reject('POST_TARGET_MISMATCH', '草案链接与用户选择的视频不一致。')
    except CreatorUrlValidationError as exc:
        reject('INVALID_POST_URL', str(exc))
    ensure_latest(messages, sequence=source['sequence'], original_url=urls[0], canonical=canonical)
    provenance = PostTargetSource(principal=principal.id, session_id=session_id,
        source_turn_id=source['source_turn'], source_user_message_id=source['id'],
        source_sequence=source['sequence'], source_quote=source_quote, original_url=urls[0])
    return configuration.model_copy(update={'investigation': target.model_copy(update={
        'post_url': canonical, 'target_source': provenance})})

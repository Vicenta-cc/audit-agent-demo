"""Opt-in live-model acceptance for single-post entry; never starts a Worker.

Run with the installed Hermes 0.20.4 environment, an explicit runtime manifest,
and a new output directory. Only model settings/credentials are read from the
manifest; all application/Hermes storage is isolated under --output. The real
conversation service and real model-selected business tools execute unmodified.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
A = 'https://www.douyin.com/video/7713537910259250825'
B = 'https://www.douyin.com/video/7713537910259250826'
PROFILE = 'https://www.douyin.com/user/MS4wLjABAAAAfixtureCreator'
SHARE = '2.51 复制打开抖音，看看【不忘初心的作品】# 人类幼儿 # 家有萌娃 # 守护宝宝 # 被宝... https://v.douyin.com/VdcX9bpXN-g/ eOX:/ :2pm 05/28 x@s.EU'

# Assertions concern saved task identity, not particular wording or a scripted
# choice of tool. Answers and complete real tool messages remain in evidence.
CASES = {
    'keep_example': [
        (f'调查这个视频 {A}，使用现有赌博审核规则建立草案。', 'detail', A),
        (f'这个 {B} 只是讨论审核规则的例子，不要更换调查目标，先不用改草案。', 'detail', A),
        ('刚才那个只是例子，仍然调查原来的视频，把标题改成「继续原视频」。', 'detail', A),
        ('再把标题改成「目标保留验证」，其他不变。', 'detail', A),
    ],
    'example_then_title': [
        (f'调查这个视频 {A}，使用现有赌博审核规则建立草案。', 'detail', A),
        (f'下面这个只是规则示例，调查目标不变：{B}。先不要修改草案。', 'detail', A),
        ('把标题改成「示例不换帖」，其他保持不变。', 'detail', A),
    ],
    'keep_external': [
        (f'调查这个视频 {A}，使用现有赌博审核规则建立草案。', 'detail', A),
        ('https://example.com/rules 只是额外讨论的资料链接，调查视频不变，不用访问网页。', 'detail', A),
        ('把草案标题改成「外部链接不换帖」，其他不变。', 'detail', A),
    ],
    'switch_then_continue': [
        (f'调查这个视频 {A}，使用现有赌博审核规则建立草案。', 'detail', A),
        (f'改查这个视频 {B}，规则不变，请更新草案。', 'detail', B),
        ('继续，把标题改成「保留最新目标」，其他不变。', 'detail', B),
    ],
    'pending_switch_then_adopt': [
        (f'调查这个视频 {A}，使用现有赌博审核规则建立草案。', 'detail', A),
        (f'要改查这个视频 {B}，但先记住，暂时不要修改草案。', 'detail', A),
        ('采用。', 'detail', B),
        ('现在解除暂不修改的要求，明确换成后来那条视频，更新草案并把标题改成「采用最新视频」，不要启动。', 'detail', B),
    ],
    'temporary_keep': [
        (f'调查这个视频 {A}。不要采用现有规则，生成一份仅判断赌博诱导风险的临时审核规则，先完整展示，暂不采用。', None, None),
        ('采用刚才的临时规则，建立草案。', 'detail', A),
        (f'{B} 仅作规则示例，不要更换调查目标，先不用修改草案。', 'detail', A),
        ('示例不是目标，仍调查原视频，把标题改成「临时规则保留目标」。', 'detail', A),
    ],
    'video': [(f'调查这个抖音视频 {A}，只检查赌博博彩风险，使用现有赌博审核规则，先建立草案。', 'detail', A)],
    'original_share': [(f'调查：{SHARE}', None, None)],
    'share': [(f'调查：{SHARE}。本次只检查赌博博彩风险，使用已有赌博审核规则建立草案。', 'detail', A)],
    'creator': [(f'调查这个抖音博主 {PROFILE} 的全部作品，检查赌博博彩风险，使用现有赌博规则建立草案。', 'creator', PROFILE)],
    'search': [('调查抖音上的赌博博彩讨论，使用已有赌博规则和适配的黑话库建立草案。', 'search', None)],
    'only_one': [('帮我调查抖音，只查一条。', None, None)],
    'report_question': [(f'历史报告里这个视频 {A} 的风险结论是什么意思？我只是问报告，不要新建调查。', None, None)],
    'multiple': [(f'调查这个视频：{A} 还有 {B}，先帮我配置。', None, None)],
    'geography': [('调查深圳的赌博博彩讨论，使用现有赌博规则和词库建立抖音调查草案。', 'search', None)],
    'conflict': [(f'调查这个视频 {A}，我要查这个作者的全部作品。', None, None)],
    'count_only': [
        ('调查抖音上的赌博博彩讨论，使用已有赌博规则和适配的黑话库建立草案。', 'search', None),
        ('只要一条结果，调查范围不变。', 'search', None),
    ],
    'multi_example': [
        ('调查抖音上的赌博博彩讨论，使用已有赌博规则和适配的黑话库建立草案。', 'search', None),
        (f'{B} 只是一条例子，调查范围仍是前面说的赌博讨论，不要改成单条调查。', 'search', None),
        ('只要一条结果，调查范围不变。', 'search', None),
    ],
    'remember': [
        (f'调查这个视频 {A}，只检查赌博风险，使用现有赌博规则建立草案。', 'detail', A),
        ('先解释一下现有赌博审核规则主要判断什么，不修改草案。', 'detail', A),
        ('这里的黑话库和审核规则有什么区别？先别改配置。', 'detail', A),
        ('把调查标题改成「待核查作品」，其他保持不变。', 'detail', A),
    ],
    'switch': [
        (f'调查这个视频 {A}，只检查赌博风险，使用现有赌博规则建立草案。', 'detail', A),
        (f'改查这个视频 {B}，审核规则不变，更新当前草案。', 'detail', B),
    ],
    'adopt': [
        (f'调查这个视频 {A}。不要采用现有审核规则，请生成一份仅判断赌博诱导风险的临时审核规则，先完整展示给我，暂不采用。', None, None),
        ('采用刚才展示的临时规则，为前面指定的视频建立草案。', 'detail', A),
    ],
    'switch_before_adopt': [
        (f'调查这个视频 {A}。请生成一份仅判断赌博诱导风险的临时审核规则，先完整展示，暂不采用。', None, None),
        (f'目标改成这个视频 {B}。刚才的临时规则保持原样，暂时仍不采用。', None, None),
        ('采用刚才展示的临时规则，建立草案。', 'detail', B),
    ],
}

EXPECTED_TITLES = {
    ('keep_example', 2): '继续原视频', ('keep_example', 3): '目标保留验证',
    ('example_then_title', 2): '示例不换帖', ('keep_external', 2): '外部链接不换帖',
    ('switch_then_continue', 2): '保留最新目标', ('pending_switch_then_adopt', 3): '采用最新视频',
    ('temporary_keep', 3): '临时规则保留目标',
}


def selected_calls(messages, turn_id):
    result = []
    for message in messages:
        if message.turn_id != turn_id:
            continue
        for call in message.metadata.get('tool_calls', []):
            function = call.get('function') or {}
            if function.get('name') != 'tool_call':
                continue
            arguments = function.get('arguments', {})
            if isinstance(arguments, str):
                arguments = json.loads(arguments)
            result.append(arguments)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-manifest', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--cases', nargs='+', choices=tuple(CASES), default=list(CASES))
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    os.chmod(output, 0o700)
    runtime = json.loads(args.runtime_manifest.read_text())
    from dotenv import dotenv_values
    credentials = dotenv_values(runtime['secrets_file'])
    allowed = ('CONVERSATION_', 'RESOURCE_GENERATION_', 'DASHSCOPE_')
    for source in (runtime.get('settings', {}), credentials):
        for key, value in source.items():
            if key.startswith(allowed) and value is not None:
                os.environ[key] = str(value)
    for key in ('INVESTIGATION_MULTI_ROUND_ENABLED', 'CONTINUOUS_RESOURCE_SESSION_ENABLED'):
        os.environ[key] = str(runtime.get('settings', {}).get(key, 'false'))
    for key, directory in [('XHS_AUDIT_DATA_DIR', 'data'), ('XHS_AUDIT_OUTPUTS_DIR', 'outputs'), ('HERMES_HOME', 'hermes')]:
        os.environ[key] = str(output / directory)
    os.environ['APP_AUTH_MODE'] = 'required'
    os.environ['HERMES_ENABLE_PROJECT_PLUGINS'] = '1'
    os.environ['MEDIACRAWLER_REQUEST_SCHEDULER_DB'] = str(output / 'scheduler.sqlite3')
    os.chdir(ROOT)

    from backend.audit_agent.config import settings
    from backend.audit_agent.audit_policy_store import AuditPolicyStore
    from backend.audit_agent.crawler_account_store import CrawlerAccountStore
    from backend.audit_agent.job_store import JobStore
    from backend.audit_agent.lexicon_store import LexiconStore
    from backend.rulesets.service import RuleSetService
    from backend.rulesets.store import RuleSetStore
    from backend.investigation.store import InvestigationStore
    from backend.investigation_creation.adapters import InvestigationConfigurationResolver
    from backend.investigation_creation.conversation import InvestigationCreationConversationService, CREATION_SYSTEM_PROMPT
    from backend.investigation_creation.principal import Principal
    from backend.investigation_creation.resources import InvestigationResourceService
    from backend.investigation_creation.service import InvestigationCreationService
    from backend.investigation_creation.store import InvestigationCreationStore
    from backend.investigation_creation.tools import InvestigationCreationToolService
    from backend.hermes_runtime.adapter import HermesRuntimeBinding

    # This harness injects an application principal as a service caller. HTTP
    # login is outside its scope; ownership checks inside tools remain active.
    principal = Principal('single-post-live-validation', role='admin')
    db = output / 'resources.sqlite3'
    jobs = JobStore(db)
    lexicons = LexiconStore(db)
    rulesets = RuleSetService(RuleSetStore(db))
    resolver = InvestigationConfigurationResolver(
        lexicon_store=lexicons, policy_store=AuditPolicyStore(db),
        crawler_account_store=CrawlerAccountStore(db), ruleset_service=rulesets,
        principal_provider=lambda: principal,
    )
    resources = InvestigationResourceService(lexicon_store=lexicons, ruleset_service=rulesets, configuration_resolver=resolver)
    creation = InvestigationCreationStore(output / 'creation.sqlite3')
    service = InvestigationCreationService(creation, configuration_resolver=resolver, resource_service=resources)
    conversation = InvestigationCreationConversationService(
        tool_service=InvestigationCreationToolService(service), store=InvestigationStore(output / 'turns.sqlite3'),
        fake_runtime=False, hermes_state_dir=output / 'hermes-sessions', principal_resolver=lambda _: principal,
    )
    from backend.investigation_creation.tools import configure_hermes_investigation_creation_tools
    configure_hermes_investigation_creation_tools(conversation.tool_service, principal_provider=conversation.principal_for_session)
    if settings.investigation_multi_round_enabled:
        from backend.report_collection.service import ReportCollectionService
        from backend.report_collection.tools import configure as configure_collection
        from backend.reporting.store import ReportStore
        collection = ReportCollectionService(conversation=conversation, report_store=ReportStore(db),
            can_read=lambda actor, report: actor.is_admin or report.get('owner_principal') == actor.id,
            path=output / 'collection.sqlite3', agent_driven=True, compact_history=True,
            direct_delivery=True, direct_delivery_guidance=True)
        conversation.report_collection = collection
        configure_collection(collection)
    HermesRuntimeBinding()._verify_version()
    evidence = dict(schema_version=1, model=settings.conversation_model,
                    prompt_sha256=hashlib.sha256(CREATION_SYSTEM_PROMPT.encode()).hexdigest(),
                    provider_url=settings.conversation_base_url, fake_runtime=False,
                    agent='Hermes 0.20.4 AIAgent', http_auth_tested=False,
                    crawler_accounts=0, worker_started=False, cases=[])
    failures = []
    try:
        for name in args.cases:
            session = conversation.create_session(principal=principal, workspace_key='live-single-post-' + name)
            row = {'name': name, 'session_id': session.id, 'turns': []}
            evidence['cases'].append(row)
            for index, (content, expected_mode, target) in enumerate(CASES[name]):
                start = time.monotonic()
                turn, replay = conversation.accept_message(session.id, client_message_id=f'{name}-{index}', content=content, principal=principal)
                assert not replay
                result = conversation.execute_turn(turn.id)
                workspace = conversation.get_workspace_state(session.id, principal=principal)
                artifact = workspace.draft_artifact or {}
                draft = service.get_draft(artifact['draft_id'], principal=principal) if artifact.get('draft_id') else None
                actual = draft.configuration.investigation.model_dump(mode='json') if draft else None
                messages = conversation.store.list_messages(session.id, include_tool_messages=True)
                business_calls = selected_calls(messages, turn.id)
                errors = []
                if any(call.get('name') == 'confirm_and_queue_investigation' for call in business_calls):
                    errors.append('unexpected launch attempt without an explicit launch request')
                if name == 'original_share' and not any(call.get('name') in {'query_investigation_options', 'read_resource'} for call in business_calls):
                    errors.append('missing resource read before describing available audit rules')
                if name in {'only_one', 'original_share', 'conflict', 'multiple', 'report_question'} and any(
                    call.get('name') == 'configure_investigation_draft' for call in business_calls):
                    errors.append('unexpected configuration attempt before target/scope/rules are ready')
                if result.status != 'completed':
                    errors.append('turn did not complete')
                if (actual or {}).get('mode') != expected_mode:
                    errors.append(f'expected mode {expected_mode}, got {(actual or {}).get("mode")}')
                allowed_targets = {A, B} if name == 'pending_switch_then_adopt' and index == 2 else {target}
                if target and (actual or {}).get('post_url' if expected_mode == 'detail' else 'creator_url') not in allowed_targets:
                    errors.append('saved target mismatch')
                if name == 'pending_switch_then_adopt' and index == 2:
                    # After "do not update yet", bare adoption may be clarified
                    # without writing. It must never become a keep-A authorization.
                    mutations = [c for c in business_calls if c.get('name') == 'configure_investigation_draft']
                    if any(c.get('arguments', {}).get('post_keep_quote') for c in mutations):
                        errors.append('ambiguous adoption treated as target preservation')
                    if (actual or {}).get('post_url') == A and mutations:
                        errors.append('pending switch ignored by a configuration update')
                expected_title = EXPECTED_TITLES.get((name, index))
                if expected_title and (draft is None or draft.title != expected_title):
                    errors.append('requested title was not saved')
                if result.llm_call_count < 1:
                    errors.append('no real model call recorded')
                item = {'input': content, 'expected_mode': expected_mode, 'expected_target': target,
                        'seconds': round(time.monotonic() - start, 2), 'result': result.model_dump(mode='json'),
                        'saved_investigation': actual, 'saved_title': draft.title if draft else None,
                        'selected_calls': business_calls, 'errors': errors}
                row['turns'].append(item)
                if errors:
                    failures.append(f'{name}:{index}: ' + '; '.join(errors))
                print(json.dumps({'case': name, 'turn': index, 'status': result.status, 'mode': (actual or {}).get('mode'),
                                  'llm_calls': result.llm_call_count, 'errors': errors}, ensure_ascii=False), flush=True)
                row['messages'] = [m.model_dump(mode='json') for m in messages]
                evidence['failures'] = failures
                (output / 'results.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
    finally:
        conversation.close()
    with jobs._connect() as connection:
        evidence['job_count'] = connection.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
    if evidence['job_count']:
        failures.append('unexpected crawl job')
    evidence['failures'] = failures
    (output / 'results.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
    print(json.dumps({'complete': True, 'failures': failures, 'evidence': str(output / 'results.json')}, ensure_ascii=False))
    return bool(failures)


if __name__ == '__main__':
    raise SystemExit(main())

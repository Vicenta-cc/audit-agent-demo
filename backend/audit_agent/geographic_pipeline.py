"""Crawler ports for the shared geographic executor, after Run/Job verification."""
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path

from .crawler_adapter import CrawlOutput, CrawlerAuthenticationError, CrawlerVerificationError
from .geographic_bridge import GeographicBridge
from .geographic_delivery import GeographicDelivery
from .geographic_execution_store import GeographicExecutionStore
from .crawler_route import CollectionRouteError
from .geographic_recovery import GeographicCaptureDeferred
from .ingestion import content_identity, comment_content_identity
from .scoped_execution import ScopedExecution
from .scoped_selection import digest
from .geographic_mentions import is_mention_plan


class GeographicPipeline:
    def __init__(self, *, plan, binding, crawler, ingestion, state_path, save_root,
                 risk_client, geo_client, accounts, lease_fence, stop, route_operation,
                 on_delivery=lambda refs: None, retire=lambda account, error: None,
                 started_callback=None, progress_callback=None, on_progress=lambda report: None,
                 state_lock=None, prepare_delivery=None, recovery_runner=None):
        if recovery_runner is not None and (
                recovery_runner.recovery.run_id != binding['run_id']
                or recovery_runner.pool.job_id != binding['job_id']
                or recovery_runner.pool.execution[1:] != (binding['run_id'], recovery_runner.recovery.claim_token)
                or recovery_runner.pool.recovery is not recovery_runner.recovery):
            raise ValueError('geographic shared recovery Run/Job identity mismatch')
        self.recovery_runner = recovery_runner
        self.crawler, self.ingestion = crawler, ingestion
        self.root = Path(save_root) / 'geographic'
        self.stop, self.on_delivery, self.retire = stop, on_delivery, retire
        self.route_operation = route_operation
        self._detail_route = ExitStack()
        self._detail_route_context = None
        self.prepare_delivery = prepare_delivery
        self.started_callback, self.progress_callback = started_callback, progress_callback
        self.on_progress = on_progress
        self.accounts = {a['id']: deepcopy(a) for a in accounts if a.get('id')}
        if not self.accounts and recovery_runner is None:
            raise ValueError('geographic execution requires leased account identities')
        self.cursor = 0
        self.bridge = GeographicBridge(plan,
            expected_identity={k: binding[k] for k in ('owner', 'session_id', 'draft_id', 'revision')},
            expected_plan_digest=binding['p2_digest'],
            execution_id=digest({'run_id': binding['run_id'], 'job_id': binding['job_id'],
                                 'p2_digest': binding['p2_digest']}),
            run_id=binding['run_id'], job_id=binding['job_id'], config_hash=binding['config_hash'],
            risk_client=risk_client, geo_client=geo_client)
        projection = self.bridge.plan
        self.store = GeographicExecutionStore(state_path,
            projection['binding'] | projection['runtime_binding'], projection['plan_digest'], lease_fence,
            state_lock=state_lock, **({'recovery_snapshot': recovery_runner.recovery.snapshot}
                                     if recovery_runner is not None else {}))
        self.sink = GeographicDelivery(ingestion, self.store, projection, self.root / 'delivered')
        from .geographic_mention_execution import MentionExecution
        executor = MentionExecution if is_mention_plan(projection) else ScopedExecution
        self.execution = executor(self.store, projection, capture=self.capture,
            risk=self.risk, geo=self.geo, detail=self.detail,
            deliver=self.deliver, validate_geo=self.bridge.validate_geo,
            account=self.account, rotate=self.rotate, stop=stop, checkpoint=self.progress,
            durable_geo_attempts=not is_mention_plan(projection),
            **(dict(collect_detail=self.collect_detail, reconcile_recovery=self.reconcile_recovery,
                    reconcile_capture=self.reconcile_capture) if recovery_runner is not None else {}))

    def progress(self, stage, payload):
        if stage == 'after_settle':
            allowed = self.execution.read_state(lambda s: s['reviews'].get(payload['attempt_id'], {}).get('allowed'))
            if not allowed or self.stop():
                self._detail_route.close()
        self.on_progress(self.execution.report() | {'stage': stage, 'progress': deepcopy(payload)})

    def fence(self):
        # A fresh transaction rejects a stale worker before each external action.
        self.execution.read_state(lambda s: None)

    def account(self, query):
        ids = list(self.accounts)
        if not ids:
            raise CrawlerAuthenticationError('geographic account pool exhausted')
        selected = ids[self.cursor % len(ids)]
        self.cursor += 1
        return selected

    def rotate(self, query, account_id, error):
        self.fence()
        self._retire_account(account_id, error)
        error.triage_rotation_stop = True  # Never restart all queries via the outer legacy loop.
        if isinstance(error, CrawlerVerificationError):
            return None
        return self.account(query) if self.accounts else None

    def _retire_account(self, account_id, error):
        removed = self.accounts.pop(account_id, None)
        if removed:
            self.retire(removed, error)

    @staticmethod
    def original(item, key, keyword):
        # Only crawler identity/context aliases are supplied here. Text, comments,
        # verification and follower fields remain byte-for-byte values from capture.
        item = deepcopy(item)
        if item.get('post_id') not in (None, '', key):
            raise ValueError('crawler post identity conflict')
        item.update(post_id=key, source_keyword=keyword)
        return item

    def capture(self, plan, query):
        if self.recovery_runner is not None:
            return self._recovery_capture(plan, query)
        self._detail_route.close()
        collection = self.bridge.p2.collection
        params = collection.effective_parameters
        account_id = self.account(query)
        if is_mention_plan(plan) and query['round_index'] > 1:
            previous = next(q for q in plan['queries'] if q['logical_query_id'] == query['logical_query_id']
                            and q['round_index'] == query['round_index'] - 1)
            account_id = self.execution.read_state(lambda s: s['queries'][previous['query_id']]['capture_account'])
            if account_id not in self.accounts:
                raise CrawlerAuthenticationError('geographic search session account is not leased')
        self.progress('capture_started', {'query_id': query['query_id'], 'query': query['query']})
        for attempt in range(2):
            self.fence()
            if self.stop():
                raise RuntimeError('geographic capture incomplete: stopped')
            account = self.accounts[account_id]
            continuation = {}
            if is_mention_plan(plan):
                from .geographic_capture_state import prepare_continuation
                continuation['geographic_continuation'] = prepare_continuation(
                    plan['execution_id'], query['logical_query_id'], query['query_id'])
            try:
                with self._acquire_route(account_id) as route_context:
                    self.fence()
                    output = self.crawler.run_search(platform=plan['platform'], keyword=query['query'],
                        start_page=params.start_page, max_notes=collection.candidate_count,
                        max_total_notes=collection.candidate_count, max_comments=collection.candidate_comment_limit,
                        max_concurrency=params.max_concurrency, max_items_per_minute=params.max_items_per_minute,
                        get_sub_comment=False, collect_comments=collection.collect_comments and collection.candidate_comment_limit > 0,
                        collect_media=False, save_root=self.root/'candidates'/query['query_id']/str(attempt),
                        fetch_author_profile=True,
                        skip_profile_verify_regex='|'.join(plan['risk_config']['parameters']['official_verify_patterns']),
                        stream_items=False, content_callback=None, stop_checker=self.stop,
                        auth_state=account['auth_state'], account_id=account_id, route_context=route_context,
                        started_callback=self.started_callback, search_sort=params.search_sort,
                        reusable_content_db=None, current_task_id=plan['runtime_binding']['job_id'],
                        **continuation)
                self.started_callback = None
            except (CrawlerAuthenticationError, CrawlerVerificationError) as error:
                if is_mention_plan(plan):
                    # A persisted search session belongs to its original account.
                    # Restarting this batch under another account cannot safely
                    # preserve its cursor, pending page or profile request budget.
                    self._retire_account(account_id, error)
                    error.triage_rotation_stop = True
                    raise
                replacement = self.rotate(query, account_id, error)
                if attempt or replacement is None:
                    raise
                account_id = replacement
                continue
            self.fence()
            if self.stop():
                raise RuntimeError('geographic capture incomplete: stopped')
            keys = [content_identity(item, plan['platform']) for item in output.contents]
            if any(not key for key in keys):
                raise ValueError('capture contains unidentified content')
            audited = self.ingestion.analyzed_content_keys(plan['platform'], keys)
            occurrences = []
            for rank, (key, item) in enumerate(zip(keys, output.contents), 1):
                comments = [c for c in output.comments if comment_content_identity(c, plan['platform']) == key]
                occurrence = self.bridge.occurrence(query['query_id'], key, rank,
                    self.original(item, key, query['query']), comments)
                occurrence['already_audited'] = key in audited
                occurrences.append(occurrence)
            continuation_result = {}
            if is_mention_plan(plan):
                receipt = output.continuation
                expected = continuation['geographic_continuation']
                if (not isinstance(receipt, dict) or receipt.get('status') != 'complete'
                        or type(receipt.get('exhausted')) is not bool
                        or receipt.get('count') != len(occurrences)
                        or any(receipt.get(k) != expected[k] for k in ('scope_id', 'query_id', 'batch_id'))):
                    raise ValueError('geographic capture continuation receipt mismatch')
                continuation_result = {'continuation': deepcopy(receipt)}
            return {'occurrences': occurrences, 'account_id': account_id, **continuation_result,
                    'capture_parameters': deepcopy(query['capture_parameters']),
                    'observed_parameters': {'max_notes': collection.candidate_count,
                        'max_comments': collection.candidate_comment_limit,
                        'collect_comments': collection.collect_comments and collection.candidate_comment_limit > 0,
                        'collect_media': False, 'get_sub_comment': False,
                        'start_page': params.start_page, 'search_sort': params.search_sort,
                        'max_concurrency': params.max_concurrency}}

    def risk(self, plan, query, occurrence):
        self.fence()
        self.progress('risk_started', {'query_id': query['query_id'], 'query': query['query'],
            'occurrence_id': occurrence['occurrence_id'], 'rank': occurrence['rank']})
        return self.bridge.risk(plan, query, occurrence)

    def geo(self, plan, query, occurrence, *, attempt_state=None, on_attempt=None):
        self.fence()
        self.progress('geo_started', {'query_id': query['query_id'], 'query': query['query'],
            'occurrence_id': occurrence['occurrence_id'], 'rank': occurrence['rank']})
        return self.bridge.geo(plan, query, occurrence, attempt_state=attempt_state, on_attempt=on_attempt)

    def detail(self, occurrence, attempt, *, account_id, content_callback):
        self.fence()
        if account_id not in self.accounts:
            # An account used by the old worker is not automatically authorized
            # or leased by its replacement. Preserve uncertainty for reconciliation.
            error = CrawlerAuthenticationError('saved detail account is not leased')
            error.triage_rotation_stop = True
            raise error
        params = self.bridge.p2.collection.effective_parameters
        # Retain only this attempt's source route through approved delivery.
        # Completed or empty earlier details cannot accumulate account/exit leases.
        self._detail_route.close()
        try:
            route_context = self._detail_route.enter_context(self._acquire_route(account_id))
            self._detail_route_context = route_context
            self.fence()
            output = self.crawler.run_detail(platform=occurrence['platform'], content_id=occurrence['content_key'],
                source_keyword=occurrence['source_keyword'], max_comments=self.bridge.p2.collection.detail_comment_limit,
                max_concurrency=params.max_concurrency, max_items_per_minute=params.max_items_per_minute,
                get_sub_comment=params.get_sub_comment, collect_comments=params.collect_comments,
                collect_media=params.collect_media, save_root=self.root/'details'/attempt['attempt_id'],
                progress_callback=self.progress_callback, content_callback=content_callback,
                stream_items=False, stop_checker=self.stop,
                auth_state=self.accounts[account_id]['auth_state'], account_id=account_id,
                route_context=route_context, started_callback=None)
        except (CrawlerAuthenticationError, CrawlerVerificationError) as error:
            self._detail_route.close()
            self.fence()
            # Both the first failure and the exhausted retry retire their account.
            # The shared executor alone owns whether the query gets one retry.
            self._retire_account(account_id, error)
            error.triage_rotation_stop = True
            raise
        except BaseException:
            self._detail_route.close()
            raise
        self.fence()
        if self.stop():
            raise RuntimeError('geographic detail incomplete: stopped')
        if not output.contents:
            self._detail_route.close()
            return None
        if len(output.contents) != 1 or content_identity(output.contents[0], occurrence['platform']) != occurrence['content_key']:
            raise ValueError('detail returned unexpected content identity')
        comments = [c for c in output.comments if comment_content_identity(c, occurrence['platform']) == occurrence['content_key']]
        return self.bridge.normalize({'platform': occurrence['platform'], 'content_key': occurrence['content_key'],
            'post': self.original(output.contents[0], occurrence['content_key'], occurrence['source_keyword']),
            'comments': deepcopy(comments), 'source_queries': [occurrence['source_keyword']]})

    def deliver(self, content, *, idempotency_key, binding):
        try:
            self.fence()
            if self.prepare_delivery is not None:
                self.prepare_delivery(content,
                    binding=binding | self.bridge.plan['binding'] | self.bridge.plan['runtime_binding'],
                    root=self.root, route=self._detail_route_context, fence=self.fence)
            receipt = self.sink.deliver(content, idempotency_key=idempotency_key, binding=binding)
            # Whole audit only consumes durable local media. Close the original
            # route before queueing so the next capture can acquire its capacity.
            self._detail_route.close()
            self._detail_route_context = None
            self.fence()
            self.on_delivery(receipt['refs'])
            return receipt
        finally:
            self._detail_route.close()
            self._detail_route_context = None

    @contextmanager
    def _acquire_route(self, account_id):
        # Only entry failures prove the crawler has not started. Never reclassify
        # an identical error raised by the crawler body or route cleanup.
        with ExitStack() as stack:
            try:
                route = stack.enter_context(self.route_operation(account_id))
            except CollectionRouteError as exc:
                if exc.code in {"PROXY_BUSY", "SUPPLEMENT_DEFERRED"}:
                    raise GeographicCaptureDeferred(exc.code) from exc
                raise
            yield route

    def run(self):
        try:
            report = self.execution.run()
        finally:
            self._detail_route.close()
        _, refs = self.ingestion.validated_selection_for_task(self.bridge.plan['runtime_binding']['job_id'])
        # Read only durable approved membership; never scan candidate/detail folders.
        output = CrawlOutput(self.bridge.plan['platform'], [r['item'] for r in refs],
                             [c for r in refs for c in r.get('comments', [])], self.root)
        return report, output

    def _work_id(self, phase, identity):
        return 'geographic-' + phase + '-' + digest([self.bridge.plan['execution_id'], identity])

    def _successful_read(self, work_id):
        from .collection_recovery_runner import RecoveryDeferred
        from .collection_recovery import read_is_success
        state = self.recovery_runner.recovery.snapshot()
        candidates = [(aid, a) for aid, a in state['attempts'].items()
            if a.get('work_id') == work_id and a['status'] == 'settled'
            and read_is_success(a)]
        if len(candidates) != 1:
            raise RecoveryDeferred('geographic_success_identity_unresolved')
        return candidates[0]

    def _capture_result(self, plan, query, output, actual):
        from .geographic_capture_state import validate_recovery_continuation_receipt
        self.fence()
        if self.stop():
            raise RuntimeError('geographic capture incomplete: stopped')
        receipt = output.continuation
        expected = dict(scope_id=plan['execution_id'], query_id=query.get('logical_query_id', query['query_id']),
            batch_id=query['query_id'], read_identity=actual['read_result']['receipt']['identity'],
            auth_generation=actual['auth_generation'])
        if (not isinstance(receipt, dict) or receipt.get('status') != 'complete'
                or type(receipt.get('exhausted')) is not bool or receipt.get('count') != len(output.contents)
                or any(receipt.get(k) != expected[k] for k in ('scope_id', 'query_id', 'batch_id'))):
            raise ValueError('geographic capture continuation receipt mismatch')
        validate_recovery_continuation_receipt(receipt, expected)
        for item in output.contents:
            self._validate_recovery_source(item, work_id=self._work_id('search', query['query_id']))
        keys = [content_identity(item, plan['platform']) for item in output.contents]
        if any(not key for key in keys) or len(set(keys)) != len(keys):
            raise ValueError('capture contains unidentified or duplicate content')
        audited = self.ingestion.analyzed_content_keys(plan['platform'], keys)
        occurrences = []
        for rank, (key, item) in enumerate(zip(keys, output.contents), 1):
            comments = [c for c in output.comments if comment_content_identity(c, plan['platform']) == key]
            occurrence = self.bridge.occurrence(query['query_id'], key, rank,
                self.original(item, key, query['query']), comments)
            occurrence['already_audited'] = key in audited
            occurrences.append(occurrence)
        collection = self.bridge.p2.collection
        params = collection.effective_parameters
        return dict(occurrences=occurrences, account_id=actual['account_id'], continuation=deepcopy(receipt),
            capture_parameters=deepcopy(query['capture_parameters']),
            observed_parameters=dict(max_notes=collection.candidate_count, max_comments=collection.candidate_comment_limit,
                collect_comments=collection.collect_comments and collection.candidate_comment_limit > 0,
                collect_media=False, get_sub_comment=False, start_page=params.start_page,
                search_sort=params.search_sort, max_concurrency=params.max_concurrency))

    def _recovery_capture(self, plan, query):
        from .geographic_capture_state import prepare_recovery_continuation
        from .on_demand_accounts import account_auth_generation
        self._detail_route.close()
        collection = self.bridge.p2.collection
        params = collection.effective_parameters
        work_id = self._work_id('search', query['query_id'])
        descriptor = dict(geographic_execution_id=plan['execution_id'], query_id=query['query_id'],
                          query=deepcopy(query), plan_digest=plan['plan_digest'])
        self.progress('capture_started', {'query_id': query['query_id'], 'query': query['query']})

        def read(claimed, route, directory):
            self.fence()
            continuation = prepare_recovery_continuation(plan['execution_id'],
                query.get('logical_query_id', query['query_id']), query['query_id'],
                auth_generation=account_auth_generation(claimed.account))
            output = self.crawler.run_search(platform=plan['platform'], keyword=query['query'],
                start_page=params.start_page, max_notes=collection.candidate_count,
                max_total_notes=collection.candidate_count, max_comments=collection.candidate_comment_limit,
                max_concurrency=params.max_concurrency, max_items_per_minute=params.max_items_per_minute,
                get_sub_comment=False, collect_comments=collection.collect_comments and collection.candidate_comment_limit > 0,
                collect_media=False, save_root=directory, fetch_author_profile=True,
                skip_profile_verify_regex='|'.join(plan['risk_config']['parameters']['official_verify_patterns']),
                stream_items=False, content_callback=None, stop_checker=self.stop,
                auth_state=claimed.auth_state, account_id=claimed.account['id'], route_context=route,
                started_callback=self.started_callback, search_sort=params.search_sort,
                reusable_content_db=None, current_task_id=plan['runtime_binding']['job_id'],
                geographic_continuation=continuation)
            self.started_callback = None
            return output

        output = self.recovery_runner.read(work_id, 'search', descriptor, read)
        _, actual = self._successful_read(work_id)
        return self._capture_result(plan, query, output, actual)

    def reconcile_capture(self, query):
        work_id = self._work_id('search', query['query_id'])
        for completed_id, descriptor, output in self.recovery_runner.completed_reads('search'):
            if completed_id == work_id:
                if descriptor.get('query') != query or descriptor.get('geographic_execution_id') != self.bridge.plan['execution_id']:
                    raise ValueError('geographic completed capture binding mismatch')
                _, actual = self._successful_read(work_id)
                return self._capture_result(self.bridge.plan, query, output, actual)
        # The query still owns its original capturing claim. A settled failed
        # READ with an explicit recovery decision may resume that same work;
        # absence of a successful output alone is never permission to replay.
        from .collection_recovery import Action, effective_disposition, read_needs_recovery
        from .collection_recovery_reconcile import _artifact
        state = self.recovery_runner.recovery.snapshot()
        attempts = [(key, value) for key, value in state['attempts'].items()
                    if value.get('work_id') == work_id]
        if attempts:
            attempt_id, attempt = max(attempts, key=lambda pair: pair[1]['sequence'])
            decision = effective_disposition(attempt)
            if (attempt.get('status') == 'settled' and attempt.get('effect') == 'read'
                    and read_needs_recovery(attempt)
                    and decision.get('action') in {Action.RETRY_CURRENT.value, Action.SWITCH_ACCOUNT.value}):
                _artifact(self.recovery_runner, attempt_id, attempt)
                return self._recovery_capture(self.bridge.plan, query)
        return None

    def _validate_recovery_source(self, item, *, work_id, actual=None, route=None):
        from .ingestion import _validated_collection_source
        source = _validated_collection_source(item.get('collection_route_provenance'))
        plan = self.bridge.plan
        state = self.recovery_runner.recovery.snapshot()
        candidates = [a for a in state['attempts'].values()
            if a.get('work_id') == work_id and a.get('account_id') == source['source_account_id']
            and a.get('route_id') == source.get('operation_id')]
        if (source['source_task_id'] != plan['runtime_binding']['job_id'] or not candidates
                or actual is not None and (actual['account_id'] != source['source_account_id']
                                           or actual['route_id'] != source.get('operation_id'))
                or route is not None and (source.get('observed_exit_ip') != route.snapshot.observed_exit_ip
                                          or source.get('exit_generation') != route.snapshot.exit_generation)):
            raise ValueError('geographic recovery source does not match actual READ Route')
        return source

    def _normalize_detail(self, occurrence, output, *, actual=None, route=None):
        if not output.contents:
            return None
        if len(output.contents) != 1 or content_identity(output.contents[0], occurrence['platform']) != occurrence['content_key']:
            raise ValueError('detail returned unexpected content identity')
        self._validate_recovery_source(output.contents[0],
            work_id=self._work_id('detail', occurrence['occurrence_id']), actual=actual, route=route)
        comments = [c for c in output.comments if comment_content_identity(c, occurrence['platform']) == occurrence['content_key']]
        return self.bridge.normalize(dict(platform=occurrence['platform'], content_key=occurrence['content_key'],
            post=self.original(output.contents[0], occurrence['content_key'], occurrence['source_keyword']),
            comments=deepcopy(comments), source_queries=[occurrence['source_keyword']]))

    def _retire_known_detail_reads(self):
        state = self.recovery_runner.recovery.snapshot()
        attempts = self.execution.read_state(lambda s: list(s['attempts'].values()))
        for attempt in attempts:
            binding = attempt.get('recovery_binding')
            if attempt['status'] != 'collecting' or not binding:
                continue
            read = state['attempts'].get(binding['read_id'], {})
            if self.store._retryable_recovery_read(attempt, read, state):
                self.store.fail_recovery_read(self.execution.execution_id, attempt['attempt_id'],
                    'recovery-failed:' + binding['read_id'])

    def collect_detail(self, occurrence):
        from .crawler_read_operation import current_read_operation
        plan = self.bridge.plan
        work_id = self._work_id('detail', occurrence['occurrence_id'])
        descriptor = dict(geographic_execution_id=plan['execution_id'], occurrence_id=occurrence['occurrence_id'],
                          plan_digest=plan['plan_digest'], occurrence_digest=digest(occurrence))
        current = {}
        params = self.bridge.p2.collection.effective_parameters

        def read(claimed, route, directory):
            self.fence()
            self._retire_known_detail_reads()
            identity = current_read_operation().identity
            attempt = self.store.begin_attempt(plan['execution_id'], occurrence['occurrence_id'],
                'recovery-begin:' + identity.attempt_id, claimed.account['id'],
                recovery_read_id=identity.attempt_id, recovery_operation_token=identity.operation_token,
                recovery_work_id=work_id, recovery_payload_hash=identity.payload_hash)
            current['attempt'] = attempt
            self.progress('before_detail', attempt)
            return self.crawler.run_detail(platform=occurrence['platform'], content_id=occurrence['content_key'],
                source_keyword=occurrence['source_keyword'], max_comments=self.bridge.p2.collection.detail_comment_limit,
                max_concurrency=params.max_concurrency, max_items_per_minute=params.max_items_per_minute,
                get_sub_comment=params.get_sub_comment, collect_comments=params.collect_comments,
                collect_media=params.collect_media, save_root=self.root/'details'/attempt['attempt_id'],
                progress_callback=self.progress_callback, content_callback=lambda *args, **kwargs: None,
                stream_items=False, stop_checker=self.stop, auth_state=claimed.auth_state,
                account_id=claimed.account['id'], route_context=route, started_callback=None)

        def prepare(output, route, directory):
            actual = self.recovery_runner.recovery.snapshot()['attempts'][current['attempt']['recovery_binding']['read_id']]
            content = self._normalize_detail(occurrence, output, actual=actual, route=route)
            if content is not None and self.prepare_delivery is not None:
                receipt = self.execution.collection_receipt(current['attempt'], content)
                binding = {k: receipt[k] for k in ('execution_id', 'plan_digest', 'query_id', 'platform',
                    'content_key', 'occurrence_id', 'attempt_id', 'content_digest')}
                self.prepare_delivery(content, binding=binding | plan['binding'] | plan['runtime_binding'],
                    root=self.root, route=route, fence=self.fence)

        output = self.recovery_runner.read(work_id, 'detail', descriptor, read, after_read_before_close=prepare)
        read_id, actual = self._successful_read(work_id)
        attempts = self.execution.read_state(lambda s: [a for a in s['attempts'].values()
            if a.get('recovery_binding', {}).get('read_id') == read_id])
        if len(attempts) != 1:
            raise ValueError('geographic successful detail attempt missing')
        return attempts[0], self._normalize_detail(occurrence, output, actual=actual)

    def reconcile_recovery(self):
        # Hash/identity validation and all global pending barriers run before any
        # geographic receipt is reconstructed. No external collection is invoked.
        completed = self.recovery_runner.completed_reads('detail')
        self._retire_known_detail_reads()
        for work_id, descriptor, output in completed:
            if descriptor.get('geographic_execution_id') != self.execution.execution_id:
                raise ValueError('geographic completed detail execution mismatch')
            read_id, actual = self._successful_read(work_id)
            attempts = self.execution.read_state(lambda s: [a for a in s['attempts'].values()
                if a.get('recovery_binding', {}).get('read_id') == read_id])
            if len(attempts) != 1:
                raise ValueError('geographic completed detail attempt missing')
            attempt = attempts[0]
            if attempt['status'] != 'collecting':
                continue
            occurrence = self.execution.read_state(lambda s: s['reservations'][attempt['occurrence_id']]['occurrence'])
            if descriptor.get('occurrence_id') != occurrence['occurrence_id'] or descriptor.get('occurrence_digest') != digest(occurrence):
                raise ValueError('geographic completed detail occurrence mismatch')
            content = self._normalize_detail(occurrence, output, actual=actual)
            if content is None:
                self.store.fail_attempt(self.execution.execution_id, attempt['attempt_id'], 'empty',
                                        'fail:' + attempt['attempt_id'])
            else:
                receipt = self.execution.collection_receipt(attempt, content)
                self.store.record_receipt(self.execution.execution_id, attempt['attempt_id'],
                                         'collection:' + attempt['attempt_id'], receipt)

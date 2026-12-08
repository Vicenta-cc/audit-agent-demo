from __future__ import annotations

import hashlib
from copy import deepcopy
from typing import Any, Callable

from backend.audit_agent.creator_url import CreatorUrlValidationError, resolve_creator_url

from backend.rulesets.compiler import compile_ruleset_content, content_hash
from backend.rulesets.contracts import RuleSetContent

from .contracts import (
    ConfirmationPreview,
    ConfirmAndQueueCommand,
    CreateDraftCommand,
    InvestigationDraftConfiguration,
    InvestigationDraftView,
    InvestigationOptions,
    InvestigationDraft,
    InvestigationRun,
    InvestigationRunProjection,
    LegacyInvestigationDraftConfigurationV3,
    DraftStatus,
    Platform,
    QueryInvestigationOptions,
    ResolvedExecutionConfiguration,
    UpdateDraftCommand,
    TemporaryRuleSetProposal,
    TemporaryRuleSetJudgement,
    confirmed_configuration_hash,
)
from .errors import (
    ConfigurationValidationError,
    ConfirmationRequiredError,
    DraftAlreadyConfirmedError,
    DraftRevisionConflictError,
)
from .ports import (
    ConfigurationResolver,
    EmptyRunProjector,
    ResourceService,
    RunProjector,
)
from .store import InvestigationCreationStore
from . import draft_operations
from .principal import Principal
from .approval import UseRuleSetProposalInput, reject
from . import scope_intent


class InvestigationCreationService:
    """Application commands and queries for M3 creation and execution status."""

    def __init__(
        self,
        store: InvestigationCreationStore,
        *,
        configuration_resolver: ConfigurationResolver,
        resource_service: ResourceService | None = None,
        run_projector: RunProjector | None = None,
        shared_lexicon_writes_require_admin: bool = False,
    ) -> None:
        self.store = store
        self.configuration_resolver = configuration_resolver
        self.resource_service = resource_service
        self.run_projector = run_projector or EmptyRunProjector()
        self.shared_lexicon_writes_require_admin = bool(
            shared_lexicon_writes_require_admin
        )
        self.conversation_store = None

    @property
    def attachments(self):
        """Private uploaded sources, shared by API and isolated turn processes."""
        from backend.uploaded_media import UploadedMediaStore
        if not hasattr(self, '_attachments'):
            self._attachments = UploadedMediaStore(
                self.store.db_path, self.store.db_path.parent / 'attachments',
            )
        return self._attachments

    def build_upload_manifest(self, attachment_ids, *, principal, session_id):
        from .upload_source import build_manifest
        return build_manifest(self, attachment_ids, principal=principal, session_id=session_id)

    @property
    def resource_management(self):
        from backend.resource_management.service import ResourceManagementService
        if not hasattr(self, '_resource_management'):
            self._resource_management = ResourceManagementService(
                self,
                shared_lexicon_writes_require_admin=(
                    self.shared_lexicon_writes_require_admin
                ),
            )
        return self._resource_management

    def use_ruleset_proposal(self, command: UseRuleSetProposalInput, *, session_id: str, turn_id: str,
                            principal: Principal, tool_call_id: str = "", runtime_turn_id: str = "",
                            resource_ref: str | None = None,
                            create_operation: tuple[str, str] | None = None,
                            draft_patch: dict | None = None, mutation_receipt: str | None = None,
                            scope_change=None, scope_turn_id: str = '', post_source_quote: str | None = None, post_keep_quote: str | None = None) -> InvestigationDraft:
        with draft_operations.validation_phase(create_operation is not None):
            if self.conversation_store is None or not turn_id or not tool_call_id:
                reject("PROPOSAL_APPROVAL_REQUIRED", "An authoritative current conversation turn is required.")
            if self.resource_service is None:
                raise ConfigurationValidationError("investigation resource service is not configured")
            # Resolve externally supplied links before taking resource/SQLite write locks.
            if command.create_draft is not None:
                creation = command.create_draft
                command = command.model_copy(update={"create_draft": creation.model_copy(update={
                    "configuration": self._post_configuration(
                        self._resolve_creator_configuration(creation.configuration), principal=principal,
                        session_id=session_id, scope_turn_id=scope_turn_id or turn_id, post_source_quote=post_source_quote, post_keep_quote=post_keep_quote),
                })})
            if draft_patch is not None:
                draft_patch = deepcopy(draft_patch)
                configuration = draft_patch.get("configuration", {})
                investigation = configuration.get("investigation", {})
                if configuration.get("platform") == "dy" and investigation.get("mode") == "creator":
                    investigation["creator_url"] = self._resolve_creator_reference(
                        "dy", investigation.get("creator_url", ""),
                    )
                if investigation.get("mode") in {"detail", "upload"} or post_keep_quote is not None:
                    previous = self.get_draft(command.draft_id, principal=principal).configuration
                    post_configuration = self._post_configuration(
                        InvestigationDraftConfiguration.model_validate({**configuration,
                            "judgement": previous.judgement.model_dump(mode="json")}), previous=previous,
                        principal=principal, session_id=session_id, draft_id=command.draft_id,
                        scope_turn_id=scope_turn_id or turn_id, post_source_quote=post_source_quote, post_keep_quote=post_keep_quote)
                    draft_patch["configuration"] = post_configuration.model_dump(mode="json", exclude={"judgement"})
            elif command.draft_id:
                previous = self.get_draft(command.draft_id, principal=principal).configuration
                self._post_configuration(previous, previous=previous, principal=principal,
                    session_id=session_id, draft_id=command.draft_id, scope_turn_id=scope_turn_id or turn_id)
            with self.resource_service.authoritative_draft_fence() as resource_connection:
                if resource_ref:
                    self.resource_management.resolve_lexicon_ref(resource_ref, principal=principal, session_id=session_id, connection=resource_connection)
                def normalize(configuration: InvestigationDraftConfiguration, *, previous) -> InvestigationDraftConfiguration:
                    from .upload_source import validate_configuration
                    configuration = validate_configuration(self, configuration, previous=previous, principal=principal, session_id=session_id)
                    configuration = self._geographic_configuration(configuration, previous=previous,
                        principal=principal, session_id=session_id, draft_id=command.draft_id or '',
                        scope_change=scope_change, scope_turn_id=scope_turn_id)
                    self._reject_legacy_creation_platform(configuration)
                    configuration = self._normalize_edit_origin(configuration, previous=previous, resource_ref=resource_ref, session_id=session_id, principal=principal)
                    sources = self._temporary_provenance(configuration)
                    if sources and sources != self._temporary_provenance(previous):
                        self.resource_service.validate_temporary_provenance(
                            sources, resource_connection=resource_connection, principal=principal,
                        )
                    return self.resource_service.resolve_authoritative_draft(
                        configuration, principal=principal, resource_connection=resource_connection,
                    ).normalized_configuration

                return self.store.use_ruleset_proposal(
                    command, session_id=session_id, turn_id=turn_id, tool_call_id=tool_call_id, runtime_turn_id=runtime_turn_id or turn_id, principal=principal.id,
                    conversation_db=self.conversation_store.db_path, normalize=normalize,
                    before_write=self._edit_ref_guard(resource_ref, session_id, principal),
                    create_operation=create_operation, draft_patch=draft_patch, mutation_receipt=mutation_receipt,
                )

    @staticmethod
    def _edit_ref_guard(resource_ref, session_id, principal):
        if resource_ref is None:
            return None
        from backend.resource_management import edit_refs
        # The creation-store write lock also protects lexicon edits. Recheck here,
        # not just during tool argument resolution, to close the edit/adopt race.
        return lambda connection: edit_refs.resolve(
            connection, resource_ref, session_id=session_id, principal=principal,
        )

    def create_ruleset_proposal(
        self, content: RuleSetContent | dict, *, session_id: str,
        mutation_receipt: str | None = None, principal: Principal | None = None,
    ) -> TemporaryRuleSetProposal:
        session_id = self._required_identifier(session_id, "session_id")
        content = self._validated_proposal_content(content)
        digest = content_hash(content)
        compile_ruleset_content(content)
        return self.store.create_ruleset_proposal(
            session_id=session_id, content=content, content_hash=digest,
            mutation_receipt=mutation_receipt, principal=principal.id if principal else '',
        )

    def get_ruleset_proposal(
        self, proposal_id: str, *, session_id: str
    ) -> TemporaryRuleSetProposal:
        return self.store.get_ruleset_proposal(
            self._required_identifier(proposal_id, "proposal_id"),
            session_id=self._required_identifier(session_id, "session_id"),
        )

    def update_ruleset_proposal(
        self, proposal_id: str, *, session_id: str, expected_version: int,
        content: RuleSetContent | dict, mutation_receipt: str | None = None,
        principal: Principal | None = None,
    ) -> TemporaryRuleSetProposal:
        current = self.get_ruleset_proposal(proposal_id, session_id=session_id)
        self.store.check_proposal_version(current, expected_version)
        content = self._validated_proposal_content(content)
        compile_ruleset_content(content)
        return self.store.update_ruleset_proposal(
            current.proposal_id, session_id=current.session_id, expected_version=expected_version,
            content=content, content_hash=content_hash(content),
            mutation_receipt=mutation_receipt, principal=principal.id if principal else '',
        )

    @staticmethod
    def _validated_proposal_content(content: RuleSetContent | dict) -> RuleSetContent:
        if isinstance(content, RuleSetContent):
            content = content.model_dump(mode="json")
        return RuleSetContent.model_validate(content)

    def create_draft(
        self, command: CreateDraftCommand, *, principal: Principal, resource_ref: str | None = None,
        session_id: str = "",
        create_operation: tuple[str, str] | None = None,
        scope_change=None, scope_turn_id: str = '', post_source_quote: str | None = None, post_keep_quote: str | None = None,
    ) -> InvestigationDraft:
        with draft_operations.validation_phase(create_operation is not None):
            command = CreateDraftCommand.model_validate(
                command.model_dump(mode="json", warnings=False)
            )
            self._reject_legacy_creation_platform(command.configuration)
            configuration = self._resolve_creator_configuration(command.configuration)
            configuration = self._post_configuration(configuration, principal=principal,
                session_id=session_id, scope_turn_id=scope_turn_id, post_source_quote=post_source_quote, post_keep_quote=post_keep_quote)
            configuration = self._geographic_configuration(configuration,
                principal=principal, session_id=session_id, scope_change=scope_change,
                scope_turn_id=scope_turn_id)
            self.store.protect_temporary_judgement(configuration)
        if isinstance(configuration, InvestigationDraftConfiguration):
            if self.resource_service is None:
                raise ConfigurationValidationError(
                    "investigation resource service is not configured"
                )
            with self.resource_service.authoritative_draft_fence() as resource_connection:
                with draft_operations.validation_phase(create_operation is not None):
                    if resource_ref:
                        self.resource_management.resolve_lexicon_ref(resource_ref, principal=principal, session_id=session_id, connection=resource_connection)
                    configuration = self._normalize_edit_origin(configuration, resource_ref=resource_ref, session_id=session_id, principal=principal)
                    sources = self._temporary_provenance(configuration)
                    if sources:
                        self.resource_service.validate_temporary_provenance(
                            sources, resource_connection=resource_connection, principal=principal
                        )
                    resolution = self.resource_service.resolve_authoritative_draft(
                        configuration,
                        principal=principal,
                        resource_connection=resource_connection,
                    )
                return self.store.create_draft(
                    principal=principal.id,
                    title=command.title,
                    objective=command.objective,
                    configuration=resolution.normalized_configuration,
                    before_write=self._edit_ref_guard(resource_ref, session_id, principal),
                    create_operation=create_operation,
                )
        return self.store.create_draft(
            principal=principal.id,
            title=command.title,
            objective=command.objective,
            configuration=configuration,
            create_operation=create_operation,
        )

    def copy_draft(self, source_draft_id: str, *, session_id: str, principal: Principal,
                   create_operation: tuple[str, str] | None) -> InvestigationDraft:
        # Copy only an exact, already-approved configuration. Resource validation,
        # current task settings, preview and admission run again on confirmation.
        with draft_operations.validation_phase():
            from .rounds import require_member
            with self.store._connect() as connection:
                require_member(connection, session_id, principal.id, source_draft_id)
            source = self.store.get_draft(source_draft_id, principal=principal.id)
            if source.status is DraftStatus.DRAFT:
                raise ConfigurationValidationError('原草案尚未启动，请继续编辑原草案。', code='INVALID_ROUND_SOURCE')
            from .upload_source import validate_configuration
            validate_configuration(self, source.configuration, principal=principal, session_id=session_id)
            self._reject_legacy_creation_platform(source.configuration)
            if not isinstance(source.configuration, InvestigationDraftConfiguration):
                raise ConfigurationValidationError('该历史配置需要重新选择规则和词库后创建草案。', code='INVALID_ROUND_SOURCE')
        return self.store.create_draft(principal=principal.id, title=source.title,
            objective=source.objective, configuration=source.configuration,
            create_operation=create_operation, copy_source=(session_id, source_draft_id))

    def select_relevance_scope(self, draft_id: str, *, session_id: str,
                               expected_revision: int, operation_id: str,
                               target_text: str, principal: Principal,
                               clarification_target_text: str | None = None) -> InvestigationDraft:
        from .scope_selection import select
        return select(self, draft_id, session_id=session_id, principal=principal,
                      expected_revision=expected_revision, operation_id=operation_id,
                      target_text=target_text, clarification_target_text=clarification_target_text)

    def update_draft(
        self, command: UpdateDraftCommand, *, principal: Principal, resource_ref: str | None = None,
        mutation_receipt: str | None = None,
        session_id: str = "",
        scope_change=None, scope_turn_id: str = '', post_source_quote: str | None = None, post_keep_quote: str | None = None,
    ) -> InvestigationDraft:
        command = UpdateDraftCommand.model_validate(
            command.model_dump(mode="json", warnings=False)
        )
        draft = self.store.get_draft(command.draft_id, principal=principal.id)
        if draft.status is not DraftStatus.DRAFT:
            raise DraftAlreadyConfirmedError(command.draft_id)
        if draft.current_revision != command.expected_revision:
            raise DraftRevisionConflictError(
                f"expected revision {command.expected_revision}, "
                f"current revision is {draft.current_revision}"
            )
        effective_configuration = (
            command.configuration
            if command.configuration is not None
            else draft.configuration
        )
        effective_configuration = self._resolve_creator_configuration(effective_configuration)
        effective_configuration = self._post_configuration(effective_configuration,
            previous=draft.configuration, principal=principal, session_id=session_id,
            draft_id=draft.id, scope_turn_id=scope_turn_id, post_source_quote=post_source_quote, post_keep_quote=post_keep_quote)
        effective_configuration = self._geographic_configuration(effective_configuration,
            previous=draft.configuration, principal=principal, session_id=session_id,
            draft_id=draft.id, scope_change=scope_change, scope_turn_id=scope_turn_id)
        self._reject_legacy_creation_platform(effective_configuration)
        self.store.protect_temporary_judgement(effective_configuration, draft.configuration)
        if isinstance(effective_configuration, InvestigationDraftConfiguration):
            if self.resource_service is None:
                raise ConfigurationValidationError(
                    "investigation resource service is not configured"
                )
            with self.resource_service.authoritative_draft_fence() as resource_connection:
                if resource_ref:
                    self.resource_management.resolve_lexicon_ref(resource_ref, principal=principal, session_id=session_id, connection=resource_connection)
                effective_configuration = self._normalize_edit_origin(effective_configuration, previous=draft.configuration, resource_ref=resource_ref, session_id=session_id, principal=principal)
                sources = self._temporary_provenance(effective_configuration)
                if sources and sources != self._temporary_provenance(draft.configuration):
                    self.resource_service.validate_temporary_provenance(
                        sources, resource_connection=resource_connection, principal=principal
                    )
                resolution = self.resource_service.resolve_authoritative_draft(
                    effective_configuration,
                    principal=principal,
                    resource_connection=resource_connection,
                )
                return self.store.update_draft(
                    command.draft_id,
                    principal=principal.id,
                    expected_revision=command.expected_revision,
                    title=command.title,
                    objective=command.objective,
                    configuration=resolution.normalized_configuration,
                    mutation_receipt=mutation_receipt,
                    before_write=self._edit_ref_guard(resource_ref, session_id, principal),
                )
        return self.store.update_draft(
            command.draft_id,
            principal=principal.id,
            expected_revision=command.expected_revision,
            title=command.title,
            objective=command.objective,
            configuration=effective_configuration,
            mutation_receipt=mutation_receipt,
        )

    def _resolve_creator_reference(self, platform: str, value: str) -> str:
        try:
            return resolve_creator_url(platform, value)
        except CreatorUrlValidationError as exc:
            # Preserve the existing cross-platform error instead of treating every
            # failed resolution as an invalid URL.
            from .resources import InvestigationResourceService
            blocker = InvestigationResourceService._creator_blocker(platform, value)
            code = "PLATFORM_MISMATCH" if blocker and blocker.code == "PLATFORM_MISMATCH" else "INVALID_CREATOR_URL"
            raise ConfigurationValidationError(
                str(exc), code=code,
                details={"mutation_applied": False, "platform": platform},
            ) from exc

    def _resolve_creator_configuration(self, configuration):
        investigation = getattr(configuration, "investigation", None)
        if (getattr(configuration, "platform", None) is not Platform.DOUYIN
                or getattr(investigation, "mode", None) != "creator"):
            return configuration
        resolved = self._resolve_creator_reference("dy", investigation.creator_url)
        return configuration.model_copy(update={"investigation": investigation.model_copy(
            update={"creator_url": resolved},
        )})

    def _post_configuration(self, configuration, *, principal, previous=None,
                            session_id='', draft_id='', scope_turn_id='', post_source_quote=None, post_keep_quote=None):
        from .upload_source import validate_configuration
        configuration = validate_configuration(self, configuration, principal=principal, previous=previous, session_id=session_id)
        from .post_target import resolve_target
        return resolve_target(configuration, application=self, principal=principal, previous=previous,
            session_id=session_id, application_turn_id=scope_turn_id, draft_id=draft_id,
            source_quote=post_source_quote, keep_quote=post_keep_quote)

    def _geographic_configuration(self, configuration, *, principal, previous=None,
                                 session_id='', draft_id='', scope_change=None, scope_turn_id=''):
        """Only the conversation tool may create provenance; omitted API fields preserve it."""
        if not isinstance(configuration, InvestigationDraftConfiguration):
            return configuration
        if configuration.investigation.mode == 'upload':
            if scope_change is not None:
                raise ConfigurationValidationError('上传素材不支持地域采集筛选。',
                    code='UPLOAD_SOURCE_INVALID', details={'mutation_applied': False})
            # Source replacement drops platform-only scope rather than restoring
            # it from the previous draft. Upload contracts reject supplied scope.
            return configuration
        body = configuration.model_dump(mode='json')
        for key in ('relevance_scope', 'relevance_scope_state'):
            old = getattr(previous, key, None)
            if key in configuration.model_fields_set and getattr(configuration, key) != old:
                raise ConfigurationValidationError('地域修改请通过当前调查对话配置。',
                    code='RELEVANCE_SCOPE_TOOL_REQUIRED', details={'mutation_applied': False})
            if old is None:
                body.pop(key, None)
            else:
                body[key] = old.model_dump(mode='json')
        if scope_change is not None:
            scope, state = scope_intent.prepare_change(scope_change, application=self,
                principal=principal, session_id=session_id, application_turn_id=scope_turn_id,
                draft_id=draft_id)
            body['relevance_scope_state'] = state.model_dump(mode='json')
            if state.status == 'cleared':
                body.pop('relevance_scope', None)
            elif scope is not None:
                body['relevance_scope'] = scope.model_dump(mode='json')
        return InvestigationDraftConfiguration.model_validate(body)

    def public_configuration_input(self, configuration, *, principal, draft_id=''):
        """Accept an unchanged public round trip without accepting client provenance."""
        previous = self.get_draft(draft_id, principal=principal).configuration if draft_id else None
        body = configuration.model_dump(mode='json')
        for key in ('relevance_scope', 'relevance_scope_state'):
            old = getattr(previous, key, None)
            public = scope_intent.project_state(old) if key == 'relevance_scope_state' else old
            if key in configuration.model_fields_set and getattr(configuration, key) != public:
                raise ConfigurationValidationError('地域修改请通过当前调查对话配置。',
                    code='RELEVANCE_SCOPE_TOOL_REQUIRED', details={'mutation_applied': False})
            if old is None:
                body.pop(key, None)
            else:
                body[key] = old.model_dump(mode='json')
        return InvestigationDraftConfiguration.model_validate(body)

    def _normalize_edit_origin(self, configuration, *, previous=None, resource_ref=None,
                              session_id='', principal):
        """Only resolved server handles may establish an edit origin.

        An unchanged adopted snapshot retains its origin even after the live edit
        advances. Editing the snapshot in the drawer explicitly detaches it.
        """
        mode = configuration.investigation
        if mode.mode != 'search' or mode.recall_plan.strategy != 'temporary_terms':
            return configuration
        plan = mode.recall_plan
        if not plan.source_edit_ref:
            return configuration
        if resource_ref == plan.source_edit_ref:
            resolved = self.resource_management.resolve_lexicon_ref(resource_ref, session_id=session_id, principal=principal)
            if resolved == plan.model_dump(mode='json'):
                return configuration
        if previous and previous.investigation.mode == 'search':
            prior = previous.investigation.recall_plan
            if prior.strategy == 'temporary_terms' and prior.source_edit_ref == plan.source_edit_ref:
                if prior.model_dump(mode='json') == plan.model_dump(mode='json'):
                    return configuration
                # The drawer modifies the adopted copy, not the originating edit.
                return configuration.model_copy(update={
                    'investigation': mode.model_copy(update={
                        'recall_plan': plan.model_copy(update={'source_edit_ref': None})
                    })
                })
        raise ConfigurationValidationError('词库来源须通过当前会话的有效资源引用建立。', code='RESOURCE_REF_INVALID')

    @staticmethod
    def _temporary_provenance(configuration: object) -> list[str]:
        if (
            isinstance(configuration, InvestigationDraftConfiguration)
            and configuration.investigation.mode == "search"
            and configuration.investigation.recall_plan.strategy == "temporary_terms"
        ):
            return list(configuration.investigation.recall_plan.source_lexicon_ids)
        return []

    def get_draft(
        self, draft_id: str, *, principal: Principal
    ) -> InvestigationDraft:
        return self.store.get_draft(
            self._required_identifier(draft_id, "draft_id"),
            principal=principal.id,
        )

    def save_draft_lexicon(
        self,
        draft_id: str,
        *,
        expected_revision: int,
        operation_id: str,
        principal: Principal,
        session_id: str = '',
    ) -> dict[str, Any]:
        draft = self.get_draft(draft_id, principal=principal)
        if draft.current_revision != expected_revision:
            raise DraftRevisionConflictError(
                f"expected revision {expected_revision}, "
                f"current revision is {draft.current_revision}"
            )
        configuration = draft.configuration
        if (
            not isinstance(configuration, InvestigationDraftConfiguration)
            or configuration.investigation.mode != "search"
            or configuration.investigation.recall_plan.strategy != "temporary_terms"
            or configuration.investigation.recall_plan.lexicon_content is None
        ):
            raise ConfigurationValidationError(
                "the latest Draft does not contain a structured temporary lexicon"
            )
        plan = configuration.investigation.recall_plan
        # Revalidate the exact current Draft structure immediately before the
        # formal write. The deterministic resource ID makes network retries with
        # the same operation ID resolve to the same save receipt.
        content = plan.lexicon_content.model_dump(mode="json")
        source_key = f"draft:{draft.id}:r{expected_revision}:lexicon"
        resource_key = hashlib.sha256(f"{principal.id}:{source_key}".encode("utf-8")).hexdigest()[:16]
        saved = self.resource_management.save_library(
            "lexicon",
            f"custom_{resource_key}",
            content,
            0,
            operation_id,
            principal=principal,
            session_id=session_id,
            source_key=source_key,
        )
        return {**saved, "status": "saved", "resource_id": saved["id"]}

    def save_draft_ruleset(
        self, draft_id: str, *, expected_revision: int, operation_id: str,
        principal: Principal, session_id: str = '',
    ) -> dict[str, Any]:
        """Save the selected immutable rule content, without adopting or rerunning it."""
        draft = self.get_draft(draft_id, principal=principal)
        if draft.current_revision != expected_revision:
            raise DraftRevisionConflictError('Draft version changed; read and review it again')
        if not isinstance(draft.configuration, InvestigationDraftConfiguration):
            raise ConfigurationValidationError('legacy Draft has no structured rule source')
        judgement = draft.configuration.judgement
        if judgement.strategy == 'temporary_ruleset':
            content = judgement.content.model_dump(mode='json')
        else:
            # Published revisions, unlike mutable resource heads, are immutable.
            revision = self.resource_service.ruleset_service.get_published(
                judgement.ruleset_revision_id, principal=principal)
            from backend.rulesets.contracts import RuleSetContent
            content = {key: revision[key] for key in RuleSetContent.model_fields}
            # Legacy compiler provenance is not operator-authored rule content.
            content = self.resource_service.ruleset_service._without_legacy_sources(deepcopy(content))
        source_key = f'draft:{draft.id}:r{expected_revision}:ruleset'
        resource_key = hashlib.sha256(f'{principal.id}:{source_key}'.encode()).hexdigest()[:16]
        return self.resource_management.save_library(
            'ruleset', f'ruleset.{resource_key}', content, 0, operation_id,
            principal=principal, session_id=session_id, source_key=source_key,
        )

    def get_confirmation_preview(
        self, draft_id: str, *, principal: Principal
    ) -> ConfirmationPreview:
        draft = self.get_draft(draft_id, principal=principal)
        if not isinstance(draft.configuration, InvestigationDraftConfiguration):
            message = "confirmation preview is not available for a legacy Draft"
            if isinstance(
                draft.configuration, LegacyInvestigationDraftConfigurationV3
            ):
                message = (
                    "legacy Draft has no deterministic RuleSet judgement selection; "
                    "save a published RuleSetRevision before confirmation"
                )
            raise ConfigurationValidationError(
                message,
                code="CONFIGURATION_INVALID",
            )
        run = self.store.find_run_for_draft(draft.id, principal=principal.id)
        if run is not None:
            from .frozen_preview import confirmed_run_preview
            return confirmed_run_preview(run)
        if self.resource_service is None:
            raise ConfigurationValidationError(
                "investigation resource service is not configured"
            )
        return self.resource_service.confirmation_preview(
            draft, principal=principal
        )

    def get_draft_view(
        self, draft_id: str, *, principal: Principal
    ) -> InvestigationDraftView:
        draft = self.get_draft(draft_id, principal=principal)
        return InvestigationDraftView(
            draft=draft,
            confirmation_preview=self.get_confirmation_preview(
                draft.id, principal=principal
            ),
        )

    def query_investigation_options(
        self,
        query: QueryInvestigationOptions,
        *,
        principal: Principal,
    ) -> InvestigationOptions:
        if self.resource_service is None:
            raise ConfigurationValidationError(
                "investigation resource service is not configured"
            )
        return self.resource_service.query_options(
            QueryInvestigationOptions.model_validate(
                query.model_dump(mode="json", warnings=False)
            ),
            principal=principal,
        )

    @staticmethod
    def _reject_legacy_creation_platform(configuration: Any) -> None:
        if getattr(configuration, "platform", None) is Platform.WEIBO:
            raise ConfigurationValidationError(
                "Weibo is retained only for historical Draft compatibility and cannot be selected for a new revision.",
                code="PLATFORM_MISMATCH",
                details={"mutation_applied": False},
            )

    def confirm_and_queue(
        self, command: ConfirmAndQueueCommand, *, principal: Principal
    ) -> InvestigationRun:
        command = ConfirmAndQueueCommand.model_validate(
            command.model_dump(mode="json", warnings=False)
        )
        replay = self.store.replay_confirmation_identity(
            command.draft_id,
            principal=principal.id,
            expected_revision=command.expected_revision,
            confirmed=command.confirmed,
            idempotency_key=command.idempotency_key,
        )
        if replay is not None:
            return self._prepare_run(replay)
        if not command.confirmed:
            raise ConfirmationRequiredError("explicit confirmation is required")
        draft = self.store.get_draft(command.draft_id, principal=principal.id)
        if draft.current_revision != command.expected_revision:
            raise DraftRevisionConflictError(
                f"expected revision {command.expected_revision}, "
                f"current revision is {draft.current_revision}"
            )
        # Re-validate the persisted Draft before resolution and freeze only a
        # validated execution contract.
        draft_configuration = type(draft.configuration).model_validate(
            draft.configuration.model_dump(mode="json")
        )
        from .upload_source import validate_configuration
        validate_configuration(self, draft_configuration, principal=principal, verify_content=True)
        scope_intent.ensure_execution_ready(draft_configuration, capability=getattr(self, 'geographic_capability', None))
        confirmation_resolution = None
        if isinstance(
            draft_configuration, LegacyInvestigationDraftConfigurationV3
        ):
            raise ConfigurationValidationError(
                "legacy Draft has no deterministic RuleSet judgement selection; "
                "save a published RuleSetRevision before confirmation",
                code="CONFIGURATION_INVALID",
            )
        if isinstance(draft_configuration, InvestigationDraftConfiguration):
            if self.resource_service is None:
                raise ConfigurationValidationError(
                    "investigation resource service is not configured"
                )
            with self.resource_service.confirmation_fence() as resource_connection:
                replay = self.store.replay_confirmation_identity(
                    command.draft_id,
                    principal=principal.id,
                    expected_revision=command.expected_revision,
                    confirmed=command.confirmed,
                    idempotency_key=command.idempotency_key,
                )
                if replay is not None:
                    run = replay
                else:
                    settings_revision = self.resource_service.task_settings.get(resource_connection)["revision"]
                    if settings_revision and command.expected_task_settings_revision != settings_revision:
                        from .errors import ResourceStaleError
                        raise ResourceStaleError(
                            "统一采集与分析设置已变化，请刷新配置预览后重新确认。",
                            code="TASK_SETTINGS_CHANGED",
                        )
                    resolution = self.resource_service.resolve_confirmation(
                        draft,
                        principal=principal,
                        resource_connection=resource_connection,
                    )
                    from contextlib import nullcontext
                    geographic_fence = nullcontext()
                    if draft_configuration.relevance_scope is not None:
                        from .geographic_runtime import capture_confirmed_authority
                        from .scope_search_plan import build_confirmed_scope_search_plan
                        def freeze(current):
                            authority = capture_confirmed_authority(self, current, principal=principal,
                                resource_connection=resource_connection)
                            return build_confirmed_scope_search_plan(authority,
                                expected_identity=authority['identity']).model_dump(mode='json')
                        plan = freeze(draft)
                        payload = resolution.model_dump(mode='json')
                        payload['execution']['geographic_plan'] = plan
                        payload['config_hash'] = confirmed_configuration_hash({k: payload[k] for k in (
                            'mode', 'platform', 'resolved_search_terms', 'creator_url', 'recall_plan', 'execution')}
                            | resolution.source_payload())
                        from .contracts import ConfirmationResolution
                        resolution = ConfirmationResolution.model_validate(payload)
                        geographic_fence = self.geographic_capability.confirmation(freeze)
                    with geographic_fence:
                        run = self._store_confirmation(
                            command,
                            principal=principal,
                            resolved_model=resolution.execution,
                            configuration_hash=resolution.config_hash,
                            confirmation_resolution=resolution.model_dump(mode="json"),
                            search_terms_resolver=lambda configuration: self.resource_service.execution_search_terms(
                                configuration, resource_connection=resource_connection
                            ),
                        )

            return self._prepare_run(run)
        else:
            resolved_model = ResolvedExecutionConfiguration.model_validate(
                self.configuration_resolver.resolve(draft_configuration)
            ).model_copy(update={"max_notes": 1})
            configuration_hash = confirmed_configuration_hash(
                {"execution": resolved_model.model_dump(mode="json")}
            )
        return self._prepare_run(
            self._store_confirmation(
                command,
                principal=principal,
                resolved_model=resolved_model,
                configuration_hash=configuration_hash,
                confirmation_resolution=confirmation_resolution,
            )
        )

    def _prepare_run(self, run: InvestigationRun) -> InvestigationRun:
        prepare = getattr(self.run_projector, "prepare_run", None)
        if callable(prepare):
            prepare(run)
        return run

    def _store_confirmation(
        self,
        command: ConfirmAndQueueCommand,
        *,
        principal: Principal,
        resolved_model: ResolvedExecutionConfiguration,
        configuration_hash: str,
        confirmation_resolution: dict[str, Any] | None,
        search_terms_resolver: Callable[[InvestigationDraftConfiguration], list[str]] | None = None,
    ) -> InvestigationRun:
        resolved = resolved_model.model_dump(mode="json")
        if confirmation_resolution is not None:
            confirmation_resolution["execution"] = resolved
        fingerprint = self.store.confirmation_fingerprint(
            principal=principal.id,
            draft_id=command.draft_id,
            expected_revision=command.expected_revision,
            confirmed=command.confirmed,
            confirmed_configuration_hash=configuration_hash,
        )
        return self.store.confirm_and_queue(
            command.draft_id,
            principal=principal.id,
            expected_revision=command.expected_revision,
            confirmed=command.confirmed,
            idempotency_key=command.idempotency_key,
            request_fingerprint=fingerprint,
            resolved_configuration=resolved,
            confirmation_resolution=confirmation_resolution,
            search_terms_resolver=search_terms_resolver,
        )

    def get_run(
        self, run_id: str, *, principal: Principal
    ) -> InvestigationRunProjection:
        run = self.store.get_run(
            self._required_identifier(run_id, "run_id"),
            principal=principal.id,
        )
        projected: dict[str, Any] = self.run_projector.project(run)
        from backend.task_admission.presentation import admission_actions
        admission = self.store.admission.for_task(run.id)
        projected["available_actions"] = admission_actions(
            projected.get("available_actions") or {}, admission
        )
        if admission and admission["state"] == "RELEASED" and admission["end_requested_at"]:
            projected.update(crawl_status="stopped", analysis_status="stopped", report_status="cancelled")
        return InvestigationRunProjection(
            run_id=run.id,
            draft_id=run.draft_id,
            draft_revision=run.draft_revision,
            status=projected.get("status") or run.status,
            job_id=str(projected.get("job_id") or run.job_id),
            crawl_status=str(projected.get("crawl_status") or "unknown"),
            analysis_status=str(projected.get("analysis_status") or "unknown"),
            task_stats=dict(projected.get("task_stats") or {}),
            audit_results=list(projected.get("audit_results") or []),
            logs=list(projected.get("logs") or []),
            available_actions=dict(projected.get("available_actions") or {}),
            recovery_blocker=str(projected.get("recovery_blocker") or ""),
            report_status=str(projected.get("report_status") or "pending"),
            report_version_id=str(
                projected.get("report_version_id") or run.report_version_id
            ),
            report_session_id=run.report_session_id,
            error_code=str(projected.get("error_code") or run.error_code),
            error_message=str(projected.get("error_message") or run.error_message),
            created_at=run.created_at,
            updated_at=run.updated_at,
            started_at=run.started_at,
            completed_at=run.completed_at,
        )

    def find_run_for_draft(
        self, draft_id: str, *, principal: Principal
    ) -> InvestigationRunProjection | None:
        run = self.store.find_run_for_draft(
            self._required_identifier(draft_id, "draft_id"),
            principal=principal.id,
        )
        if run is None:
            return None
        return self.get_run(run.id, principal=principal)

    @staticmethod
    def _required_identifier(value: str, field_name: str) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError(f"{field_name} must not be blank")
        return normalized

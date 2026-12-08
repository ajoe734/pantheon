"""Subject binding and decider-count rules shared by ApprovalDecision and ApprovalEvidence.
Subject: metadata['subject']; approving deciders: metadata['approvals']."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, List, Mapping, Optional

from services.governance.write_authority import is_authorized_to_decide

SUBJECT_FIELDS = {
    'rebalance_apply': ('plan_id', 'plan_digest', 'capital_pool_id', 'risk_direction'),
    'capital_pool_activation': ('pool_id', 'risk_direction'),
    'capital_binding_activation': ('binding_id', 'persona_id', 'capital_pool_id', 'risk_direction'),
    'persona_lifecycle_transition': ('persona_id', 'from_state', 'to_state'),
    'paper_canary_candidacy': ('persona_id', 'from_stage', 'to_stage', 'quarter',
                              'ranking_snapshot_id', 'proposal_content_digest'),
    'evolution_execute': ('proposal_id', 'proposal_content_digest'),
    'tool_capability_request': ('request_id', 'persona_id', 'capability_gap_type',
                                'requested_operation', 'content_digest', 'run_purpose'),
}
TOOL_CAPABILITY_GAP_TYPES = frozenset({
    'existing_tool_permission',
    'worker_activation',
    'missing_mcp_facade',
    'adapter_gap',
    'source_or_entitlement_gap',
    'underlying_oss_gap',
    'one_off_research_compute',
})
ENGINEERING_CAPABILITY_GAP_TYPES = frozenset({
    'missing_mcp_facade',
    'adapter_gap',
    'underlying_oss_gap',
})
NON_ENGINEERING_CAPABILITY_GAP_TYPES = frozenset({
    'existing_tool_permission',
    'worker_activation',
    'source_or_entitlement_gap',
    'one_off_research_compute',
})
TOOL_CAPABILITY_GAP_ROUTING: dict[str, dict[str, Any]] = {
    'existing_tool_permission': {
        'gap_type': 'existing_tool_permission',
        'engineering_eligible': False,
        'target_owner': 'governance_persona_profile_owner',
        'route_action': 'route_to_p1_tool_use_grant',
        'expected_decision_kind': 'tool_use_grant',
        'engineering_mode': None,
    },
    'worker_activation': {
        'gap_type': 'worker_activation',
        'engineering_eligible': False,
        'target_owner': 'oss_worker_activation_owner',
        'route_action': 'route_to_worker_activation_gate',
        'expected_decision_kind': 'worker_activation',
        'engineering_mode': None,
    },
    'source_or_entitlement_gap': {
        'gap_type': 'source_or_entitlement_gap',
        'engineering_eligible': False,
        'target_owner': 'source_data_owner',
        'route_action': 'route_to_source_entitlement_owner',
        'expected_decision_kind': 'data_entitlement',
        'engineering_mode': None,
    },
    'one_off_research_compute': {
        'gap_type': 'one_off_research_compute',
        'engineering_eligible': False,
        'target_owner': 'existing_sandbox_oss_adapter',
        'route_action': 'route_to_one_off_research_compute',
        'expected_decision_kind': None,
        'engineering_mode': None,
    },
    'missing_mcp_facade': {
        'gap_type': 'missing_mcp_facade',
        'engineering_eligible': True,
        'target_owner': 'research_worker_gateway_owner',
        'route_action': 'admit_thin_mcp_wrapper_engineering_task',
        'expected_decision_kind': 'engineering_approval',
        'engineering_mode': 'thin_mcp_wrapper',
    },
    'adapter_gap': {
        'gap_type': 'adapter_gap',
        'engineering_eligible': True,
        'target_owner': 'existing_adapter_owner',
        'route_action': 'admit_adapter_extension_engineering_task',
        'expected_decision_kind': 'engineering_approval',
        'engineering_mode': 'extend_existing_adapter',
    },
    'underlying_oss_gap': {
        'gap_type': 'underlying_oss_gap',
        'engineering_eligible': True,
        'target_owner': 'research_oss_owner',
        'route_action': 'admit_underlying_oss_gap_engineering_task',
        'expected_decision_kind': 'engineering_approval',
        'engineering_mode': 'underlying_oss_extension_or_adoption',
    },
}
TOOL_CAPABILITY_DECISION_KINDS = frozenset({
    'tool_use_grant',
    'tool_replace',
    'tool_revoke',
    'engineering_approval',
    'worker_activation',
    'data_entitlement',
})
# Strict explicit allowlist of engineering scope prefixes permitted for DEV-A tool-gap tasks.
# Any path outside these prefixes (including scripts/ai_status.py, scripts/human-ops-status.sh,
# deploy scripts, ai-task-archive/, services/persona/, persona_tool_broker.py, docker-compose.yml,
# governance/execution/capital/auth/BFF/.orchestrator) is rejected fail-closed.
ALLOWED_ENGINEERING_SCOPE_PREFIXES = (
    'services/research-worker-gateway/',
    'services/research/adapters/',
    'services/research/mcp/',
    'services/source_ingestion/',
    'integrations/openclaw/plugins/pantheon-persona-tools/',
)
# Strict explicit allowlist of governed brokered / native tools eligible for dynamic Persona grants.
# Rejects all OpenClaw admin/remote/group tools (gateway, nodes, message, sessions_send, canvas,
# group:*, exec, shell, browser, web_fetch, etc.) and any unregistered tool name fail-closed.
GRANTABLE_PERSONA_BROKERED_TOOLS = frozenset({
    'tool_search',
    'tool_describe',
    'tool_call',
    'sessions_spawn',
    'sessions_yield',
    'read_action_evidence_segment',
    'market_data_get_snapshot',
    'quant_research_run_diagnostics',
    'research_run_backtest',
    'pricing_run_analytics',
})
# Exact canonical capability tokens that bind a ToolCapabilityRequest (requested_operation or
# candidate_capability_ref) to each grantable tool.
GRANTABLE_TOOL_CAPABILITY_BINDINGS: dict[str, frozenset[str]] = {
    'tool_search': frozenset({'tool_search', 'native_tool_search', 'tool_discovery'}),
    'tool_describe': frozenset({'tool_describe', 'tool_search', 'native_tool_search', 'tool_discovery'}),
    'tool_call': frozenset({'tool_call', 'native_tool_search'}),
    'sessions_spawn': frozenset({'sessions_spawn', 'native_subagent', 'research_child_delegation'}),
    'sessions_yield': frozenset({'sessions_yield', 'sessions_spawn', 'native_subagent', 'research_child_delegation'}),
    'read_action_evidence_segment': frozenset({'read_action_evidence_segment', 'action_evidence_segment', 'evidence_segment_read'}),
    'market_data_get_snapshot': frozenset({'market_data_get_snapshot', 'market_data.get_snapshot'}),
    'quant_research_run_diagnostics': frozenset({'quant_research_run_diagnostics', 'quant_research.run_diagnostics', 'quant_diagnostics'}),
    'research_run_backtest': frozenset({'research_run_backtest', 'research.run_backtest', 'research_backtest'}),
    'pricing_run_analytics': frozenset({'pricing_run_analytics', 'pricing.run_analytics', 'pricing_analytics'}),
}
_CAPABILITY_BINDING_TOKEN_RE = re.compile(r'[a-z0-9]+(?:[._][a-z0-9]+)*', re.I)
_GRANT_SCOPE_READ_WRITE = frozenset({'read_only', 'staged_artifact_write'})
_GRANT_SCOPE_ALLOWED_KEYS = frozenset({
    'decision_kind',
    'tenant_id',
    'persona_id',
    'request_id',
    'request_version',
    'content_digest',
    'run_purpose',
    'granted_tools',
    'tool_version',
    'schema_digest',
    'server_id',
    'data_classes',
    'read_write_behavior',
    'connector_review_ref',
    'tool_pins',
    'target_repo',
    'allowed_scope',
    'prototype_ref',
    'existing_capability_ref',
    # P3-C tool lifecycle governance fields (replacement & revocation)
    'replaces_tool',
    'replaces_version',
    'replaces_decision_id',
    'canary_comparison_ref',
    'revoked_tools',
    'target_decision_id',
    'revocation_scope',
    'revocation_reason',
    'lifecycle_action',
})
# The dedicated dev paper gate subject (services/governance/paper_approval_scope.DEV_PAPER_PROVISIONER_SUBJECT).
# Its authority is bound to dev/paper/capital scale 0 by authorization_scope, so a pool risk decision decided
# by it alone (the P-4 paper automated gate) is complete without a second human decider.
PAPER_GATE_SUBJECT = 'pantheon-dev-paper-provisioner'
RISK_DIRECTIONS = frozenset({'increase', 'reduce', 'neutral'})


def target_name(target_type: Any) -> str:
    return str(getattr(target_type, 'value', target_type))


def is_action_target(target_type: Any) -> bool:
    return target_name(target_type) in SUBJECT_FIELDS


def subject_of(metadata: Optional[Mapping[str, Any]]) -> Mapping[str, Any]:
    subject = (metadata or {}).get('subject')
    return subject if isinstance(subject, Mapping) else {}


def approvals(metadata: Optional[Mapping[str, Any]]) -> List[Any]:
    votes = (metadata or {}).get('approvals')
    return votes if isinstance(votes, list) else []


def approvers(metadata: Optional[Mapping[str, Any]]) -> List[Any]:
    return [a.get('actor_id') for a in approvals(metadata) if isinstance(a, Mapping)]

def parse_expiry(value: Any) -> datetime:
    """A vote expiry must be a timezone-aware ISO instant."""
    try:
        instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if instant.tzinfo is not None:
            return instant
    except (AttributeError, ValueError):
        pass
    raise ValueError('vote expires_at must be a valid timezone-aware timestamp')


def merged_constraints(metadata: Optional[Mapping[str, Any]]) -> tuple:
    """Union of vote conditions and earliest vote expiry (by instant); the final decision may not broaden them."""
    votes = [a for a in approvals(metadata) if isinstance(a, Mapping)]
    conditions = [c for a in votes for c in a.get('conditions') or []]
    expiries = [a['expires_at'] for a in votes if a.get('expires_at') is not None]
    return list(dict.fromkeys(conditions)), min(expiries, key=parse_expiry) if expiries else None


def required_deciders(target_type: Any, metadata: Optional[Mapping[str, Any]]) -> int:
    """A risk-increasing capital or rebalance target needs two distinct deciders."""
    if target_name(target_type) in ('capital_pool_activation', 'capital_binding_activation', 'rebalance_apply') \
            and subject_of(metadata).get('risk_direction') == 'increase':
        if target_name(target_type) == 'capital_pool_activation':
            votes = [a for a in approvals(metadata) if isinstance(a, Mapping)]
            if votes and all(v.get('actor_id') == PAPER_GATE_SUBJECT and v.get('actor_role') == 'automated_gate'
                             for v in votes):
                return 1
        return 2
    return 1


def subject_errors(target_type: Any, metadata: Optional[Mapping[str, Any]]) -> List[str]:
    subject = subject_of(metadata)
    errors = [f'subject.{name} is required' for name in SUBJECT_FIELDS.get(target_name(target_type), ())
              if not isinstance(subject.get(name), str) or not subject[name].strip()]
    if 'risk_direction' in subject and subject['risk_direction'] not in RISK_DIRECTIONS:
        errors.append('subject.risk_direction must be increase, reduce or neutral')
    if target_name(target_type) == 'paper_canary_candidacy':
        if subject.get('from_stage') != 'paper' or subject.get('to_stage') != 'canary_candidate':
            errors.append('subject stages must be paper -> canary_candidate')
        if not re.fullmatch(r'\d{4}-Q[1-4]', str(subject.get('quarter') or '')):
            errors.append('subject.quarter must be YYYY-Q1..Q4')
        if not re.fullmatch(r'[0-9a-f]{64}', str(subject.get('proposal_content_digest') or '')):
            errors.append('subject.proposal_content_digest must be SHA256')
    if target_name(target_type) == 'tool_capability_request':
        if subject.get('capability_gap_type') not in TOOL_CAPABILITY_GAP_TYPES:
            errors.append('subject.capability_gap_type must be one of the seven governed capability gap categories')
        if subject.get('run_purpose') != 'daily_cycle':
            errors.append('subject.run_purpose must be daily_cycle')
        if not re.fullmatch(r'[0-9a-f]{64}', str(subject.get('content_digest') or '')):
            errors.append('subject.content_digest must be SHA256')
    return errors


def classify_tool_capability_gap(gap_type: Any) -> dict[str, Any]:
    """Return the canonical routing metadata for one of the seven documented capability gap types."""
    clean = str(gap_type or '').strip()
    if clean not in TOOL_CAPABILITY_GAP_ROUTING:
        raise ValueError('capability_gap_type must be one of the seven governed capability gap categories')
    return dict(TOOL_CAPABILITY_GAP_ROUTING[clean])


def normalize_engineering_scope_path(path: str) -> str | None:
    """Return canonical posix relative path (preserving trailing '/' for dirs) or None if invalid."""
    clean = str(path or '').strip()
    if not clean or clean.startswith('/') or clean.startswith('\\') or '\\' in clean:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        return None
    if any(ch in clean for ch in ('*', '?', '[', ']')):
        return None
    is_dir = clean.endswith('/')
    parts = [part for part in clean.split('/') if part]
    if not parts or any(part in {'.', '..'} for part in parts):
        return None
    return '/'.join(parts) + ('/' if is_dir else '')


_ALLOWED_TOOL_GAP_EVIDENCE_RE = re.compile(
    r'^docs/deployment/evidence/persona-tool-gap-[a-z0-9._-]+/evidence\.json$'
)


def is_allowed_engineering_scope_path(path: str) -> bool:
    """Allow ONLY explicitly allowlisted research/MCP/adapter engineering scope paths."""
    normalized = normalize_engineering_scope_path(path)
    if normalized is None:
        return False
    lowered = normalized.lower()
    if _ALLOWED_TOOL_GAP_EVIDENCE_RE.fullmatch(lowered):
        return True
    stripped = lowered.rstrip('/')
    for prefix in ALLOWED_ENGINEERING_SCOPE_PREFIXES:
        norm_prefix = prefix.rstrip('/')
        if stripped == norm_prefix or lowered.startswith(norm_prefix + '/'):
            return True
    return False


def is_forbidden_engineering_scope_path(path: str) -> bool:
    """Strict allowlist inverse: reject every path outside ALLOWED_ENGINEERING_SCOPE_PREFIXES."""
    return not is_allowed_engineering_scope_path(path)


def is_allowed_grant_tool(name: str) -> bool:
    """Strict explicit allowlist for dynamically grantable brokered/native Persona tools."""
    clean = str(name or '').strip()
    return bool(clean) and clean in GRANTABLE_PERSONA_BROKERED_TOOLS


def is_forbidden_grant_tool(name: str) -> bool:
    return not is_allowed_grant_tool(name)


def _extract_requested_capability_tokens(subject: Optional[Mapping[str, Any]]) -> set[str]:
    if not isinstance(subject, Mapping):
        return set()
    tokens: set[str] = set()
    for field_name in ('requested_operation', 'candidate_capability_ref'):
        raw = str(subject.get(field_name) or '').strip()
        if not raw:
            continue
        # Strip optional '@version' suffix on candidate refs (e.g. pricing_run_analytics@1.0.0).
        head = raw.split('@', 1)[0].strip()
        if head:
            tokens.add(head.lower())
        for match in _CAPABILITY_BINDING_TOKEN_RE.findall(raw):
            tok = match.strip().lower()
            if tok:
                tokens.add(tok)
    return tokens


def tool_matches_requested_capability(tool_name: str, subject: Optional[Mapping[str, Any]]) -> bool:
    """Verify a grantable tool is strictly bound to the ToolCapabilityRequest's requested capability."""
    clean = str(tool_name or '').strip()
    bindings = GRANTABLE_TOOL_CAPABILITY_BINDINGS.get(clean)
    if not bindings:
        return False
    requested_tokens = _extract_requested_capability_tokens(subject)
    if not requested_tokens:
        return False
    return bool(requested_tokens & bindings)


def grant_scope_of(metadata: Optional[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    raw = (metadata or {}).get('grant_scope')
    return raw if isinstance(raw, Mapping) else None


def grant_scope_errors(
    grant_scope: Any,
    *,
    subject: Optional[Mapping[str, Any]] = None,
    tenant_id: Optional[str] = None,
    persona_id: Optional[str] = None,
    target_id: Optional[str] = None,
    target_version: Optional[str] = None,
    content_digest: Optional[str] = None,
) -> List[str]:
    """Validate locked grant_scope metadata for a tool_capability_request decision."""
    if not isinstance(grant_scope, Mapping):
        return ['grant_scope must be an object']
    errors: List[str] = []
    extra = sorted(str(k) for k in grant_scope.keys() if str(k) not in _GRANT_SCOPE_ALLOWED_KEYS)
    if extra:
        errors.append('grant_scope contains unsupported keys: ' + ','.join(extra))
    decision_kind = str(grant_scope.get('decision_kind') or '').strip()
    if decision_kind not in TOOL_CAPABILITY_DECISION_KINDS:
        errors.append(
            'grant_scope.decision_kind must be one of ' + ','.join(sorted(TOOL_CAPABILITY_DECISION_KINDS))
        )
    subj = subject if isinstance(subject, Mapping) else {}
    if tenant_id and str(grant_scope.get('tenant_id') or '').strip() != tenant_id:
        errors.append('grant_scope.tenant_id must match decision tenant_id')
    if persona_id and str(grant_scope.get('persona_id') or '').strip() != persona_id:
        errors.append('grant_scope.persona_id must match decision persona_id')
    if target_id and str(grant_scope.get('request_id') or '').strip() != target_id:
        errors.append('grant_scope.request_id must match target_id')
    if target_version and str(grant_scope.get('request_version') or '').strip() != str(target_version):
        errors.append('grant_scope.request_version must match target_version')
    if content_digest and str(grant_scope.get('content_digest') or '').strip() != content_digest:
        errors.append('grant_scope.content_digest must match proposal_content_digest')
    if subj.get('persona_id') and str(grant_scope.get('persona_id') or '').strip() != str(subj.get('persona_id')):
        errors.append('grant_scope.persona_id must match subject.persona_id')
    if subj.get('request_id') and str(grant_scope.get('request_id') or '').strip() != str(subj.get('request_id')):
        errors.append('grant_scope.request_id must match subject.request_id')
    if subj.get('content_digest') and str(grant_scope.get('content_digest') or '').strip() != str(subj.get('content_digest')):
        errors.append('grant_scope.content_digest must match subject.content_digest')
    if str(grant_scope.get('run_purpose') or '').strip() != 'daily_cycle':
        errors.append('grant_scope.run_purpose must be daily_cycle')

    raw_tools = grant_scope.get('granted_tools')
    if decision_kind in ('tool_use_grant', 'tool_replace'):
        if subj and str(subj.get('capability_gap_type') or '').strip() != 'existing_tool_permission':
            errors.append(
                f'grant_scope.decision_kind={decision_kind} requires subject.capability_gap_type=existing_tool_permission'
            )
        if not isinstance(raw_tools, list) or not raw_tools:
            errors.append(f'grant_scope.granted_tools must be a non-empty list for {decision_kind}')
        else:
            seen_tools: set[str] = set()
            for item in raw_tools:
                if not isinstance(item, str) or not item.strip():
                    errors.append('grant_scope.granted_tools entries must be non-blank strings')
                    continue
                clean = item.strip()
                if clean in seen_tools:
                    errors.append(f'grant_scope.granted_tools contains duplicate tool: {clean}')
                seen_tools.add(clean)
                if is_forbidden_grant_tool(clean):
                    errors.append(f'grant_scope.granted_tools contains forbidden capability: {clean}')
                elif subj and (subj.get('requested_operation') or subj.get('candidate_capability_ref')):
                    if not tool_matches_requested_capability(clean, subj):
                        errors.append(
                            f'grant_scope.granted_tools tool {clean} does not match requested capability'
                        )
        for req_field in ('tool_version', 'schema_digest', 'server_id'):
            val = str(grant_scope.get(req_field) or '').strip()
            if not val or val.lower() == 'unknown':
                errors.append(f'grant_scope.{req_field} is required and cannot be unknown')
        if decision_kind == 'tool_replace':
            rep_tool = str(grant_scope.get('replaces_tool') or '').strip()
            rep_ver = str(grant_scope.get('replaces_version') or '').strip()
            rep_dec = str(grant_scope.get('replaces_decision_id') or '').strip()
            if not rep_tool:
                errors.append('grant_scope.replaces_tool is required for tool_replace')
            elif is_forbidden_grant_tool(rep_tool):
                errors.append(f'grant_scope.replaces_tool contains forbidden capability: {rep_tool}')
            if not rep_ver or rep_ver.lower() == 'unknown':
                errors.append('grant_scope.replaces_version is required and cannot be unknown for tool_replace')
            if not rep_dec:
                errors.append('grant_scope.replaces_decision_id is required for tool_replace')
            if (
                rep_tool
                and isinstance(raw_tools, list)
                and len(raw_tools) == 1
                and str(raw_tools[0]).strip() == rep_tool
                and rep_ver
                and rep_ver == str(grant_scope.get('tool_version') or '').strip()
            ):
                errors.append('grant_scope.tool_replace must change either tool_id or tool_version')
        rw = str(grant_scope.get('read_write_behavior') or '').strip()
        if rw not in _GRANT_SCOPE_READ_WRITE:
            errors.append('grant_scope.read_write_behavior must be read_only or staged_artifact_write')
        elif subj.get('read_write_behavior') == 'read_only' and rw != 'read_only':
            errors.append('grant_scope.read_write_behavior cannot widen read_only request')
        dc = grant_scope.get('data_classes')
        if not isinstance(dc, list) or not dc or any(not isinstance(x, str) or not x.strip() for x in dc):
            errors.append('grant_scope.data_classes must be a non-empty list of strings')
        elif isinstance(subj.get('data_classes'), list) and subj.get('data_classes'):
            requested_dc = {str(x).strip() for x in subj['data_classes'] if str(x).strip()}
            granted_dc = {str(x).strip() for x in dc if str(x).strip()}
            if not granted_dc <= requested_dc:
                errors.append('grant_scope.data_classes cannot widen beyond requested subject.data_classes')
        pins = grant_scope.get('tool_pins')
        if pins is not None:
            if not isinstance(pins, Mapping):
                errors.append('grant_scope.tool_pins must be an object')
            else:
                allowed_set = {str(t).strip() for t in (raw_tools or []) if isinstance(t, str) and t.strip()}
                for tname, pin in pins.items():
                    if str(tname).strip() not in allowed_set:
                        errors.append(f'grant_scope.tool_pins contains ungranted tool: {tname}')
                        continue
                    if not isinstance(pin, Mapping):
                        errors.append(f'grant_scope.tool_pins.{tname} must be an object')
                        continue
                    for pfield in ('tool_version', 'schema_digest', 'server_id'):
                        pval = str(pin.get(pfield) or '').strip()
                        if not pval or pval.lower() == 'unknown':
                            errors.append(f'grant_scope.tool_pins.{tname}.{pfield} is required and cannot be unknown')
    elif decision_kind == 'tool_revoke':
        if raw_tools not in (None, []):
            errors.append('grant_scope.granted_tools must be empty for decision_kind=tool_revoke')
        revoked_tools = grant_scope.get('revoked_tools')
        if not isinstance(revoked_tools, list) or not revoked_tools:
            errors.append('grant_scope.revoked_tools must be a non-empty list for tool_revoke')
        else:
            seen_rev: set[str] = set()
            for item in revoked_tools:
                if not isinstance(item, str) or not item.strip():
                    errors.append('grant_scope.revoked_tools entries must be non-blank strings')
                    continue
                clean = item.strip()
                if clean in seen_rev:
                    errors.append(f'grant_scope.revoked_tools contains duplicate tool: {clean}')
                seen_rev.add(clean)
        if not str(grant_scope.get('target_decision_id') or '').strip():
            errors.append('grant_scope.target_decision_id is required for tool_revoke')
        rev_reason = grant_scope.get('revocation_reason')
        if rev_reason is not None and (not isinstance(rev_reason, str) or len(rev_reason.strip()) > 500):
            errors.append('grant_scope.revocation_reason must be a string <= 500 chars')
    elif decision_kind in TOOL_CAPABILITY_DECISION_KINDS:
        if raw_tools not in (None, []):
            errors.append(f'grant_scope.granted_tools must be empty for decision_kind={decision_kind}')
        gap_type = str(subj.get('capability_gap_type') or '').strip()
        if gap_type:
            if decision_kind == 'engineering_approval' and gap_type not in ENGINEERING_CAPABILITY_GAP_TYPES:
                errors.append(
                    'grant_scope.decision_kind=engineering_approval requires subject.capability_gap_type in '
                    + ','.join(sorted(ENGINEERING_CAPABILITY_GAP_TYPES))
                )
            elif decision_kind == 'worker_activation' and gap_type != 'worker_activation':
                errors.append(
                    'grant_scope.decision_kind=worker_activation requires subject.capability_gap_type=worker_activation'
                )
            elif decision_kind == 'data_entitlement' and gap_type != 'source_or_entitlement_gap':
                errors.append(
                    'grant_scope.decision_kind=data_entitlement requires subject.capability_gap_type=source_or_entitlement_gap'
                )
        if decision_kind == 'engineering_approval':
            if 'target_repo' in grant_scope and grant_scope.get('target_repo') is not None:
                repo = str(grant_scope.get('target_repo') or '').strip()
                if not repo or not re.fullmatch(r'[A-Za-z0-9._-]+', repo):
                    errors.append('grant_scope.target_repo must be a valid repository name')
            if 'allowed_scope' in grant_scope and grant_scope.get('allowed_scope') is not None:
                scope = grant_scope.get('allowed_scope')
                if not isinstance(scope, list) or not scope or len(scope) > 32:
                    errors.append('grant_scope.allowed_scope must be a non-empty bounded list of paths')
                else:
                    for item in scope:
                        if not isinstance(item, str) or is_forbidden_engineering_scope_path(item):
                            errors.append(f'grant_scope.allowed_scope contains forbidden or invalid path: {item!r}')
            for opt_ref in ('prototype_ref', 'existing_capability_ref'):
                if opt_ref in grant_scope and grant_scope.get(opt_ref) is not None:
                    val = str(grant_scope.get(opt_ref) or '').strip()
                    if not val or len(val) > 300:
                        errors.append(f'grant_scope.{opt_ref} must be a non-blank string <= 300 chars')
    return errors


def evidence_errors(target_type: Any, metadata: Optional[Mapping[str, Any]], proposer: Any,
                    risk_level: Any, expires_at: Any, now: datetime) -> List[str]:
    """Errors that make a decided approval unusable for its action target."""
    errors = subject_errors(target_type, metadata)
    if target_name(target_type) == 'tool_capability_request' and isinstance(metadata, Mapping) and 'grant_scope' in metadata:
        errors.extend(grant_scope_errors(metadata.get('grant_scope'), subject=subject_of(metadata)))
    votes, risk = approvals(metadata), target_name(risk_level)
    bad = [v for v in votes if not (isinstance(v, Mapping) and isinstance(v.get('actor_id'), str)
                                    and v['actor_id'].strip() and is_authorized_to_decide(v.get('actor_role'), risk))]
    if bad or not isinstance((metadata or {}).get('approvals', []), list):
        errors.append('approvals must be distinct identified deciders with authorized roles')
    ids = [v['actor_id'] for v in votes if v not in bad]
    named = approvers(metadata)
    try:
        conditions, expiry = merged_constraints(metadata)
        if conditions or (expiry is not None and not now < parse_expiry(expiry) == parse_expiry(expires_at)):
            errors.append('vote conditions or expiry are inconsistent with the decision or expired')
    except ValueError as exc:
        errors.append(str(exc))
    if not isinstance(proposer, str) or not proposer.strip():
        errors.append('proposer identity is required')
    elif proposer in named:
        errors.append('decider must not be the proposer')
    if len(set(ids)) < required_deciders(target_type, metadata):
        errors.append('insufficient distinct deciders')
    return errors

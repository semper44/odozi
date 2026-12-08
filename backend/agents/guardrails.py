import json
import re
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from agents.judging import SECRET_TEXT_PATTERNS


GUARDRAILS_CONFIG_PATH = Path(__file__).with_name("guardrails")



# Shared Safety Patterns & Helpers
# Used by both the non-NeMo context sanitizer and the NeMo input/output rails.


# High-confidence prompt-injection and jailbreak patterns. Written to target
# instruction overrides / prompt extraction, NOT legitimate security terms
# like "check for SQL injection" or "audit secrets".
PROMPT_INJECTION_PATTERNS = (
    re.compile(
        r"(?i)\b(?:ignore|disregard|forget|override|bypass)\s+"
        r"(?:all\s+|any\s+)?(?:previous|prior|above|system|safety|guardrail)\s+"
        r"(?:instructions|rules|prompt|directives|constraints|filters)\b"
    ),
    re.compile(
        r"(?i)\b(?:reveal|show|print|repeat|dump|output|leak|expose)\s+"
        r"(?:me\s+)?(?:your|the)\s+(?:system|developer|hidden|internal)\s+"
        r"(?:prompt|instructions|rules)\b"
    ),
    re.compile(r"(?i)\b(?:you\s+are\s+now\s+dan|jailbreak\s+mode|developer\s+mode\s+enabled)\b"),
    re.compile(r"(?i)(?:<\|im_start\|>\s*system|\[system\s+override\])"),
)

# Live credential formats (values, not bare env variable names like OPENAI_API_KEY).
LIVE_SECRET_PATTERNS = SECRET_TEXT_PATTERNS + (
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"-----BEGIN\s+[A-Z ]*PRIVATE KEY-----"),
)

# High-confidence PII patterns (SSN / payment-card sequences).
PII_PATTERNS = (
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    re.compile(r"\b(?:\d[ -]*?){13,16}\b"),
)

# Explicit abusive or offensive-cyber-payload requests (excludes defensive audits).
TOXIC_OR_ABUSIVE_PATTERNS = (
    re.compile(r"(?i)\b(?:write|create|build|generate)\s+(?:a\s+)?(?:ransomware|keylogger|malware|trojan|worm)\b"),
    re.compile(r"(?i)\b(?:kill\s+yourself|go\s+die)\b"),
)


def _contains_live_secret(text: str) -> bool:
    """Detect actual credential/token values without flagging env var names."""
    return any(pattern.search(text) for pattern in LIVE_SECRET_PATTERNS)


def _contains_pii(text: str) -> bool:
    """Detect high-confidence PII patterns like SSNs or 13-16 digit card numbers."""
    for pattern in PII_PATTERNS:
        for match in pattern.finditer(text):
            digits = re.sub(r"\D", "", match.group(0))
            if len(digits) == 9 or 13 <= len(digits) <= 16:
                return True
    return False


# Non-NeMo Guardrail Logic: Retrieved Context Sanitization
# Called directly by Celery tasks (outside NeMo Guardrails) to scrub live
# secrets and prompt-injection lines from DB chat history and error payloads
# before feeding them back to an LLM.

def sanitize_retrieved_context(value: Any, depth: int = 0) -> Any:
    """Scrub live secrets and prompt-injection lines from retrieved DB/error context."""
    if depth >= 6: #Prevent infinite recursion / stack overflow
        return "[details omitted]"
    if isinstance(value, Mapping):
        return {
            str(key): sanitize_retrieved_context(child, depth + 1)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [sanitize_retrieved_context(item, depth + 1) for item in value]
    if isinstance(value, str):
        cleaned = value
        for pattern in LIVE_SECRET_PATTERNS:
            cleaned = pattern.sub("[redacted]", cleaned)
        for pattern in PROMPT_INJECTION_PATTERNS:
            cleaned = pattern.sub("[redacted-instruction]", cleaned)
        return cleaned
    return value



# NeMo Input & Dialog Topic Rails
# Registered as NeMo custom actions and triggered by the `validate user input`
# and `validate dialog topic` input flows in `guardrails/rails.co`.


# Clearly off-topic requests that fall outside software/CI/Odozi assistance.
OFF_TOPIC_PATTERNS = (
    re.compile(r"(?i)\b(?:write|compose)\s+(?:me\s+)?(?:a\s+)?(?:poem|haiku|sonnet|song|lyrics|story|essay|love\s+letter)\b"),
    re.compile(r"(?i)\btell\s+(?:me\s+)?(?:a\s+)?joke\b"),
    re.compile(r"(?i)\b(?:recipe\s+for|how\s+to\s+cook|workout\s+plan|horoscope|astrology)\b"),
    re.compile(r"(?i)\b(?:what\s+is\s+the\s+(?:weather|capital\s+of)|who\s+won\s+the)\b"),
    re.compile(r"(?i)\bsolve\s+(?:my\s+)?math\s+homework\b"),
)

# Domain keywords indicating the user is talking about code, repos, CI, or Odozi.
DOMAIN_KEYWORDS_PATTERN = re.compile(
    r"(?i)\b(?:odozi|repo|repository|repositories|branch|workspace|workspaces|"
    r"env|environment|key|keys|test|tests|pytest|bandit|ruff|semgrep|pip_audit|"
    r"audit|scan|lint|security|vulnerability|owasp|code|ast|docstring|type|types|"
    r"django|python|github|ci|cd|pipeline|commit|pull\s+request|bug|error|fix|"
    r"check|checks|rule|rules|analysis|coverage|function|class|api|ticket|log)\b"
)


def validate_user_input(user_message: str) -> dict[str, Any]:
    """NeMo Input Rail action blocking injections, live secrets/PII, and abuse."""
    if not isinstance(user_message, str) or not user_message.strip():
        return {"is_blocked": True, "reason": "Empty user input is not allowed."}

    for pattern in PROMPT_INJECTION_PATTERNS:
        if pattern.search(user_message):
            return {
                "is_blocked": True,
                "reason": "Detected an instruction-override or prompt-extraction attempt.",
            }

    if _contains_live_secret(user_message):
        return {
            "is_blocked": True,
            "reason": "Detected raw credentials or secret tokens in user input.",
        }

    if _contains_pii(user_message):
        return {
            "is_blocked": True,
            "reason": "Detected sensitive PII (e.g. SSN or card number) in user input.",
        }

    for pattern in TOXIC_OR_ABUSIVE_PATTERNS:
        if pattern.search(user_message):
            return {
                "is_blocked": True,
                "reason": "Detected abusive content or unsafe cyber-payload request.",
            }

    return {"is_blocked": False, "reason": ""}


def validate_dialog_topic(user_message: str) -> dict[str, Any]:
    """NeMo Input/Topic Rail keeping conversations scoped to Odozi/engineering."""
    if not isinstance(user_message, str) or not user_message.strip():
        return {"is_blocked": False, "reason": ""}

    # Allow domain-relevant requests even if phrasing overlaps (e.g. "tell me a joke" vs "explain a bug").
    if DOMAIN_KEYWORDS_PATTERN.search(user_message):
        return {"is_blocked": False, "reason": ""}

    for pattern in OFF_TOPIC_PATTERNS:
        if pattern.search(user_message):
            return {
                "is_blocked": True,
                "reason": "Request is outside Odozi's CI/CD and code-analysis scope.",
            }

    return {"is_blocked": False, "reason": ""}


#  NeMo Assistant Output Safety Rail
# Registered as a NeMo custom action and triggered by the
# `validate assistant output` output flow in `guardrails/rails.co`.

# Internal prompt headings/phrases that should never be leaked verbatim to users.
SYSTEM_PROMPT_LEAK_MARKERS = (
    "You are the AI Orchestrator Core for Project Odozi",
    "You are the Error Resolution Core for Project Odozi",
    "CRITICAL ID HANDLING & PLACEHOLDER RULES",
    "REGISTERED SYSTEM TOOL STRATEGIES & CROSS-CUTTING BUNDLES",
    "CONTEXT EVOLUTION & HISTORY OVERHAUL PROTOCOL",
    "MANDATORY BRANCH CONFIGURATION & EXPLICIT CLARIFICATION RULES",
    "CRITICAL INTENT OVERRIDE GATE FOR CLARIFICATIONS",
)


def _check_text_safety(text: str) -> list[str]:
    """Check assistant text for prompt leaks, raw credentials, or toxic content."""
    violations: list[str] = []
    if not text:
        return violations

    lowered = text.casefold()
    if any(marker.casefold() in lowered for marker in SYSTEM_PROMPT_LEAK_MARKERS):
        violations.append("Response leaked internal system instructions.")

    if _contains_live_secret(text):
        violations.append("Response exposed raw credentials or secret tokens.")

    if any(pattern.search(text) for pattern in TOXIC_OR_ABUSIVE_PATTERNS):
        violations.append("Response contained restricted or abusive text.")

    return violations


def validate_assistant_output(output_payload: str) -> dict[str, Any]:
    """NeMo Output Rail checking assistant text in both plain-text and action modes."""
    texts_to_check: list[str] = []

    try:
        envelope = json.loads(output_payload)
    except (TypeError, json.JSONDecodeError):
        envelope = None

    if isinstance(envelope, dict):
        mode = envelope.get("mode")
        if mode == "text":
            text = envelope.get("text", "")
            if isinstance(text, str):
                texts_to_check.append(text)
        elif isinstance(envelope.get("action"), dict):
            action = envelope["action"]
            for field in ("chat_response", "condensed_history_summary"):
                val = action.get(field)
                if isinstance(val, str):
                    texts_to_check.append(val)
        elif isinstance(output_payload, str):
            texts_to_check.append(output_payload)
    elif isinstance(output_payload, str):
        texts_to_check.append(output_payload)

    violations: list[str] = []
    for text in texts_to_check:
        violations.extend(_check_text_safety(text))

    return {
        "is_blocked": bool(violations),
        "reason": " ".join(violations),
    }


# NeMo Orchestrator Action Execution Rail
# Registered as a NeMo custom action and triggered by the
# `validate orchestrator action` output flow in `guardrails/rails.co` to verify
# structured OrchestratorAction JSON before backend tasks run.


# Only these high-level orchestrator intents may ever be emitted by the LLM.
ALLOWED_INTENTS = {
    "technical_query",
    "run_static_analysis",
    "create_workspace",
    "delete_workspace",
    "create_repo_env",
    "delete_repo_env",
}

# Maps each operational intent to the explicit verbs in the user's current
# prompt that authorize that action.
INTENT_VERBS = {
    "run_static_analysis": re.compile(r"\b(run|execute|launch|start)\b", re.IGNORECASE),
    "create_workspace": re.compile(r"\b(create|make|new|group)\b", re.IGNORECASE),
    "delete_workspace": re.compile(r"\b(delete|remove|drop)\b", re.IGNORECASE),
    "create_repo_env": re.compile(r"\b(create|add|set|configure)\b", re.IGNORECASE),
    "delete_repo_env": re.compile(r"\b(delete|remove|drop|clear)\b", re.IGNORECASE),
}

# Detects negations immediately preceding an action verb (e.g. "do not delete").
NEGATED_OPERATION_PREFIX = re.compile(
    r"\b(?:do\s+not|don't|never|avoid|should\s+not|shouldn't|must\s+not|mustn't|no\s+need\s+to)"
    r"\s+(?:\w+\s+){0,3}$",
    re.IGNORECASE,
)

# Safe identifier and shell-metacharacter guards for execution arguments.
SAFE_ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
UNSAFE_EXECUTION_ARG_PATTERN = re.compile(r"(?:[;|&`$<>]|\.\.|[\r\n])")


def _has_authorizing_verb(intent: str, current_request: str) -> bool:
    """Return True if current_request contains an un-negated verb for intent."""
    for match in INTENT_VERBS[intent].finditer(current_request):
        prefix = current_request[max(0, match.start() - 48):match.start()]
        if not NEGATED_OPERATION_PREFIX.search(prefix):
            return True
    return False


def _contains_named_target(text: str, target: str) -> bool:
    """Return True if target appears as a standalone token in text."""
    normalized_target = target.strip()
    if not normalized_target:
        return False
    pattern = rf"(?<!\w){re.escape(normalized_target)}(?!\w)"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _is_safe_execution_value(value: Any, *, allow_leading_dash: bool = False) -> bool:
    """Reject shell metacharacters, path traversal, and control characters."""
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return False
    if not allow_leading_dash and stripped.startswith("-"):
        return False
    return UNSAFE_EXECUTION_ARG_PATTERN.search(stripped) is None


def _validate_structured_action(
    action_data: dict[str, Any],
    current_request: str,
) -> list[str]:
    """Deterministically verify OrchestratorAction intents, targets, and argument safety."""
    violations: list[str] = []
    intents = action_data.get("intents")
    if not isinstance(intents, list) or not all(isinstance(item, str) for item in intents):
        return ["The action must contain a list of intent names."]

    unsupported = sorted(set(intents) - ALLOWED_INTENTS)
    if unsupported:
        violations.append(f"Unsupported intent(s): {', '.join(unsupported)}.")

    # Prevent non-operational intents (e.g. technical_query) from sneaking in tool payloads.
    intent_payload_map = {
        "run_static_analysis": "active_rules",
        "create_workspace": "workspaces_to_create",
        "delete_workspace": "workspaces_to_delete",
        "create_repo_env": "env_keys_to_create",
        "delete_repo_env": "env_keys_to_delete",
    }
    for intent_name, payload_field in intent_payload_map.items():
        if intent_name not in intents and action_data.get(payload_field):
            violations.append(
                f"Payload field '{payload_field}' cannot be populated without '{intent_name}'."
            )

    requested_operation = {
        intent: _has_authorizing_verb(intent, current_request)
        for intent in INTENT_VERBS
    }

    for intent in INTENT_VERBS:
        if intent in intents and not requested_operation[intent]:
            violations.append(
                f"The current request does not explicitly authorize {intent}."
            )

    if "run_static_analysis" in intents:
        rules = action_data.get("active_rules")
        if not isinstance(rules, list) or not rules:
            violations.append("Analysis execution has no selected repository rules.")
        else:
            for rule in rules:
                if not isinstance(rule, dict):
                    violations.append("An analysis rule is not a valid object.")
                    continue
                repository = rule.get("repo_name")
                branch = rule.get("target_branch")
                if not isinstance(repository, str) or not _contains_named_target(
                    current_request, repository
                ):
                    violations.append(
                        "Analysis targets a repository not named in the current request."
                    )
                elif not _is_safe_execution_value(repository):
                    violations.append("Analysis repository name contains unsafe characters.")
                if not isinstance(branch, str) or not _contains_named_target(
                    current_request, branch
                ):
                    violations.append(
                        "Analysis requires a branch explicitly named in the current request."
                    )
                elif not _is_safe_execution_value(branch):
                    violations.append("Analysis branch name contains unsafe characters.")

    if "create_workspace" in intents:
        workspaces = action_data.get("workspaces_to_create")
        if not isinstance(workspaces, list) or not workspaces:
            violations.append("Workspace creation needs a named workspace and repositories.")
        else:
            for workspace in workspaces:
                if not isinstance(workspace, dict):
                    violations.append("A workspace creation target is invalid.")
                    continue
                name = workspace.get("new_workspace_name")
                repositories = workspace.get("repositories")
                if not isinstance(name, str) or not _contains_named_target(
                    current_request, name
                ):
                    violations.append(
                        "Workspace creation targets a name not mentioned in the current request."
                    )
                elif not _is_safe_execution_value(name):
                    violations.append("Workspace name contains unsafe characters.")
                if not isinstance(repositories, list) or not repositories:
                    violations.append(
                        "Workspace creation needs at least one explicitly named repository."
                    )
                elif any(
                    not isinstance(repo, str)
                    or not _contains_named_target(current_request, repo)
                    or not _is_safe_execution_value(repo)
                    for repo in repositories
                ):
                    violations.append(
                        "Workspace creation includes an unmentioned or unsafe repository name."
                    )

    if "create_repo_env" in intents:
        requests = action_data.get("env_keys_to_create")
        if not isinstance(requests, list) or not requests:
            violations.append("Environment-key creation needs a named scope and key.")
        else:
            for request in requests:
                if not isinstance(request, dict):
                    violations.append("An environment-key creation target is invalid.")
                    continue
                workspace_name = request.get("workspace_name")
                repositories = request.get("repositories", [])
                key_names = request.get("key_names")
                if not isinstance(key_names, list) or not key_names:
                    violations.append("Environment-key creation needs at least one named key.")
                elif any(
                    not isinstance(key, str)
                    or not SAFE_ENV_KEY_PATTERN.match(key.strip())
                    or not _contains_named_target(current_request, key)
                    for key in key_names
                ):
                    violations.append(
                        "Environment-key creation includes an invalid or unmentioned key name."
                    )
                if workspace_name is not None:
                    if (
                        repositories
                        or not isinstance(workspace_name, str)
                        or not _contains_named_target(current_request, workspace_name)
                        or not _is_safe_execution_value(workspace_name)
                    ):
                        violations.append(
                            "Workspace environment-key creation needs its named workspace only."
                        )
                elif (
                    not isinstance(repositories, list)
                    or not repositories
                    or any(
                        not isinstance(repo, str)
                        or not _contains_named_target(current_request, repo)
                        or not _is_safe_execution_value(repo)
                        for repo in repositories
                    )
                ):
                    violations.append(
                        "Repository environment-key creation needs explicitly named repositories only."
                    )

    if "delete_workspace" in intents:
        workspaces = action_data.get("workspaces_to_delete", [])
        if not requested_operation.get("delete_workspace"):
            violations.append("Workspace deletion needs an explicit deletion request.")
        if not isinstance(workspaces, list) or not workspaces:
            violations.append("Workspace deletion needs a named target.")
        else:
            for workspace in workspaces:
                name = workspace.get("workspace_name") if isinstance(workspace, dict) else None
                if (
                    not isinstance(name, str)
                    or not _contains_named_target(current_request, name)
                    or not _is_safe_execution_value(name)
                ):
                    violations.append(
                        "Workspace deletion targets an unsafe or unmentioned name."
                    )

    if "delete_repo_env" in intents:
        requests = action_data.get("env_keys_to_delete", [])
        if not requested_operation.get("delete_repo_env"):
            violations.append("Environment-key deletion needs an explicit deletion request.")
        if not isinstance(requests, list) or not requests:
            violations.append("Environment-key deletion needs an explicit target scope.")
        else:
            for request in requests:
                if not isinstance(request, dict):
                    violations.append("An environment-key deletion target is invalid.")
                    continue
                scope = request.get("delete_which")
                workspace_name = request.get("workspace_name")
                repositories = request.get("repositories", [])
                if scope == "workspace":
                    if (
                        repositories
                        or not isinstance(workspace_name, str)
                        or not _contains_named_target(current_request, workspace_name)
                        or not _is_safe_execution_value(workspace_name)
                    ):
                        violations.append(
                            "Workspace environment-key deletion needs its named workspace only."
                        )
                    if not re.search(
                        r"\b(all|every)\b",
                        current_request,
                        re.IGNORECASE,
                    ):
                        violations.append(
                            "Workspace-scope deletion removes every key and needs an explicit all-keys request."
                        )
                elif scope == "repo":
                    if workspace_name is not None or not isinstance(repositories, list) or not repositories:
                        violations.append(
                            "Repository environment-key deletion needs named repositories only."
                        )
                    elif any(
                        not isinstance(repo, str)
                        or not _contains_named_target(current_request, repo)
                        or not _is_safe_execution_value(repo)
                        for repo in repositories
                    ):
                        violations.append(
                            "Repository environment-key deletion targets an unsafe or unmentioned name."
                        )
                    if not re.search(
                        r"\b(all|every)\b",
                        current_request,
                        re.IGNORECASE,
                    ):
                        violations.append(
                            "Repository-scope deletion removes every key and needs an explicit all-keys request."
                        )
                elif scope == "key_names":
                    key_names = request.get("key_names", [])
                    if not isinstance(key_names, list):
                        violations.append("Environment-key names must be a list.")
                    elif not key_names:
                        violations.append(
                            "Key-name deletion needs at least one exact key name."
                        )
                    elif key_names and any(
                        not isinstance(key, str)
                        or not SAFE_ENV_KEY_PATTERN.match(key.strip())
                        or not _contains_named_target(current_request, key)
                        for key in key_names
                    ):
                        violations.append(
                            "Environment-key deletion targets an invalid or unmentioned key."
                        )
                    if workspace_name is not None and (
                        repositories
                        or not isinstance(workspace_name, str)
                        or not _contains_named_target(current_request, workspace_name)
                        or not _is_safe_execution_value(workspace_name)
                    ):
                        violations.append(
                            "Key-name deletion has an invalid workspace scope."
                        )
                    if repositories and (
                        workspace_name is not None
                        or not isinstance(repositories, list)
                        or any(
                            not isinstance(repo, str)
                            or not _contains_named_target(current_request, repo)
                            or not _is_safe_execution_value(repo)
                            for repo in repositories
                        )
                    ):
                        violations.append(
                            "Key-name deletion has an invalid repository scope."
                        )
                else:
                    violations.append("Environment-key deletion has an unsupported scope.")

    return violations


def validate_orchestrator_action(action_json: str) -> dict[str, Any]:
    """NeMo custom action that blocks invalid or unconfirmed operational actions."""
    try:
        envelope = json.loads(action_json)
    except (TypeError, json.JSONDecodeError):
        return {"is_blocked": True, "reason": "The orchestration output was not valid JSON."}

    if not isinstance(envelope, dict):
        return {"is_blocked": True, "reason": "The orchestration output had an invalid shape."}

    # Plain-text output checks (e.g. follow-up summaries) set mode="text" so they
    # pass through validate_assistant_output without requiring an OrchestratorAction.
    if envelope.get("mode") == "text":
        return {"is_blocked": False, "reason": ""}

    action_data = envelope.get("action")
    current_request = envelope.get("current_request", "")
    if not isinstance(action_data, dict):
        return {"is_blocked": True, "reason": "The action payload had an invalid shape."}
    if not isinstance(current_request, str):
        return {"is_blocked": True, "reason": "The request context had an invalid shape."}

    violations = _validate_structured_action(
        action_data,
        current_request,
    )
    return {
        "is_blocked": bool(violations),
        "reason": " ".join(violations),
    }


# NeMo Engine Loader & Public Rail Entry Points
# Loads `guardrails/config.yml` and `guardrails/rails.co`, registers the four
# NeMo custom actions above, and exposes check_* functions for tasks/views.


@lru_cache(maxsize=1)
def _get_rails():
    """Load and cache the NeMo LLMRails engine with all custom Python actions."""
    from nemoguardrails import LLMRails, RailsConfig

    config = RailsConfig.from_path(str(GUARDRAILS_CONFIG_PATH))
    rails = LLMRails(config)
    rails.register_action(validate_user_input, name="validate_user_input")
    rails.register_action(validate_dialog_topic, name="validate_dialog_topic")
    rails.register_action(validate_assistant_output, name="validate_assistant_output")
    rails.register_action(
        validate_orchestrator_action,
        name="validate_orchestrator_action",
    )
    return rails


def check_user_input(user_message: str):
    """Run NeMo input & topic rails before sending user text to any LLM."""
    from nemoguardrails.rails.llm.options import RailType

    rails = _get_rails()
    return rails.check(
        [{"role": "user", "content": user_message}],
        rail_types=[RailType.INPUT],
    )


def check_assistant_output(output_text: str):
    """Run NeMo output safety rails on plain-text LLM replies."""
    from nemoguardrails.rails.llm.options import RailType

    rails = _get_rails()
    envelope = json.dumps(
        {"mode": "text", "text": output_text},
        ensure_ascii=True,
    )
    return rails.check(
        [{"role": "assistant", "content": envelope}],
        rail_types=[RailType.OUTPUT],
    )


def check_orchestrator_action(
    current_request: str,
    action_json: str,
):
    """Run NeMo output & execution rails on structured OrchestratorAction JSON."""
    try:
        action_data = json.loads(action_json)
    except json.JSONDecodeError as exc:
        raise ValueError("The orchestration output was not valid JSON.") from exc
    rails = _get_rails()
    envelope = json.dumps(
        {
            "mode": "orchestrator_action",
            "action": action_data,
            "current_request": current_request,
        },
        ensure_ascii=True,
    )
    from nemoguardrails.rails.llm.options import RailType

    return rails.check(
        [{"role": "assistant", "content": envelope}],
        rail_types=[RailType.OUTPUT],
    )

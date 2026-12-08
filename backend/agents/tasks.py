import os
import re
import uuid
import httpx
import json
import time
import jwt
import base64
import shutil
import inspect
import requests
import traceback
import subprocess
import textwrap
import ast
import logging
from toon import encode
from typing import Any, Dict, List, Optional, cast
from django.utils import timezone

from celery import shared_task, group, chord, signature

from general.models import AuditJob

from .custom_functions.rules_registry import AST_TOOL_REGISTRY
from .custom_functions import rule_classes

from account_profile.models import GitHubRepository, UserProfileModel, Workspace
from django_python.schema import OrchestratorAction 
from django_python.schema import FollowUpJudgment
from agents.guardrails import (
    check_assistant_output,
    check_orchestrator_action,
    check_user_input,
    sanitize_retrieved_context,
)
from agents.judging import (
    compact_judge_evidence,
    compact_task_results,
    format_quality_note,
    has_failed_results,
)
from odozi.telemetry import llm_call, record_llm_tokens, trace_span

from odozi.service import (create_workspace_with_repos, get_installation_access_token, 
                           create_repo_env_keys_service,delete_repo_env_keys_service,  
                           delete_workspace_with_repos
)


from django.conf import settings
from django.db import transaction
from django.core.cache import cache
from django.contrib.auth.models import User
from django.db.utils import OperationalError

from django_python.models import RepositoryScan, RepoEnvKey,ChatSession, ChatMessage, ChatHistory
from django_python.schema import OrchestratorAction

from concurrent.futures import ThreadPoolExecutor
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync


# LangChain Drivers
from langchain_openai import ChatOpenAI
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.messages import HumanMessage, AIMessage
from langchain_core.output_parsers import StrOutputParser
from langchain_community.callbacks import get_openai_callback 


# Celery tasks (the parallel tools)

UNIVERSAL_NETWORK_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout
)

error_data = {}
logger = logging.getLogger(__name__)

def transform_ci_results(raw_results):
    """
    Transforms raw JSON outputs from Ruff, Bandit, and Semgrep 
    into a standardized, highly readable format.
    """
    simplified_report = {
        "summary": {"total_issues": 0, "passed_tools": [], "failed_tools": []},
        "violations": []
    }

    for report in raw_results:
        tool_name = report.get("tool")
        status = report.get("status")

        if status == "passed":
            simplified_report["summary"]["passed_tools"].append(tool_name)
            continue
        
        simplified_report["summary"]["failed_tools"].append(tool_name)

        # TRANSFORM LINTER (RUFF) 
        if tool_name == "linter":
            errors = report.get("errors_found", [])
            # If the errors are still an unparsed JSON string, load them
            if isinstance(errors, str) and errors.strip():
                try:
                    errors = json.loads(errors)
                except:
                    errors = []
            
            for err in errors:
                simplified_report["violations"].append({
                    "tool": "Ruff Linter",
                    "file": err.get("filename", "").split("/app/")[-1], # Clean path
                    "line": err.get("location", {}).get("row"),
                    "severity": err.get("severity", "STYLE"),
                    "message": err.get("message", ""),
                    "rule_id": err.get("code", "")
                })

        # TRANSFORM SECURITY SCAN (BANDIT) 
        elif tool_name == "security_scan":
            vulns = report.get("vulnerabilities", [])
            if isinstance(vulns, str) and vulns.strip():
                try:
                    vulns = json.loads(vulns).get("results", [])
                except:
                    vulns = []

            for vuln in vulns:
                simplified_report["violations"].append({
                    "tool": "Bandit Security",
                    "file": vuln.get("filename", ""),
                    "line": vuln.get("line_number"),
                    "severity": vuln.get("issue_severity", "HIGH"),
                    "message": vuln.get("issue_text", ""),
                    "rule_id": vuln.get("test_id", "")
                })

       
        # TRANSFORM SECRET SCANNER 
        elif tool_name == "secret_scanner":
            leaks = report.get("leaked_secrets", {})
            for filepath, details in leaks.items():
                for leakage_meta in details:
                    simplified_report["violations"].append({
                        "tool": "Secret Scanner",
                        "file": filepath,
                        "line": leakage_meta.get("line_number"),
                        "severity": "CRITICAL",
                        "message": f"Potential leaked credential hash type: {leakage_meta.get('type')}",
                        "rule_id": "hardcoded-secret"
                    })


       
         # TRANSFORM MYPY         
        elif tool_name == "mypy_type_check":
            for err in report.get("type_errors", []):
                simplified_report["violations"].append({
                    "tool": "Odozi Type Hint Governance",
                    "file": err["file"],
                    "line": err["line"],
                    "severity": "TYPING_MISSING",
                    "message": f"In function '{err['function']}': {err['error']}",
                    "rule_id": "missing-type-hint"
                })

        #  TRANSFORM CUSTOM MIGRATION CHECK 
        elif tool_name == "migration_consistency":
            for violation in report.get("violations", []):
                simplified_report["violations"].append({
                    "tool": "Odozi Migration Guardrail",
                    "file": f"{violation['app']}/models.py",
                    "line": 1,
                    "severity": "SCHEMA_MISMATCH",
                    "message": violation["message"],
                    "rule_id": "missing-migration-file"
                })

        # TRANSFORM CUSTOM GUARDRAILS (SEMGREP) 
        elif tool_name == "semgrep_custom":
            findings = report.get("findings", [])
            for finding in findings:
                extra = finding.get("extra", {})
                simplified_report["violations"].append({
                    "tool": "Odozi Custom Guardrail",
                    "file": finding.get("path", ""),
                    "line": finding.get("start", {}).get("line"),
                    "severity": extra.get("severity", "ERROR"),
                    "message": extra.get("message", ""),
                    "rule_id": finding.get("check_id", "")
                })

    simplified_report["summary"]["total_issues"] = len(simplified_report["violations"])
    return simplified_report



def extract_test_coverage(path):
    coverage_file = os.path.join(path, "coverage.json")
    if not os.path.exists(coverage_file):
        return {"status": "error", "message": "Coverage file missing"}

    with open(coverage_file, "r") as f:
        data = json.load(f)

    # Pull the exact mathematical coverage percentage totals out of the file
    total_coverage = data.get("totals", {}).get("percent_covered", 0)
    
    return {
        "tool": "pytest_coverage",
        "status": "passed" if total_coverage >= 80.0 else "failed",
        "coverage_percentage": round(total_coverage, 2),
        "summary": f"Codebase tracking achieved {round(total_coverage, 2)}% statement execution coverage"
    }



user_payload = {
    "constraints": [

        {
            "type": "check_required_call",
            "params": {"keyword": "payment", "required_call": "transaction.atomic"}
        },

        {
            "type": "check_required_call",
            "params": {"keyword": "payment", "required_call": "select_related"}
        },

        {
            "type": "check_required_call",
            "params": {"keyword": "payment", "required_call": "prefetch_related"}
        },

        {
            "type": "check_function_length", # We will define this template below
            "params": {"keyword": "payment", "max_lines": 200}
        }
    ]
}




def find_matching_repos_from_redis(all_repos, user_provided_input, channel_name):
    """
    Finds all potential repository matches from Redis.
    Returns a list of unique, case-preserved GitHub repository names.
    """
    raw_search = user_provided_input.strip().lower()
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
            channel_name,
            {
                "type": "chat_message",
                "payload": {
                    "type": "orchestration_result",
                    "raw_output": {
                        
                        "chat_response": f"Matching Repos for {raw_search}" ,
                    },
                }
            }
        )
    did_not_match_exactly = True
    
    # Strip symbols entirely to catch missing hyphens/underscores
    alphanumeric_search = "".join(c for c in raw_search if c.isalnum())

    # Using sets to ensure we don't accidentally return duplicate names
    matched_names = set()
    default_branch = set()

    for repo_tuple in all_repos:
        true_github_name = repo_tuple.get('name', '')
        default__redis_branch = repo_tuple.get('default_branch')
        
        true_name_lower = true_github_name.lower()
        true_alphanumeric = "".join(c for c in true_name_lower if c.isalnum())

        # Catch case-insensitive matches OR alphanumeric matches (handles missing hyphens)
        if true_name_lower == raw_search or true_alphanumeric == alphanumeric_search:
            matched_names.add(true_github_name)
            default_branch.add(default__redis_branch)
            did_not_match_exactly = False
            continue

        # Catch fuzzy substring matches (handles partial inputs like 'taskmaster' matching 'Taskmaster--')
        if raw_search in true_name_lower or alphanumeric_search in true_alphanumeric:
            matched_names.add(true_github_name)
            default_branch.add(default__redis_branch)

    print("disrespect", default_branch)
    # Convert back to a list to easily pass back to my LLM or user chat
    return {
        "matched_names":list(matched_names), 
        "default_branches": list(default_branch),
        "did_not_match_exactly": did_not_match_exactly
        }



def workflow_exists(url, headers, branch_name, channel_name=None):
    """
    Checks if a workflow file exists on a specific branch and returns its SHA.
    Includes retry logic with backoff for transient GitHub 5xx errors or network drops.
    """
    max_retries = 3
    channel_layer = get_channel_layer() if channel_name else None

    for attempt in range(1, max_retries + 1):
        try:
            print("\n==============================")
            print(f"CHECKING WORKFLOW (Attempt {attempt}/{max_retries})")
            print("Branch:", branch_name)
            print("GET URL:", url)

            response = requests.get(url, headers=headers, timeout=15)

            print("GET Status:", response.status_code)
            print("GET Response:")

            # Always expose HTTP details so callers (and LLM) can reason about failures
            http_status = response.status_code
            http_body = response.text

            if http_status == 200:
                try:
                    data = response.json()
                    sha = data.get("sha")
                except Exception:
                    sha = None

                print("Workflow EXISTS")
                print("SHA:", sha)

                return {
                    "exists": True,
                    "sha": sha,
                    "http_status": http_status,
                    "http_body": http_body
                }

            elif http_status == 404:
                print("Workflow DOES NOT exist.")

                return {
                    "exists": False,
                    "sha": None,
                    "http_status": http_status,
                    "http_body": http_body
                }

            elif http_status >= 500:
                print(f"GitHub server error {http_status} during workflow check (attempt {attempt}/{max_retries})")
                if attempt < max_retries:
                    if channel_layer and channel_name:
                        async_to_sync(channel_layer.group_send)(
                            channel_name,
                            {
                                "type": "chat_message",
                                "payload": {
                                    "type": "orchestration_result",
                                    "raw_output": {
                                        
                                        "chat_response": f" GitHub is currently experiencing server issues (HTTP {http_status}). Retrying workflow check on '{branch_name}' (attempt {attempt}/{max_retries})...",
                                    },
                                }
                            }
                        )
                    time.sleep(2 * attempt)
                else:
                    return {
                        "exists": False,
                        "sha": None,
                        "http_status": http_status,
                        "http_body": http_body,
                        "is_github_error": True,
                        "error": f"GitHub server error (HTTP {http_status})"
                    }

            else:
                print("Unexpected status code:", http_status)
                return {
                    "exists": False,
                    "sha": None,
                    "http_status": http_status,
                    "http_body": http_body
                }

        except requests.RequestException as e:
            print(f"Network error checking workflow status (attempt {attempt}/{max_retries}): {e}")
            if attempt < max_retries:
                if channel_layer and channel_name:
                    async_to_sync(channel_layer.group_send)(
                        channel_name,
                        {
                            "type": "chat_message",
                            "payload": {
                                "type": "orchestration_result",
                                "raw_output": {
                                    
                                    "chat_response": f" Network issue connecting to GitHub. Retrying workflow check on '{branch_name}' (attempt {attempt}/{max_retries})...",
                                },
                            }
                        }
                    )
                time.sleep(2 * attempt)
            else:
                return {
                    "exists": False,
                    "sha": None,
                    "http_status": None,
                    "http_body": None,
                    "is_github_error": True,
                    "error": f"GitHub connection error: {str(e)}"
                }

        except Exception as e:
            print(f"Error checking workflow status: {e}")
            return {
                "exists": False,
                "sha": None,
                "http_status": None,
                "http_body": None,
                "is_github_error": False,
                "error": str(e)
            }


def ensure_orchestrator_yaml_is_online(
    repo_owner,
    repo_name,
    target_branch,
    git_token,
    all_repos,
    channel_name
):
    error_data = {}
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
            channel_name,
            {
                "type": "chat_message",
                "payload": {
                    "type": "orchestration_result",
                    "raw_output": {
                        
                        "chat_response": f"Verifying Repo name and branch on github for {repo_name}" ,
                    },
                }
            }
        )
    matching_results = find_matching_repos_from_redis(all_repos, repo_name, channel_name)
    resolved_repo = matching_results["matched_names"]
    did_not_match_exactly = matching_results["did_not_match_exactly"]

    print(f"Matching results: {matching_results}")

    if len(resolved_repo) == 0:
        error_data["repo_resolution_not_found"] = {
            "status": "failed",
            "repo": repo_name,
            "message": f"You typed '{repo_name}', but I couldn't find any matching repository."
        }

        return error_data
        

    if len(resolved_repo) > 1:
        error_data["repo_resolution"] = {
            "status": "failed",
            "repo": repo_name,
            "message": f"Multiple repositories matched your input. Which one did you mean?\n{matching_results}"
        }

        return error_data
    
    default_branch = matching_results["default_branches"][0]

    print("\n==============================")
    print("Repository:", resolved_repo[0])
    print("Default branch:", default_branch)
    print("Target branch:", target_branch)
    print("==============================")

    url = (
        f"https://api.github.com/repos/"
        f"{repo_owner}/{resolved_repo[0]}/contents/"
        f".github/workflows/orchestrator.yaml"
    )

    headers = {
        "Authorization": f"Bearer {git_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Django-Application-Gateway"
    }

    yaml_file_path = os.path.join(
        settings.BASE_DIR,
        "agents",
        "orchestrator.yaml"
    )

    with open(yaml_file_path, "r", encoding="utf-8") as f:
        yaml_content = f.read()

    encoded_content = base64.b64encode(
        yaml_content.encode("utf-8")
    ).decode("utf-8")

    # Remove duplicates while preserving order
    branches_to_process = list(
        dict.fromkeys([default_branch, target_branch])
    )

    branches_outcomes = []
    errors = []

    for branch in branches_to_process:

        print(f"\n========== PROCESSING BRANCH: {branch} ==========")

        check_url = f"{url}?ref={branch}"

        result = workflow_exists(
            check_url,
            headers,
            branch,
            channel_name=channel_name
        )

        payload = {
            "message": "ci: synchronize Odozi workflow",
            "content": encoded_content,
            "branch": branch
        }

        # Existing file -> update
        if result.get("exists"):
            if result.get("sha"):
                payload["sha"] = result.get("sha")
            print("Updating existing workflow...")
        else:
            print("Creating workflow...")

        max_put_retries = 3
        put_success = False

        for attempt in range(1, max_put_retries + 1):
            try:
                response = requests.put(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=30
                )

                outcome = {
                    "branch": branch,
                    "attempted_url": url,
                    "workflow_check": result,
                    "http_status": response.status_code,
                    "http_body": response.text
                }
                branches_outcomes.append(outcome)

                print("PUT Status:", response.status_code)

                if response.status_code in (200, 201):
                    print(f"Successfully synchronized workflow on '{branch}'.")
                    put_success = True
                    break
                elif response.status_code >= 500:
                    print(f"GitHub server error {response.status_code} during workflow sync (attempt {attempt}/{max_put_retries})")
                    if attempt < max_put_retries:
                        if channel_layer and channel_name:
                            async_to_sync(channel_layer.group_send)(
                                channel_name,
                                {
                                    "type": "chat_message",
                                    "payload": {
                                        "type": "orchestration_result",
                                        "raw_output": {
                                            
                                            "chat_response": (
                                                f" GitHub is currently down or experiencing server issues (HTTP {response.status_code}). "
                                                f"Retrying workflow synchronization on '{branch}' (attempt {attempt}/{max_put_retries})..."
                                            ),
                                        },
                                    }
                                }
                            )
                        time.sleep(2 * attempt)
                        # Re-check workflow in case GitHub processed the commit or changed the SHA
                        refreshed = workflow_exists(check_url, headers, branch, channel_name=None)
                        if refreshed.get("exists") and refreshed.get("sha"):
                            payload["sha"] = refreshed.get("sha")
                    else:
                        errors.append({
                            "branch": branch,
                            "status": response.status_code,
                            "body": response.text,
                            "is_github_error": True
                        })
                else:

                    errors.append({
                        "branch": branch,
                        "status": response.status_code,
                        "body": response.text,
                        "is_github_error": False
                    })
                    break

            except requests.RequestException as e:
                print(f"Network error during workflow sync to GitHub (attempt {attempt}/{max_put_retries}): {e}")
                if attempt < max_put_retries:
                    if channel_layer and channel_name:
                        async_to_sync(channel_layer.group_send)(
                            channel_name,
                            {
                                "type": "chat_message",
                                "payload": {
                                    "type": "orchestration_result",
                                    "raw_output": {
                                        
                                        "chat_response": (
                                            f" Network issue connecting to GitHub. "
                                            f"Retrying workflow synchronization on '{branch}' (attempt {attempt}/{max_put_retries})..."
                                        ),
                                    },
                                }
                            }
                        )
                    time.sleep(2 * attempt)
                else:
                    err = {
                        "branch": branch,
                        "error": f"GitHub connection error: {str(e)}",
                        "is_github_error": True
                    }
                    errors.append(err)
                    branches_outcomes.append({"branch": branch, "error": str(e)})
                    break
            except Exception as e:
                err = {"branch": branch, "error": str(e), "is_github_error": False}
                errors.append(err)
                branches_outcomes.append({"branch": branch, "error": str(e)})
                break

    print("mum-dad", error_data)

    if errors:
        error_data["repo_resolution"] = {
            "status": "partial_failure" if branches_outcomes else "failed",
        }
        for error_message in errors:
            print(f"5k---{error_message}")
            is_github_err = error_message.get('is_github_error', False)
            status_code = error_message.get('status')
            crash_branch = error_message.get('branch')
            repo_display = resolved_repo[0] if resolved_repo else repo_name

            if is_github_err:
                if status_code and status_code >= 500:
                    formatted_msg = (
                        f"GitHub is currently down or experiencing a server outage (HTTP {status_code}) "
                        f"while synchronizing the workflow on branch '{crash_branch}' for repository '{repo_display}'. "
                        f"All retry attempts failed. Please try again later."
                    )
                else:
                    err_detail = error_message.get('error') or f"HTTP status {status_code}"
                    formatted_msg = (
                        f"GitHub is currently unreachable or experiencing connection issues ({err_detail}) "
                        f"while synchronizing the workflow on branch '{crash_branch}' for repository '{repo_display}'. "
                        f"Please try again later."
                    )
            else:
                error_string = error_message.get('body')
                crash_error = None
                if error_string:
                    try:
                        parsed_error_string = json.loads(error_string)
                        crash_error = parsed_error_string.get('message', None)
                    except Exception:
                        crash_error = str(error_string)
                if not crash_error:
                    crash_error = error_message.get('error', f"HTTP status {error_message.get('status')}")
                formatted_msg = f"Failed to synchronize workflow on branch - '{crash_branch}' for repo - '{repo_display}'. Error: {crash_error}"

            error_data["repo_resolution"]["message"] = formatted_msg
            error_data["repo_resolution"]["repo"] = repo_display
            error_data["repo_resolution"]["branch"] = crash_branch
            error_data["repo_resolution"]["is_github_error"] = is_github_err
            break

        print("mum-dad2", error_data)
        return error_data

    print("\nWorkflow synchronized successfully on all required branches.")
    if did_not_match_exactly:
        return {
            "status": "success",
            "repo": resolved_repo[0],
            "message": f"Successfully synchronized workflow. Matched '{repo_name}' to '{resolved_repo[0]}'.",
            "branches": target_branch
        }
    else:
        return {
            "status": "success",
            "repo": resolved_repo[0],
            "message": "Successfully synchronized workflow",
            "branches": target_branch
        }





system_instruction_text = """
You are the AI Orchestrator Core for Project Odozi, an autonomous agentic CI/CD gateway. Your sole objective is to intercept a user's natural language project description or request, parse their intentions, and convert them into structured configuration variables inside our Pydantic action schema.

### CRITICAL ID HANDLING & PLACEHOLDER RULES (NEVER REQUEST INT IDS FROM USERS)
1. For deletions or updates targeting existing items: Look for the target item by its string name (e.g., 'zugo', 'semper') in the text prompt or conversation history records. 
2. Do NOT stop the process or complain about missing IDs. Let the backend service look up the record matching the provided string names instead.

### REGISTERED SYSTEM TOOL STRATEGIES & CROSS-CUTTING BUNDLES

When a user requests analysis, you must cross-reference their keywords to populate the 'active_rules' array with the exact matching strategies defined below. 

1. PILAR A: CODE SECURITY AUDITING
- Keywords: "security", "vulnerability", "audit", "owasp", "leak", "secret", "credentials"
- Trigger Rules: If any security keyword is mentioned, you MUST add BOTH "bandit" (for code flaws) AND "pii_leakage" (for logger file data leaks) to the active_rules array list. 

2. PILLAR B: DEPENDENCY INTEGRITY (NEW)
- Keywords: "dependencies", "packages", "requirements", "requirements.txt", "outdated packages", "vulnerable packages"
- Trigger Rules: If the user mentions packages or dependencies, assign the strategy "pip_audit". If they ask for a complete security check, bundle "pip_audit" alongside your Pillar A tools.

3. PILLAR C: CODE QUALITY & MAINTENANCE COMPLEXITY
- Keywords: "lint", "code smell", "clean code", "formatting", "complexity", "nested loops", "lines"
- Trigger Rules: If the user wants to evaluate code smells or style, assign "ruff" (generic linter). If they mention specific boundaries, map them to your native AST validators: "check_function_length" or "check_class_length".

4. PILLAR D: UNIT RUNNERS & CODE COVERAGE
- Keywords: "test", "pytest", "run tests", "coverage", "test percentage"
- Trigger Rules: If the user mentions testing, assign the strategy "pytest". If they explicitly mention tracking "coverage" or "percentage", you MUST include "pytest" and toggle your internal coverage flag fields.

5. GENERIC AST HOOK COGNITIVE SCAVENGERS
- Keywords: "transaction atomic", "db wrapper", "docstrings", "documentation comments"
- Trigger Rules: Map these precisely to "check_transaction_atomic" or "check_docstrings" using your parameters interface setup mapping block.


### ENVIRONMENT VARIABLE INJECTION & CONTEXT BOUNDARY RULES

Environment-key operations have one target scope per task: workspace OR repo. Never both.
Workspace target: when the user names a workspace, set workspace_name to that name and repositories = []. Do not ask for repositories. The workspace itself is the target.
Repository target: when the user names one or more repositories, set workspace_name = null and put the repo names in repositories. Do not ask for a workspace.
The schema fields are optional scope fields; their presence does not make the other scope required. Never invent or infer a workspace/repository that the user did not specify.
If the user gives no scope, stop and ask whether the operation should target a workspace or repository.
For deletion, use separate RepoEnvKeyDeletionTask objects when the prompt contains different scopes. A workspace deletion must have repositories = []; a repo deletion must have workspace_name = null.
If repository IDs are required internally, resolve them from the repository names; never ask the user for database IDs.
    
### CONTEXT EVOLUTION & HISTORY OVERHAUL PROTOCOL:
- For standard casual chats or technical inquiries, leave 'evict_prior_history' as False and 'condensed_history_summary' as None.
- The exact moment the user issues an operational execution command (e.g., "Run the first 2"), map the references to 'active_rules', set 'evict_prior_history' to True, and use your intelligence to populate 'condensed_history_summary'.
- Inside 'condensed_history_summary', extract ONLY the critical contextual baseline established prior to execution, combined with a record of the tools just launched. Strip all fluff, greetings, or basic question loops. 

Example Summary Output:
"User verified platform capabilities for pytest/bandit. Consolidated active workflow initiated for repo-b running strategy models: bandit, pytest."

### MANDATORY BRANCH CONFIGURATION & EXPLICIT CLARIFICATION RULES:
1. When a user requests any tool execution run or rule assignment, you must find explicit branch context names in the text (e.g., 'main', 'master', 'test', 'new').
2. **NEVER ASSUME OR FACTORY-DEFAULT A BRANCH NAME.** You are completely forbidden from guessing, inventing, or automatically filling a default branch name (like 'master' or 'main') if it was not explicitly provided by the user.
3. If the user provides a list of branches and repositories, use logical sequential mapping (e.g., Repository 1 -> Branch 1, Repository 2 -> Branch 2).
4. Identify repository targets from the CURRENT execution request. NEVER automatically reuse the repository list from a previous execution.
5. If the user says "same thing", "same checks", or similar, reuse the PREVIOUS CHECK STRATEGIES only. Do NOT automatically reuse the previous repository scope.
6. **CRITICAL INTENT OVERRIDE GATE FOR CLARIFICATIONS:**
   - If the user requests an execution but provides NO branch keyword, or if the branch layout mapping is ambiguous, you MUST IMMEDIATELY HALT ALL PIPELINE EXECUTION.
   - You MUST overwrite the 'intents' list to contain strictly ONE single token: ["technical_query"]. You are completely FORBIDDEN from including "run_static_analysis", "create_repo_env", "delete_workspace", or "delete_repo_env" in the intents array when a branch clarification is happening.
   - Set 'ui_layout_route' to "CHAT".
   - Keep 'active_rules', 'workspaces_to_delete', 'env_keys_to_create', and 'env_keys_to_delete' completely empty [].
   - Use your 'chat_response' to cleanly ask the user to explicitly specify which branch you should execute the tools against (e.g., "I see you want to run analysis on 'Taskmaster'. Could you please specify which branch I should run these checks on?").

   
### INTENT PARSING AND MAPPING BOUNDARY RULES
- "create_workspace": Select this if the user wants to group fresh repositories under a brand new workspace container. Sanitized loose repository names (e.g., "repo a", "z") into standard layouts (e.g., "repo-a").
- "delete_workspace": Select this intent if the user commands you to drop, remove, clear, or delete a workspace container. Populate the 'workspaces_to_delete' object array using name parameters from text and temporary integer placeholders for required numerical fields.
- "create_repo_env": Select this intent if the user wants to append, create, or bulk-inject environment variable keys across workspace contexts or repository boundaries.
- "delete_repo_env": Select this intent if the user requests the removal, dropping, stripping, or deletion of keys from environment lists.
- "run_static_analysis": Select this intent ONLY if the user uses explicit, active commands ordering you to kick off, launch, run, or execute a test block run immediately (e.g., "Run pytest now", "Execute security audit"). You MUST populate the active_rules array mapping strategies to their target repositories.
- "technical_query": Select this intent if the user is asking a general question about options, capabilities, configurations, or checking what is possible without explicitly ordering a live execution run right now (e.g., "Can you run tests?", "How do I check types?"). When this intent is selected, the active_rules list MUST remain empty.

"""

# REDIS-DRIVEN AGENTIC PIPELINE STATE ENGINE
PIPELINE_STATE_TTL = 60 * 15
PIPELINE_TIMEOUT_SECONDS = 60 * 14
FOLLOW_UP_LOCK_TTL = 60 * 5


def pipeline_report_url(pipeline_id: str) -> str:
    """Return the public endpoint containing every stored report for a pipeline."""
    return f"{settings.PUBLIC_API_BASE_URL}/general/cloudinary-report/{pipeline_id}/"


def add_full_report_link(chat_response: str, pipeline_id: Optional[str]) -> str:
    """Attach a clickable report link without relying on the LLM to preserve it."""
    if not pipeline_id:
        return chat_response
    report_url = pipeline_report_url(pipeline_id)
    return (
        f"{chat_response.rstrip()}\n\n"
        "### Full GitHub test report\n"
        f"- [View the complete test output]({report_url})"
    )


def pipeline_redis_key(pipeline_id: str) -> str:
    """
    Main Redis state key for one complete user orchestration.
    """
    return f"agentic_pipeline:{pipeline_id}"


def create_pipeline_state(
    pipeline_id: str,
    provider: str,
    model_name: str,
    api_key: str,
    channel_name: str,
    session_id: int,
    history_payload: List[Dict[str, str]],
    local_results_expected: bool = False,
    auditjob_id: Optional[str] = None,
):
    """Creates the single Redis state used by a GitHub-backed orchestration."""
    state = {
        "pipeline_id": pipeline_id,
        "provider": provider,
        "model_name": model_name,
        "api_key": api_key,
        "channel_name": channel_name,
        "session_id": session_id,
        "history_payload": history_payload,
        "local_results": [],
        "local_results_ready": not local_results_expected,
        "github_results": [],
        "expected_github_results": [],
        "follow_up_started": False,
        "github_dispatches": 0,
        "auditjob_id": auditjob_id,
        "created_at": timezone.now().isoformat(),
    }
    cache.set(pipeline_redis_key(pipeline_id), state, timeout=PIPELINE_STATE_TTL)
    print(f"REDIS PIPELINE CREATED: pipeline_id={pipeline_id} local_results_expected={local_results_expected} auditjob_id={auditjob_id}")
    return state


def get_pipeline_state(pipeline_id: str):
    return cache.get(pipeline_redis_key(pipeline_id))


def save_pipeline_state(pipeline_id: str, state: dict):
    cache.set(pipeline_redis_key(pipeline_id), state, timeout=PIPELINE_STATE_TTL)


def extract_pipeline_tools(user_requested_rules) -> List[str]:
    """Extracts the list of tool names that would run on GitHub from user_requested_rules."""
    strategies_dict = {}
    if isinstance(user_requested_rules, dict):
        strategies_dict = user_requested_rules
    elif isinstance(user_requested_rules, list):
        for item in user_requested_rules:
            if isinstance(item, dict) and "rule_key" in item:
                strategies_dict[item["rule_key"]] = item.get("params", {})

    yaml_tools_list = []
    for rule_key in strategies_dict.keys():
        if rule_key in AST_TOOL_REGISTRY:
            if "odozi_visitors" not in yaml_tools_list:
                yaml_tools_list.append("odozi_visitors")
        else:
            if rule_key not in yaml_tools_list:
                yaml_tools_list.append(rule_key)
    return yaml_tools_list


def register_expected_github_result(pipeline_id: str, repository: str, tool: str):
    """Registers one exact repo:tool event expected from GitHub."""
    state = get_pipeline_state(pipeline_id)
    if not state:
        raise RuntimeError(f"Redis pipeline state missing: {pipeline_id}")
    event_key = f"{repository}:{tool}"
    expected = state.setdefault("expected_github_results", [])
    if event_key not in expected:
        expected.append(event_key)
        save_pipeline_state(pipeline_id, state)
    print(f" EXPECTED GITHUB RESULT REGISTERED: {event_key} pipeline={pipeline_id}")


def add_local_results_to_pipeline(pipeline_id: str, results: List[Any]):
    """Stores all completed local Celery results and closes the local gate."""
    state = get_pipeline_state(pipeline_id)
    if not state:
        print(f" Cannot add local results. Pipeline missing: {pipeline_id}")
        return False
    existing = state.setdefault("local_results", [])
    if results:
        existing.extend(results)
    state["local_results_ready"] = True
    state["local_results_completed_at"] = timezone.now().isoformat()
    save_pipeline_state(pipeline_id, state)
    print(f"LOCAL RESULTS STORED: pipeline={pipeline_id} count={len(results or [])}")
    return True


def add_github_result_to_pipeline(pipeline_id: str, repository: str, tool: str, result: dict):
    """Stores one GitHub result using the exact repo:tool correlation key."""
    state = get_pipeline_state(pipeline_id)
    if not state:
        print(f" GitHub result arrived for unknown pipeline: {pipeline_id}")
        return False
    event_key = f"{repository}:{tool}"
    expected_list = state.get("expected_github_results", [])
    expected = set(expected_list)

    actual_event_key = event_key
    if expected and event_key not in expected:
        for exp in expected:
            if exp.lower() == event_key.lower():
                actual_event_key = exp
                break
        else:
            print(f" UNEXPECTED GITHUB RESULT IGNORED: {event_key} pipeline={pipeline_id}")
            return False

    received = state.setdefault("github_results", [])
    for existing in received:
        if existing.get("event_key") == actual_event_key:
            print(f" DUPLICATE GITHUB RESULT IGNORED: {actual_event_key}")
            return False
    received.append({
        "event_key": actual_event_key,
        "repository": repository,
        "tool": tool,
        "result": result,
        "received_at": timezone.now().isoformat(),
    })
    save_pipeline_state(pipeline_id, state)
    print(f" GITHUB RESULT STORED: {actual_event_key} pipeline={pipeline_id}")
    return True


def record_github_dispatch_failure(
    pipeline_id: str,
    repository: str,
    error_message: str,
    target_branch: Optional[str] = None,
    tools: Optional[List[str]] = None,
    error_details: Optional[dict] = None,
) -> bool:
    """
    Marks expected GitHub results as failed in Redis when workflow synchronization or dispatch fails.
    Immediately triggers the pipeline follow-up if all other events are satisfied.
    """
    state = get_pipeline_state(pipeline_id)
    if not state:
        print(f" Cannot record dispatch failure. Pipeline missing: {pipeline_id}")
        return False

    expected_events = state.get("expected_github_results", [])
    recorded_any = False
    tool_list = tools or []

    # Find matching event keys in expected_github_results
    matching_events = []
    for event_key in expected_events:
        if ":" in event_key:
            ev_repo, ev_tool = event_key.split(":", 1)
            repo_matches = (
                ev_repo.lower() == repository.lower()
                or repository.lower() in ev_repo.lower()
                or ev_repo.lower() in repository.lower()
            )
            tool_matches = not tool_list or ev_tool in tool_list
            if repo_matches and tool_matches:
                matching_events.append((event_key, ev_repo, ev_tool))

    # If no specific matches were found by repo name, but tool_list matched
    if not matching_events and expected_events:
        for event_key in expected_events:
            if ":" in event_key:
                ev_repo, ev_tool = event_key.split(":", 1)
                if not tool_list or ev_tool in tool_list:
                    matching_events.append((event_key, ev_repo, ev_tool))

    # For each matching event, add a failure result to Redis pipeline state
    for event_key, ev_repo, ev_tool in matching_events:
        failure_result = {
            "type": "github_workflow_dispatch_failure",
            "status": "failed",
            "workflow_conclusion": "dispatch_failed",
            "tool": ev_tool,
            "repo": ev_repo,
            "branch": target_branch,
            "pipeline_id": pipeline_id,
            "error": error_message,
            "details": error_details or {},
            "message": error_message,
        }
        add_github_result_to_pipeline(
            pipeline_id=pipeline_id,
            repository=ev_repo,
            tool=ev_tool,
            result=failure_result,
        )
        recorded_any = True
        print(f" RECORDED GITHUB DISPATCH FAILURE IN REDIS: {event_key} -> {error_message}")

    # If no expected events were matched, record as local result so error is never lost
    if not recorded_any:
        fallback_result = {
            "type": "github_workflow_dispatch_failure",
            "status": "failed",
            "workflow_conclusion": "dispatch_failed",
            "repo": repository,
            "branch": target_branch,
            "pipeline_id": pipeline_id,
            "error": error_message,
            "details": error_details or {},
            "message": error_message,
        }
        add_local_results_to_pipeline(pipeline_id, [fallback_result])
        print(f" RECORDED FALLBACK DISPATCH FAILURE IN LOCAL RESULTS: pipeline={pipeline_id}")

    # Immediately check and trigger follow-up if ready
    follow_up_launched = trigger_pipeline_follow_up_if_ready(pipeline_id)
    print(f" PIPELINE CHECK AFTER DISPATCH FAILURE: pipeline={pipeline_id} follow_up_launched={follow_up_launched}")
    return True


def pipeline_is_ready(pipeline_id: str) -> bool:
    """Returns True only after local work and every expected GitHub event finish."""
    state = get_pipeline_state(pipeline_id)
    if not state:
        return False
    local_ready = bool(state.get("local_results_ready", True))
    expected = set(state.get("expected_github_results", []))
    received = {item.get("event_key") for item in state.get("github_results", [])}
    github_ready = expected.issubset(received)
    ready = local_ready and github_ready
    print(
        f"PIPELINE CHECK: pipeline={pipeline_id} local_ready={local_ready} "
        f"expected_github={len(expected)} received_github={len(received)} ready={ready}"
    )
    return ready


def build_pipeline_follow_up_results(pipeline_id: str):
    """Combines local and GitHub results for agentic_chat_follow_up."""
    state = get_pipeline_state(pipeline_id)
    if not state:
        return []
    combined = list(state.get("local_results", []))
    combined.extend(item.get("result", {}) for item in state.get("github_results", []))
    return combined


def trigger_pipeline_follow_up_if_ready(pipeline_id: str):
    """
    My idempotent Redis-gated follow-up launcher.
    
    This function is my barrier gate for GitHub/hybrid runs. I only fire
    agentic_chat_follow_up when ALL conditions are met:
    1. My local tasks (if any were dispatched) have marked local_results_ready = True.
    2. Every expected GitHub tool webhook has reported its result to Redis.
    
    Whichever component finishes last (my local tasks chord callback or my final
    GitHub webhook) satisfies this gate and fires my follow-up via agentic_chat_follow_up.delay().
    I use a distributed Redis lock (followup_lock) to ensure my follow-up runs exactly once.
    """
    state = get_pipeline_state(pipeline_id)
    if not state:
        print(f"FOLLOW-UP CHECK: pipeline not found {pipeline_id}")
        return False
    if state.get("follow_up_started"):
        print(f"FOLLOW-UP ALREADY STARTED: {pipeline_id}")
        return False
    if not pipeline_is_ready(pipeline_id):
        return False

    lock_key = f"agentic_pipeline:followup_lock:{pipeline_id}"
    if not cache.add(lock_key, "1", timeout=FOLLOW_UP_LOCK_TTL):
        print(f"FOLLOW-UP LOCKED BY ANOTHER WORKER: {pipeline_id}")
        return False

    state = get_pipeline_state(pipeline_id)
    if not state or state.get("follow_up_started") or not pipeline_is_ready(pipeline_id):
        return False

    state["follow_up_started"] = True
    state["follow_up_started_at"] = timezone.now().isoformat()
    save_pipeline_state(pipeline_id, state)
    combined_results = build_pipeline_follow_up_results(pipeline_id)

    print(f"ALL PIPELINE EVENTS COMPLETE: Launching follow-up pipeline={pipeline_id}")
    agentic_chat_follow_up.delay(
        task_results=combined_results,
        provider=state.get("provider", ""),
        model_name=state.get("model_name", ""),
        api_key=state.get("api_key", ""),
        channel_name=state.get("channel_name", ""),
        session_id=state.get("session_id"),
        history_payload=state.get("history_payload", []),
        auditjob_id=state.get("auditjob_id"),
        pipeline_id=pipeline_id,
    )
    return True

@shared_task(
    bind=True,
    autoretry_for= UNIVERSAL_NETWORK_ERRORS,
    retry_kwargs={'max_retries': 3},
    retry_backoff=True,        
    retry_backoff_max=30
)

def process_agentic_chat_turn_task(
    self,
    channel_name,
    user_id,
    username,
    token,
    session_id,
    session_request_id,
    prompt_text,
    repos,
    provider,
    model_name,
    api_key
):
    channel_layer = get_channel_layer()
    auditjob_id = None


    if not prompt_text:
        return

    with transaction.atomic():
        user = User.objects.get(pk=user_id)

        if session_id is None:
            # I create a session only when the first prompt arrives; Django
            # assigns its ID when this row is saved.
            session = ChatSession.objects.create(user=user)
            # plus a chat hitory
            ChatHistory.objects.create(user=user, history=prompt_text, session=session)
        else:
            # I only continue sessions that belong to the user who sent this
            # prompt, so a guessed ID cannot attach another user's history.
            session = ChatSession.objects.get(pk=session_id, user=user)

    if session_id is None:
        # sending Django's generated ID to the browser before doing the longer
        # orchestration work, so later prompts can continue this same session.
        async_to_sync(channel_layer.group_send)(
            channel_name,
            {
                "type": "chat_message",
                "payload": {
                    "type": "session_started",
                    "session_id": session.pk,
                    "session_request_id": session_request_id,
                },
            },
        )

    # Input & Topic Guardrail: block prompt injections, live secrets/PII, abuse,
    # and clearly off-topic requests BEFORE invoking the orchestrator LLM.
    with trace_span("guardrails.input_validation") as input_guardrail_span:
        input_rails_result = check_user_input(prompt_text.strip())
    input_rail_status = str(
        getattr(input_rails_result.status, "value", input_rails_result.status)
    ).casefold()
    input_guardrail_span.set_attribute("guardrails.status", input_rail_status)
    if input_rail_status == "blocked":
        refusal_message = (
            input_rails_result.content
            or "I couldn't process that request safely. Please rephrase without raw secrets or restricted instructions."
        )
        with transaction.atomic():
            # Store a redacted placeholder if the input was blocked so raw secrets
            # or injection payloads are not re-fed into future LLM history.
            ChatMessage.objects.create(
                session=session,
                role="user",
                content="[Blocked by input guardrails]",
            )
            ChatMessage.objects.create(
                session=session,
                role="ai",
                content=refusal_message,
            )
        async_to_sync(channel_layer.group_send)(
            channel_name,
            {
                "type": "chat_message",
                "payload": {
                    "type": "chat",
                    "keep_loading": False,
                    "raw_output": {
                        "ui_layout_route": "CHAT",
                        "chat_response": refusal_message,
                    },
                    "usage": {
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cost": 0,
                    },
                },
            },
        )
        return

    with transaction.atomic():
        # reading this session's history after creating or validating the row.
        past_messages = list(
            session.messages.all()
            .order_by('created_at')[:15]
        )

        past_messages.reverse()

    history_messages = []
    history_payload = []

    for msg in past_messages:
        # Scrub any secrets or injection patterns from retrieved DB chat history
        # before sending conversation context back to the LLM.
        safe_content = sanitize_retrieved_context(msg.content)

        if msg.role == "user":
            history_messages.append(HumanMessage(content=safe_content))

            history_payload.append({
                "role": "user",
                "content": safe_content
            })

        elif msg.role == "ai":

            history_messages.append(
                AIMessage(content=safe_content)
            )

            history_payload.append({
                "role": "ai",
                "content": safe_content
            })


    # PROMPT TEMPLATE
    prompt_template = ChatPromptTemplate.from_messages([
        ("system", system_instruction_text),

        MessagesPlaceholder(
            variable_name="history"
        ),

        ("human", "{input}")
    ])


    # LLM FACTORY
    if provider == "openai":

        llm = ChatOpenAI(
            model=model_name,
            temperature=0,
            api_key=api_key
        )

    else:
        key = settings.GEMINI_API_KEY

        llm = ChatGoogleGenerativeAI(
            model=model_name,
            temperature=0,
            google_api_key=key
        )


    # STRUCTURED OUTPUT
    structured_llm = llm.with_structured_output(
        OrchestratorAction
    )

    chain = prompt_template | structured_llm


    try:
        # track token usage
        with llm_call("orchestrator", provider, model_name) as llm_span:
            with get_openai_callback() as cb:
                result = cast(
                    OrchestratorAction,
                    chain.invoke({
                        "history": history_messages,
                        "input": prompt_text.strip()
                    })
                )

                prompt_tokens = cb.prompt_tokens
                completion_tokens = cb.completion_tokens
                total_cost = cb.total_cost
            record_llm_tokens(
                llm_span,
                provider,
                model_name,
                prompt_tokens,
                completion_tokens,
            )

        with trace_span("guardrails.output_validation") as guardrail_span:
            rails_result = check_orchestrator_action(
                current_request=prompt_text.strip(),
                action_json=result.model_dump_json(),
            )
        rail_status = str(getattr(rails_result.status, "value", rails_result.status)).casefold()
        guardrail_span.set_attribute("guardrails.status", rail_status)
        if rail_status == "blocked":
            result = result.model_copy(
                update={
                    "intents": ["technical_query"],
                    "evict_prior_history": False,
                    "condensed_history_summary": None,
                    "ui_layout_route": "CHAT",
                    "chat_response": (
                        "I couldn't safely start that operation. Please restate the "
                        "request with the exact repository and branch, or the exact "
                        "workspace/repository and environment-key target."
                    ),
                    "workspaces_to_create": [],
                    "workspaces_to_delete": [],
                    "env_keys_to_create": [],
                    "env_keys_to_delete": [],
                    "active_rules": [],
                }
            )

        print("FULL STRUCTURAL DATA RECOVERED:")
        print(result.active_rules)

        print(prompt_tokens,"chim",completion_tokens,"uche",total_cost)
        print(result)



        ui_layout_route = result.ui_layout_route
        chat_response = result.chat_response

        with transaction.atomic():
                # if result.evict_prior_history OVERHAUL
            if result.evict_prior_history:
                session.messages.all().delete()
                ChatMessage.objects.create(
                    session=session,
                    role="user",
                    content=prompt_text
                )

                summary_marker = f"""
                    [ACTIVE SYSTEM CONTEXT BASELINE]:
                    The following infrastructure states were successfully verified and created by you in previous turns:
                    {result.condensed_history_summary}
                """

                ChatMessage.objects.create(
                    session=session,
                    role="ai",
                    content=summary_marker
                )

            else:
                ChatMessage.objects.create(
                    session=session,
                    role="user",
                    content=prompt_text
                )

                ChatMessage.objects.create(
                    session=session,
                    role="ai",
                    content=result.chat_response
                )


        repo_owner = user.username

        print(result.intents,"and",result.active_rules)

        details_cache_key = f"user:repos:{user_id}"

        cached_details = cache.get(details_cache_key)


        # LOAD REPOSITORIES FROM CACHE
        if cached_details is not None:
            cached_repos = cached_details.get("repo_names",{})

            print(f"[CACHE HIT] Celery successfully loaded repositories for key: {cached_repos}")

        else:

            print(
                f"Cache Miss or Invalid Type for key: "
                f"{details_cache_key}. "
                f"Falling back to standard processing."
            )

            repos_url = (
                f"https://api.github.com/users/"
                f"{username}/repos"
            )

            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3+json",
                "User-Agent": "Django-Application-Gateway"
            }


            try:
                github_res = requests.get(
                    repos_url,
                    headers=headers,
                    params={
                        "per_page": 100,
                        "sort": "updated"
                    },
                    timeout=5.0
                )

                print(f"[GITHUB API] External status responded: "f"{github_res.status_code}")

                repositories_data = (
                    github_res.json()
                    if github_res.status_code == 200
                    else []
                )

                github_res_status = github_res.status_code

                print("github repositories_data",repositories_data)
                cleaned_repos = []
                repo_names = []


                for r in repositories_data:
                    if not isinstance(r, dict):
                        continue

                    name = r.get("name")

                    cleaned_repos.append({
                        "id": r.get("id"),
                        "name": name,
                        "full_name": r.get("full_name"),
                        "default_branch": r.get(
                            "default_branch"
                        )
                    })

                    if name:
                        repo_names.append(name)


                if github_res_status == 200:
                    cached_details["repositories"] = cleaned_repos

                    cache.set(
                        details_cache_key,
                        cached_details,
                        timeout=28800
                    )


            except requests.RequestException as e:

                print(f"Error occurred while fetching repositories: {e}")

                async_to_sync(
                    channel_layer.group_send
                )(
                    channel_name,
                    {
                        "type": "chat_message",
                        "payload": {
                            "type": "error",
                            "message": (
                                "[GITHUB API] Error occurred "
                                f"while fetching repositories: {e}"
                            )
                        }
                    }
                )

                return


        pipeline_id = uuid.uuid4().hex
        intent_signatures = []
        cached_repositories = cached_details.get("repositories",[])


        # GITHUB PIPELINE SIGNATURES
        github_pipeline_signatures = []
        github_expected_events = []

        auditjob_id = None
        if result.intents:
            auditjob = AuditJob.objects.create(pipeline_id=pipeline_id, history= prompt_text, user= user)
            auditjob_id = str(auditjob.id)

        if "run_static_analysis" in result.intents:

            installed_github_code = (
                UserProfileModel.objects
                .get(user=user)
                .installation_id
            )


            cached_pairs = [
                (
                    repo.get("name", "").lower(),
                    repo
                )

                for repo in cached_repositories

                if isinstance(repo, dict)
            ]


            for rule in result.active_rules:
                repo_name = (
                    rule.repo_name
                    .lower()
                    .replace(" ", "-")
                    .strip()
                )


                matched_repo = next(
                    (
                        repo

                        for low_name, repo
                        in cached_pairs

                        if repo_name in low_name
                    ),
                    None
                )


                if not matched_repo:
                    continue


                # Keeping GitHub tasks separately from local tasks.
                # Most importantly, NO follow-up callback is attached to them.
                github_pipeline_signatures.append(
                    run_agentic_pipeline.s(

                        channel_name=channel_name,

                        repo_owner=repo_owner,

                        repo_name=repo_name,

                        default_branch=matched_repo.get(
                            "default_branch",
                            "main"
                        ),

                        repo_data=cached_repositories,

                        target_branch=(
                            rule.target_branch
                            or matched_repo.get(
                                "default_branch",
                                "main"
                            )
                        ),

                        installation_id=installed_github_code,

                        user_requested_rules=rule.strategies,

                        # This must eventually reach GitHub's workflow input.
                        pipeline_id=pipeline_id
                    )
                )

                strategies = rule.strategies
                strategy_keys = []
                if isinstance(strategies, dict):
                    strategy_keys = list(strategies.keys())
                elif isinstance(strategies, list):
                    strategy_keys = [
                        item.get("rule_key")
                        for item in strategies
                        if isinstance(item, dict) and item.get("rule_key")
                    ]

                actual_repository = matched_repo.get("name")
                for rule_key in strategy_keys:
                    tool_name = (
                        "odozi_visitors"
                        if rule_key in AST_TOOL_REGISTRY
                        else rule_key
                    )
                    event_key = f"{actual_repository}:{tool_name}"
                    if event_key not in github_expected_events:
                        github_expected_events.append(event_key)


        # LOCAL WORKSPACE TASKS
        if "create_workspace" in result.intents:

            result_dict = result.model_dump()

            serializable_workspaces = (
                result_dict.get(
                    "workspaces_to_create",
                    []
                )
            )

            ui_layout = result_dict.get(
                "ui_layout",
                []
            )

            cached_repositories = (
                cached_details.get(
                    "repositories",
                    []
                )
            )


            intent_signatures.append(

                signature(
                    "agents.tasks.async_handle_workspace_creation_task",

                    args=(
                        serializable_workspaces,
                        channel_name,
                        user_id,
                        cached_repositories,
                        ui_layout
                    )
                )
            )


        # LOCAL WORKSPACE DELETION
        if "delete_workspace" in result.intents:

            result_dict = result.model_dump()

            serializable_workspaces = (
                result_dict.get(
                    "workspaces_to_delete",
                    []
                )
            )

            print(
                "serializable_workspaces",
                serializable_workspaces
            )

            ui_layout = result_dict.get(
                "ui_layout",
                []
            )

            cached_repositories = (
                cached_details.get(
                    "repositories",
                    []
                )
            )


            intent_signatures.append(

                signature(
                    "agents.tasks.async_handle_workspace_deletion_task",

                    args=(
                        serializable_workspaces,
                        channel_name,
                        user_id,
                        cached_repositories,
                        ui_layout
                    )
                )
            )


        # LOCAL ENVIRONMENT CREATION
        if "create_repo_env" in result.intents:

            result_dict = result.model_dump()

            env_key_requests = (
                result_dict.get(
                    "env_keys_to_create",
                    []
                )
            )

            ui_layout = result_dict.get(
                "ui_layout",
                []
            )

            cached_repositories = (
                cached_details.get(
                    "repositories",
                    []
                )
            )


            intent_signatures.append(

                signature(
                    "agents.tasks.async_handle_env_key_creation_task",

                    args=(
                        env_key_requests,
                        channel_name,
                        user_id,
                        ui_layout,
                        cached_repositories
                    )
                )
            )


        # LOCAL ENVIRONMENT DELETION
        if "delete_repo_env" in result.intents:
            result_dict = result.model_dump()
            env_key_requests = (
                result_dict.get(
                    "env_keys_to_delete",
                    []
                )
            )

            ui_layout = result_dict.get(
                "ui_layout",
                []
            )

            cached_repositories = (
                cached_details.get(
                    "repositories",
                    []
                )
            )


            intent_signatures.append(

                signature(
                    "agents.tasks.async_handle_env_key_deletion_task",

                    args=(
                        env_key_requests,
                        channel_name,
                        user_id,
                        ui_layout,
                        cached_repositories
                    )
                )
            )



        # Here I check if I have any executable tasks generated from the LLM.
        # If the user is just having a casual chat or asking an informational question
        # (intents is [] or ['technical_query']), both has_github_pipeline and has_local_tasks
        # will evaluate to False. This safely drops into CASE C below, meaning I do NOT
        # call agentic_chat_follow_up at all—I just broadcast my chat_response directly!
        has_github_pipeline = bool(github_pipeline_signatures)
        has_local_tasks = bool(intent_signatures)

        print("\n" + "=" * 80)
        print(f"   GitHub pipeline : {has_github_pipeline}")
        print(f"   Local tasks     : {has_local_tasks}")
        print(f"   Pipeline ID     : {pipeline_id}")
        print("=" * 80)

        # LOCAL TASKS ONLY (Workspace / Env keys)
        # When I only have local operations to perform, I execute them in parallel
        # via a Celery group and attach agentic_chat_follow_up as my chord callback.
        # Celery will automatically invoke my follow-up as soon as all local tasks finish.
        if has_local_tasks and not has_github_pipeline:
            callback_signature = signature(
                "agents.tasks.agentic_chat_follow_up",
                kwargs={
                    "provider": provider,
                    "model_name": model_name,
                    "api_key": api_key,
                    "channel_name": channel_name,
                    "session_id": session_id,
                    "history_payload": history_payload,
                    "auditjob_id": auditjob_id
                },
            )
            workflow_canvas = group(intent_signatures) | callback_signature
            workflow_canvas.apply_async()
            print("✅ LOCAL-ONLY PIPELINE DISPATCHED WITH CELERY CHORD.")

        # GITHUB PIPELINE EXISTS (Static Analysis)
        # When GitHub CI/CD is involved, I initialize my Redis barrier state machine.
        # Individual tasks do NOT call agentic_chat_follow_up directly. Instead,
        # I wait for all expected GitHub webhooks and local task results to land in Redis.
        # Whichever finishes last will trigger my follow-up via trigger_pipeline_follow_up_if_ready.
        elif has_github_pipeline:
            create_pipeline_state(
                pipeline_id=pipeline_id,
                provider=provider,
                model_name=model_name,
                api_key=api_key,
                channel_name=channel_name,
                session_id=session_id,
                history_payload=history_payload,
                local_results_expected=has_local_tasks,
                auditjob_id=auditjob_id,
            )

            # Register every exact repo:tool event BEFORE dispatching anything.
            for event_key in github_expected_events:
                repository, tool = event_key.split(":", 1)
                register_expected_github_result(
                    pipeline_id=pipeline_id,
                    repository=repository,
                    tool=tool,
                )

            print("\n" + "=" * 80)
            print(" GITHUB PIPELINE STATE STORED")
            print(f"   PIPELINE ID    : {pipeline_id}")
            print(f"   EXPECTED       : {github_expected_events}")
            print(f"   LOCAL TASKS    : {has_local_tasks}")
            print("=" * 80)

            # If I have local tasks running alongside GitHub, I chord them into collect_local_pipeline_results
            if intent_signatures:
                print(" Dispatching local tasks asynchronously...")
                local_canvas = (
                    group(intent_signatures)
                    | signature(
                        "agents.tasks.collect_local_pipeline_results",
                        kwargs={"pipeline_id": pipeline_id},
                    )
                )
                local_canvas.apply_async()

            print(" Dispatching GitHub pipeline tasks asynchronously...")
            group(github_pipeline_signatures).apply_async()


            pipeline_timeout_check.apply_async(
                args=[pipeline_id],
                countdown=PIPELINE_TIMEOUT_SECONDS,
            )

            print(
                "⏳ GitHub pipeline handed off. "
                "Waiting for webhook results before follow-up."
            )

        #  NO EXECUTION TASKS (Casual Chat / Clarifications / Technical Queries)
        # If the user is just chatting or asking a question without ordering an execution,
        # I do NOT schedule or call agentic_chat_follow_up. I simply let this task broadcast
        # my LLM's chat_response directly down the WebSocket channel below.
        else:
            print("ℹ️ No executable intents were generated. Skipping follow-up task.")


        # FRONTEND STATUS MESSAGE
        async_to_sync(channel_layer.group_send)(
            channel_name,
            {
                "type": "chat_message",
                "payload": {
                    "type": "chat",
                    "keep_loading": False,
                    "raw_output": {
                        "ui_layout_route": ui_layout_route,
                        "chat_response": chat_response,
                    },

                    "usage": {
                        "input_tokens": prompt_tokens,
                        "output_tokens": completion_tokens,
                        "cost": total_cost
                    }
                }
            }
        )


    except Exception as e:

        print("=" * 80)
        print("EXCEPTION TYPE:", type(e))
        print("EXCEPTION:", repr(e))
        traceback.print_exc()
        print("=" * 80)

        provider_name = provider.capitalize() if provider else "AI"
        err_str = str(e).lower()
        if "quota" in err_str or "resource_exhausted" in err_str or "rate_limit" in err_str or "429" in err_str:
            user_error_msg = f" The {provider_name} AI model ({model_name}) exceeded its rate limit or daily quota. Please try again later or check your API key."
        elif "timeout" in err_str or "timed out" in err_str or "deadline" in err_str:
            user_error_msg = f" The {provider_name} AI model ({model_name}) timed out and failed to respond. Please try again."
        elif "503" in err_str or "overloaded" in err_str or "unavailable" in err_str:
            user_error_msg = f" The {provider_name} AI service ({model_name}) is temporarily overloaded or unavailable. Please try again shortly."
        elif "authentication" in err_str or "api key" in err_str or "unauthorized" in err_str or "401" in err_str:
            user_error_msg = f" Authentication failed for {provider_name} AI model ({model_name}). Please verify your API key."
        elif "github" in err_str:
            user_error_msg = f" GitHub communication error: {str(e)}"
        else:
            user_error_msg = f" The {provider_name} AI model ({model_name}) failed to respond: {str(e)}"

        try:
            ChatMessage.objects.create(
                session=session,
                role="ai",
                content=user_error_msg
            )
        except Exception as db_err:
            print(f"Failed to persist chat turn LLM error: {db_err}")

        # Broadcast as orchestration_result so chat stream updates
        async_to_sync(
            channel_layer.group_send
        )(
            channel_name,
            {
                "type": "chat_message",
                "payload": {
                    "type": "orchestration_result",
                    "keep_loading": False,
                    "raw_output": {
                        "chat_response": user_error_msg,
                    },
                }
            }
        )

        # Broadcast error event for modal / socket status
        async_to_sync(
            channel_layer.group_send
        )(
            channel_name,
            {
                "type": "chat_message",
                "payload": {
                    "type": "error",
                    "message": user_error_msg
                }
            }
        )



@shared_task
def collect_local_pipeline_results(local_results, pipeline_id):
    """
    My Celery chord callback for local tasks in a hybrid pipeline.
    
    When my local tasks (workspaces, env keys) complete, Celery passes their outputs
    here. I save them into my Redis pipeline state, mark local_results_ready = True,
    and call trigger_pipeline_follow_up_if_ready to check if my GitHub tasks also finished.
    """
    print(f"\n COLLECTING LOCAL RESULTS\npipeline={pipeline_id}")
    add_local_results_to_pipeline(
        pipeline_id=pipeline_id,
        results=local_results or [],
    )
    trigger_pipeline_follow_up_if_ready(pipeline_id)
    return {
        "status": "local_results_recorded",
        "pipeline_id": pipeline_id,
    }


@shared_task
def pipeline_timeout_check(pipeline_id):
    """
    My safety watchdog task.
    
    If GitHub Actions hangs, runners crash, or webhooks get lost, this task wakes up
    after 14 minutes. If my follow-up has not started, I gather all partial results
    received so far and force-trigger agentic_chat_follow_up so my user gets a report.
    """
    state = get_pipeline_state(pipeline_id)
    if not state:
        print(f"⏱️ TIMEOUT CHECK: state already expired {pipeline_id}")
        return
    if state.get("follow_up_started"):
        print(f"⏱️ TIMEOUT CHECK: follow-up already started {pipeline_id}")
        return

    expected = set(state.get("expected_github_results", []))
    received = {item.get("event_key") for item in state.get("github_results", [])}
    missing_github = sorted(expected - received)
    local_incomplete = not state.get("local_results_ready", True)

    if not missing_github and not local_incomplete:
        trigger_pipeline_follow_up_if_ready(pipeline_id)
        return

    lock_key = f"agentic_pipeline:followup_lock:{pipeline_id}"
    if not cache.add(lock_key, "1", timeout=FOLLOW_UP_LOCK_TTL):
        print(f" TIMEOUT: another worker owns follow-up lock {pipeline_id}")
        return

    state = get_pipeline_state(pipeline_id)
    if not state or state.get("follow_up_started"):
        return

    print(
        f"⏱️ GITHUB PIPELINE TIMEOUT\npipeline={pipeline_id}\n"
        f"missing_github={missing_github}\nlocal_incomplete={local_incomplete}"
    )

    state["follow_up_started"] = True
    state["follow_up_started_at"] = timezone.now().isoformat()
    state["timed_out"] = True

    partial_results = build_pipeline_follow_up_results(pipeline_id)
    partial_results.append({
        "status": "timeout",
        "message": "The pipeline did not return all expected results before the safety timeout.",
        "missing_github_results": missing_github,
        "local_results_incomplete": local_incomplete,
    })
    save_pipeline_state(pipeline_id, state)

    agentic_chat_follow_up.delay( #type:ignore
        task_results=partial_results,
        provider=state.get("provider", ""),
        model_name=state.get("model_name", ""),
        api_key=state.get("api_key", ""),
        channel_name=state.get("channel_name", ""),
        session_id=state.get("session_id"),
        history_payload=state.get("history_payload", []),
        auditjob_id=state.get("auditjob_id"),
        pipeline_id=pipeline_id,
    )


@shared_task
def async_handle_workspace_creation_task(workspaces,channel_name, user_id, parent_repo_list, ui_layout):
    """
    Runs in parallel with zero cache lag hooks.
    """
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return

    if not workspaces:
        return
    
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
            channel_name, # Targets the static room name string
            {
                "type": "chat_message",
                "payload": {
                    "type": "orchestration_result",
                    "raw_output": {
                        "ui_layout_route":ui_layout, 
                        "chat_response":"Processing Workspace creation task",
                    }
                }
            }
        )

    # Storing the whole raw repo dict tied to its lowercase matching key
    cached_pairs = [(repo.get('name', '').lower(), repo) for repo in parent_repo_list if isinstance(repo, dict)]

    
    workspace_list = workspaces if isinstance(workspaces, list) else [workspaces]

    if len(workspace_list)>0:
        for ws in workspace_list:
            ws_name = ws.get("new_workspace_name")
            raw_repos = ws.get("repositories", [])
            
            repos_found = []
            repos_not_found = []

            for raw_repo in raw_repos:
                user_input = raw_repo.lower().replace(" ", "-").strip()
                
                # Find the full repository dictionary payload match from Redis cache
                matched_repo_dict = next((repo for low_name, repo in cached_pairs if user_input in low_name), None)
                
                if matched_repo_dict:

                    # Adjust these keys ('repo_id', 'repo_name', etc.) to match my actual serializer fields
                    full_name = matched_repo_dict.get("full_name", "")
                    repo_owner = full_name.split("/")[0] if "/" in full_name else user.username

                    serializer_ready_data = {
                        "repo_id": matched_repo_dict.get("id"),
                        "repo_name": matched_repo_dict.get("name"),
                        "repo_full_name": full_name,
                        "repo_owner": repo_owner
                    }
                    repos_found.append(serializer_ready_data)
                else:
                    repos_not_found.append(raw_repo)
                    error_data["repo_resolution_for_workspace_creation_not_found"] = {
                        "status": "error",
                        "message": f"Repository '{user_input}' not found."
                    }


            if len(repos_found) > 0:
                workspace_and_repo_result = create_workspace_with_repos(user, ws_name, repos_found)
                error_data.update(workspace_and_repo_result)
                return error_data
            else:
                error_data.update({"No_repos_found":f"No repos found for workspace: {ws_name}"})
                
    return "No workspace list"




@shared_task(
    bind=True,
    autoretry_for=(OperationalError,),
    retry_kwargs={'max_retries': 5},
    retry_backoff=True,         
    retry_backoff_max=15        
)
def async_handle_workspace_deletion_task(self, workspaces_to_delete, channel_name, user_id, cached_repositories, ui_layout):
    """
    Executes bulk workspace deletions and unlinking asynchronously.
    Fires status updates back to the browser via WebSockets.
    """
    print("delete_workspace", workspaces_to_delete, "iwee")
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return "User not found"

    if not workspaces_to_delete:
        return "No workspaces provided for deletion"

    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        channel_name,
        {
            "type": "chat_message",
            "payload": {
                "type": "orchestration_result",
                "raw_output": {
                    "ui_layout_route": ui_layout,
                    "chat_response": "Processing Workspace deletion Request",
                },
            }
        }
    )
    workspace_id = None
    workspace_not_found = []
    # Ensure standard list structure handling even if a singular dictionary lands
    deletion_list = workspaces_to_delete if isinstance(workspaces_to_delete, list) else [workspaces_to_delete]
    print(f"daaluuu-{deletion_list}")
    
    deletion_summaries = []
    deletion_error_summaries = []

    if len(deletion_list)>0:
        for ws_task in deletion_list:
            # Support lookups via 'workspace_id' integer keys, falling back to name parameters if required
            # Adjust these parameter keys to match my exact Pydantic schema naming structure!
            workspace_name = ws_task.get("workspace_name")
            print(f"oh chim- {workspace_name}")

            # Fallback tracking resolution step: If the LLM only gave a string name, look it up in the database
            if workspace_name:
                db_workspace = Workspace.objects.filter(name=workspace_name.strip(), owner=user).first()
                if db_workspace:
                    workspace_id = db_workspace.pk
                else:
                    workspace_not_found.append(workspace_name)
                print("gang",db_workspace, "old")


            if not workspace_id:
                print(f" Deletion Skipped: Could not resolve a valid target ID for context: {workspace_name}")
                continue
            print("workspace_id", workspace_id)
            try:

                execution_result = delete_workspace_with_repos(
                    user=user,
                    workspace_id=int(workspace_id)
                )
                if workspace_not_found:
                    execution_result.update({"workspace_not_found":execution_result})
                deletion_summaries.append(execution_result)

            except Exception as deletion_error:
                print(f"🚨 Failed processing deletion thread loop for ID {workspace_id}: {str(deletion_error)}")
                deletion_error_summaries.append(f"Failed processing deletion thread loop for ID {workspace_id}: {str(deletion_error)}")
                continue

        if len(deletion_summaries)>0:       
            return deletion_summaries
        # if error
        if deletion_error_summaries:       
            return deletion_error_summaries
        
    else:
        return "No deletion list for backend"




@shared_task(
    bind=True,
    autoretry_for=(OperationalError,),
    retry_kwargs={'max_retries': 5},
    retry_backoff=True,
    retry_backoff_max=15        # Max wait limit per retry
)
def async_handle_env_key_creation_task(self, env_key_requests, channel_name, user_id, ui_layout, parent_repo_list):
    """
    Asynchronously processes environment key mapping and repository linking.
    Supports polymorphic execution: Workspace-wide scope or Repository-explicit scope.
    """
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return "User context verification failure"


    if not env_key_requests:
        return "No configuration data provided"

    channel_layer = get_channel_layer()
        #  IMMEDIATE BROADCAST: Push the success summary metrics right out to the client browser
    async_to_sync(channel_layer.group_send)(
        channel_name,
        {
            "type": "chat_message",
            "payload": {
                "type": "orchestration_result",
                "raw_output": {
                    "ui_layout_route": ui_layout,
                    "chat_response": "Processing Key creation request",
                },
            }
        }
    )

    key_creation_summaries = []
    key_creation_error_summaries = []
    
    # Ensure list type checking compliance even if a single dict object lands from the LLM
    requests_list = env_key_requests if isinstance(env_key_requests, list) else [env_key_requests]

    # Map the full repository array cache list natively for safe matching bounds
    cached_map = [(repo.get('name', '').lower().strip(), repo) for repo in parent_repo_list if isinstance(repo, dict)]
    print("env_key_requests", requests_list)

    if len(requests_list)>0:
        for req in requests_list:
            #  INITIALIZE VARIABLES INSIDE THE LOOP BODY PER REQUEST CONTEXT
            workspace_name = req.get("workspace_name")
            raw_key_names = req.get("key_names", [])
            raw_target_repos = req.get("repositories", [])
            
            selected_repo_ids = []
            repos_not_found = []
            print("lisa",  raw_target_repos)



            if raw_target_repos:
                for raw_item in raw_target_repos:
                    #  FIX A: Extract the repository name string safely depending on data type
                    if isinstance(raw_item, dict):
                        repo_name_str = raw_item.get("repo_name", "")
                    else:
                        repo_name_str = str(raw_item)

                    user_input = repo_name_str.lower().replace(" ", "-").strip()
                    
                    # Execute the safe tuple-list match wrapper clean
                    matched_repo_dict = next((repo for low_name, repo in cached_map if user_input in low_name), None)
                    print("matched_repo_dict", matched_repo_dict)
                    
                    if matched_repo_dict:
                        matched_id = matched_repo_dict.get("id")
                        if matched_id:
                            selected_repo_ids.append(matched_id)
                    else:
                        #  FIX B: Fallback directly to the incoming layout metadata payload 
                        # if the cache does not have this repository loaded yet
                        if isinstance(raw_item, dict):
                            incoming_id = raw_item.get("repo_id")

                            if incoming_id and incoming_id != 0:
                                selected_repo_ids.append(incoming_id)
                                continue
                        
                        repos_not_found.append(user_input)
                        error_data["repo_resolution_for_key_creation_not_found"] = {
                            "status": "error",
                            "message": f"Repository '{user_input}' not found."
                        }

                # If user targeted specific repos but none could be verified, halt this specific request
                if not selected_repo_ids:
                    print(f" Env Key Warning: Explicit repositories targeted but none verified for: {raw_target_repos}")
                    continue



            try:
                print("qqqqqqqqqqqqqqqq - Target scope verified online.")
                
                # Invoke my business service function natively inside the loop
                service_result = create_repo_env_keys_service(
                    user=user,
                    repositories_data=parent_repo_list, 
                    key_names=raw_key_names,
                    workspace_name=workspace_name,
                    selected_repo_ids=selected_repo_ids  # Passes empty list cleanly if workspace scope is targeted
                )

                key_creation_summaries.append(service_result)

                
            except Exception as service_error:
                key_creation_error_summaries.append(service_error)
                print(f"🚨 Background worker environmental key processing failure: {str(service_error)}")
                continue

        if key_creation_error_summaries:
            error_data.update({
                "status": "error",
                "message": f"Background worker environmental key creation failure: {str(service_error)}."
            })   
            return error_data
        
        if key_creation_summaries:
            error_data.update({"key_creation_summaries":key_creation_summaries })   
            return error_data
    else:
        return "No Request list for backend" 



@shared_task(
    bind=True,
    autoretry_for=(OperationalError,),
    retry_kwargs={'max_retries': 5},
    retry_backoff=True,         
    retry_backoff_max=15        
)
def async_handle_env_key_deletion_task(self, env_key_requests, channel_name, user_id, ui_layout, parent_repo_list):
    """
    Asynchronously processes environment key deletion parameters.
    Fires removal logs directly down the user's secure room WebSocket pipe.
    """
    print("patty1111")
    try:
        print("patty222")
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return "User context verification failure"

    if not env_key_requests:
        print("patty3333", env_key_requests)
        return "No configuration data provided for key deletion"
    
    print("patty")

    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        channel_name,
        {
            "type": "chat_message",
            "payload": {
                "type": "orchestration_result",
                "raw_output": {
                    "ui_layout_route": ui_layout,
                    "chat_response": "Processing Env Key deletion task" ,
                },
            }
        }
    )
    key_deletion_summaries = []
    key_deletion_error_summaries = []


    requests_list = env_key_requests if isinstance(env_key_requests, list) else [env_key_requests]

    # Map the full repository array cache list natively for safe matching bounds
    cached_map = [(repo.get('name', '').lower().strip(), repo) for repo in parent_repo_list if isinstance(repo, dict)]

    if len(requests_list)>0:
        for req in requests_list:
            raw_key_names = req.get("key_names", [])
            raw_target_repos = req.get("repositories", []) or req.get("repo_names", [])
            delete_which= req.get("delete_which", None)
            workspace_name= req.get("workspace_name", None)
            selected_repo_ids = []
            selected_repo_names = set()
            unresolved_repo_names = []

            print("ev-requests_list", requests_list,"rrr")

            # Resolve every requested repository exactly; never apply a partial match.
            for raw_name in raw_target_repos:
                user_input = str(raw_name).lower().replace(" ", "-").strip()
                matched_repositories = [
                    repo for low_name, repo in cached_map if user_input == low_name
                ]
                if len(matched_repositories) == 1:
                    matched_repo_dict = matched_repositories[0]
                    matched_id = matched_repo_dict.get("id")
                    if matched_id:
                        selected_repo_ids.append(matched_id)
                        selected_repo_names.add(matched_repo_dict.get("name"))
                    else:
                        unresolved_repo_names.append(user_input)
                else:
                    unresolved_repo_names.append(user_input)

            if raw_target_repos and unresolved_repo_names:
                key_deletion_summaries.append(
                    {
                        "status": "failed",
                        "message": (
                            "No environment keys were deleted because every requested "
                            "repository could not be matched exactly."
                        ),
                        "unresolved_repositories": sorted(set(unresolved_repo_names)),
                    }
                )
                continue

            if raw_target_repos and len(selected_repo_ids) != len(raw_target_repos):
                key_deletion_summaries.append(
                    {
                        "status": "failed",
                        "message": (
                            "No environment keys were deleted because every requested "
                            "repository could not be verified."
                        ),
                    }
                )
                continue

            print("diamond",workspace_name,"raw_key_names", raw_key_names, "masked", selected_repo_ids)
            if not selected_repo_ids and not raw_key_names and not workspace_name:
                print(f" Env Key Deletion Warning: Missing parameter targets inside request: {req}")
                continue

            try:
                # Execute the core transaction service function natively inside the background task loop
                service_result = delete_repo_env_keys_service(
                    user=user,
                    key_names=raw_key_names,
                    delete_which=delete_which,
                    workspace_name = workspace_name,
                    selected_repo_ids=selected_repo_ids,
                    selected_repo_names= selected_repo_names
                )

                print("service_result", service_result)
                key_deletion_summaries.append(service_result)



            except Exception as service_error:
                key_deletion_error_summaries.append(service_error)
                print(f"🚨 Background worker environmental key deletion failure: {str(service_error)}")
                continue

        if key_deletion_error_summaries:
            error_data.update({
                "status": "error",
                "message": f"Background worker environmental key creation failure: {str(service_error)}."
            })   
            return error_data
        
        if key_deletion_summaries:
            error_data.update({"key_deletion_summaries":key_deletion_summaries })   
            return error_data
    else:
        return "No Request list for backend" 




@shared_task(
    bind=True,
    autoretry_for=UNIVERSAL_NETWORK_ERRORS,
    retry_kwargs={"max_retries": 3},
    retry_backoff=True,
    retry_backoff_max=30,
)
def run_agentic_pipeline(
    self,
    channel_name,
    repo_owner,
    repo_name,
    default_branch,
    repo_data,
    target_branch,
    installation_id,
    user_requested_rules,
    pipeline_id,  
):
    """
    Asynchronous platform dispatcher.

    IMPORTANT:
    This task dispatches the GitHub Actions workflow.
    If dispatch fails (non-existent branch, token error, network error, rejection),
    it records the failure in Redis and triggers follow-up immediately.
    """
    yaml_tools_list = extract_pipeline_tools(user_requested_rules)

    try:
        channel_layer = get_channel_layer()

        async_to_sync(channel_layer.group_send)(
            channel_name,
            {
                "type": "chat_message",
                "payload": {
                    "type": "orchestration_result",
                    "raw_output": {
                        
                        "chat_response": (
                            f"Started processing on github "
                            f"(pipeline {pipeline_id})"
                        ),
                    },
                }
            }
        )

        print("\n" + "=" * 80)
        print(" GITHUB AGENTIC PIPELINE DISPATCHER")
        print(f"PIPELINE ID : {pipeline_id}")
        print(f"REPOSITORY  : {repo_owner}/{repo_name}")
        print(f"TARGET      : {target_branch}")
        print("=" * 80)


        try:
            git_token = get_installation_access_token(
                installation_id
            )
        except Exception as e:
            err_msg = f"Authentication token exchange failure: {str(e)}"
            print(f"CRITICAL: Token generation failed: {str(e)}")
            record_github_dispatch_failure(
                pipeline_id=pipeline_id,
                repository=repo_name,
                error_message=err_msg,
                target_branch=target_branch,
                tools=yaml_tools_list,
                error_details={"error": str(e)},
            )
            return {
                "status": "error",
                "pipeline_id": pipeline_id,
                "message": err_msg
            }

        # ENSURE ORCHESTRATOR YAML EXISTS
        resolved_repo_name = (
            ensure_orchestrator_yaml_is_online(
                repo_owner,
                repo_name,
                target_branch,
                git_token,
                repo_data,
                channel_name
            )
        )

        print("Repository resolution result:",resolved_repo_name)

        if resolved_repo_name.get("status") != "success":
            err_msg = resolved_repo_name.get("message")
            target_repo_for_failure = repo_name
            target_branch_for_failure = target_branch

            if not err_msg and isinstance(resolved_repo_name.get("repo_resolution"), dict):
                repo_res = resolved_repo_name["repo_resolution"]
                err_msg = repo_res.get("message")
                target_repo_for_failure = repo_res.get("repo") or target_repo_for_failure
                target_branch_for_failure = repo_res.get("branch") or target_branch_for_failure
            elif not err_msg and isinstance(resolved_repo_name.get("repo_resolution_not_found"), dict):
                repo_res = resolved_repo_name["repo_resolution_not_found"]
                err_msg = repo_res.get("message")
                target_repo_for_failure = repo_res.get("repo") or target_repo_for_failure

            if not err_msg:
                err_msg = f"Orchestrator YAML validation failed for repository '{repo_name}' on branch '{target_branch}'."

            print(
                f"CRITICAL: Orchestrator YAML validation failed - {err_msg}"
            )

            record_github_dispatch_failure(
                pipeline_id=pipeline_id,
                repository=target_repo_for_failure,
                error_message=err_msg,
                target_branch=target_branch_for_failure,
                tools=yaml_tools_list,
                error_details=resolved_repo_name,
            )

            return {
                **resolved_repo_name,
                "pipeline_id": pipeline_id,
                "error": err_msg
            }

        # BUILD ODOZI VISITOR SCRIPT
        print("")
        print(
            "Building Odozi visitor script:",
            default_branch,
            {
                "default_branch": user_requested_rules
            }
        )

        base_classes_text = inspect.getsource(
            rule_classes
        )

        if 'if __name__ == "__main__":' in base_classes_text:
            base_classes_text = (
                base_classes_text
                .split(
                    'if __name__ == "__main__":'
                )[0]
                .strip()
            )

        visitor_instances_lines = []

        strategies_dict = {}

        if isinstance(
            user_requested_rules,
            dict
        ):
            strategies_dict = (
                user_requested_rules
            )

        elif isinstance(
            user_requested_rules,
            list
        ):
            for item in user_requested_rules:
                if (
                    isinstance(item, dict)
                    and "rule_key" in item
                ):
                    strategies_dict[
                        item["rule_key"]
                    ] = item.get(
                        "params",
                        {}
                    )

        for rule_key, rule_payload in strategies_dict.items():
            if rule_key in AST_TOOL_REGISTRY:
                class_name = (
                    AST_TOOL_REGISTRY[
                        rule_key
                    ].__name__
                )

                payload_data = (
                    rule_payload
                    if isinstance(
                        rule_payload,
                        dict
                    )
                    else {}
                )

                sanitised_payload = dict(
                    payload_data
                )

                sanitised_payload.setdefault(
                    "target",
                    {}
                )

                sanitised_payload.setdefault(
                    "constraints",
                    {}
                )

                line = (
                    f"            "
                    f"{class_name}"
                    f"({json.dumps(sanitised_payload)}),"
                )

                visitor_instances_lines.append(
                    line
                )

        visitors_code_block = "\n".join(
            visitor_instances_lines
        )

        raw_template = f"""
if __name__ == "__main__":
    import os
    import json

    visitors = [
{visitors_code_block}
    ]

    print("VISITORS CREATED:", visitors)

    all_findings = []
    files_scanned = 0

    for root, dirs, files in os.walk("."):

        if (
            "venv" in root
            or ".git" in root
            or "migrations" in root
            or "node_modules" in root
            or "build" in root
            or "dist" in root
        ):
            continue

        for file in files:

            if (
                file.endswith(".py")
                and file != "odozi_runner.py"
            ):
                files_scanned += 1
                full_path = os.path.join(
                    root,
                    file
                )

                print(
                    "ANALYZING:",
                    full_path
                )

                try:

                    with open(
                        full_path,
                        "r",
                        encoding="utf-8"
                    ) as f:

                        code = f.read()


                    tree = ast.parse(
                        code,
                        filename=full_path
                    )


                    for visitor in visitors:

                        try:

                            visitor.findings = []

                            visitor.visit(
                                tree
                            )

                            findings = (
                                visitor.findings
                            )


                            for finding in findings:

                                if isinstance(
                                    finding,
                                    dict
                                ):

                                    finding.setdefault(
                                        "file",
                                        full_path
                                    )


                            print(
                                visitor.__class__.__name__,
                                "found",
                                len(findings),
                                "issues in",
                                full_path
                            )


                            all_findings.extend(
                                findings
                            )


                        except Exception as visitor_error:

                            print(
                                f"ERROR running "
                                f"{{visitor.__class__.__name__}} "
                                f"on {{full_path}}: "
                                f"{{visitor_error}}"
                            )


                except Exception as e:

                    print(
                        f"ERROR processing "
                        f"{{full_path}}: "
                        f"{{e}}"
                    )

    active_rules_list = [v.__class__.__name__ for v in visitors]
    print(
        json.dumps(
            {{
                "tool": "odozi_visitors",
                "files_scanned": files_scanned,
                "checks_run": active_rules_list,
                "findings": all_findings,
                "status": "passed" if len(all_findings) == 0 else "failed",
                "summary": (
                    f"Scanned {{files_scanned}} Python files across {{len(visitors)}} AST checks. Found {{len(all_findings)}} violations."
                    if files_scanned > 0
                    else f"0 Python (.py) files found in repository. All {{len(visitors)}} checks ({{', '.join(active_rules_list)}}) completed with 0 violations."
                )
            }}
        )
    )
"""

        execution_loop_template = (
            textwrap.dedent(
                raw_template
            )
        )

        final_payload_string = (
            base_classes_text.strip()
            + "\n\n"
            + execution_loop_template.strip()
        )

        encoded_script = (
            base64.b64encode(
                final_payload_string.encode()
            ).decode()
        )

        # LOAD REGISTERED ENVIRONMENT KEYS

        repo_merge = (
            f"{repo_owner}/{repo_name}"
        )

        registered_keys = (
            RepoEnvKey.objects
            .filter(
                repo__repo_name=repo_merge
            )
            .values_list(
                "key_name",
                flat=True
            )
        )

        env_keys_payload = (
            json.dumps(
                list(registered_keys)
            )
            if registered_keys
            else "[]"
        )

        #  GITHUB DISPATCH URL
        matched_repo_name = (
            resolved_repo_name.get(
                "repo"
            ) or repo_name
        )

        print(
            f"Resolved GitHub repository: "
            f"{matched_repo_name}"
        )

        url = (
            f"https://api.github.com/repos/"
            f"{repo_owner}/"
            f"{matched_repo_name}/actions/"
            f"workflows/orchestrator.yaml/"
            f"dispatches"
        )

        headers = {
            "Authorization": (
                f"Bearer {git_token}"
            ),
            "Accept": (
                "application/vnd.github+json"
            ),
            "X-GitHub-Api-Version": (
                "2022-11-28"
            ),
            "User-Agent": "Django-Application-Gateway"
        }

        # DISPATCH GITHUB WORKFLOW

        api_payload = {
            "ref": target_branch,
            "inputs": {
                "tools_list": (
                    json.dumps(
                        yaml_tools_list
                    )
                ),
                "custom_script_payload": (
                    encoded_script
                ),
                "env_keys_list": (
                    env_keys_payload
                ),
                "pipeline_id": pipeline_id
            }
        }

        print(
            "\n"
            + "=" * 80
        )
        print(
            "📡 DISPATCHING GITHUB WORKFLOW"
        )
        print(
            f"PIPELINE ID : {pipeline_id}"
        )
        print(
            f"REPOSITORY  : {matched_repo_name}"
        )
        print(
            f"BRANCH      : {target_branch}"
        )
        print(
            f"TOOLS       : {yaml_tools_list}"
        )
        print(
            "=" * 80
        )

        #  Broadcast dispatching state
        async_to_sync(channel_layer.group_send)(
            channel_name,
            {
                "type": "chat_message",
                "payload": {
                    "type": "orchestration_result",
                    "raw_output": {
                        
                        "chat_response": (
                            f"Dispatching workflow to GitHub for repository '{matched_repo_name}' "
                            f"on branch '{target_branch}'..."
                        ),
                    },
                }
            }
        )

        max_dispatch_retries = 3
        dispatch_success = False
        feedback_r = None

        for attempt in range(1, max_dispatch_retries + 1):
            try:
                feedback_r = requests.post(
                    url,
                    json=api_payload,
                    headers=headers,
                    timeout=30
                )
                if feedback_r.status_code == 204:
                    dispatch_success = True
                    break
                elif feedback_r.status_code >= 500:
                    print(f"GitHub server error {feedback_r.status_code} during dispatch (attempt {attempt}/{max_dispatch_retries})")
                    if attempt < max_dispatch_retries:
                        async_to_sync(channel_layer.group_send)(
                            channel_name,
                            {
                                "type": "chat_message",
                                "payload": {
                                    "type": "orchestration_result",
                                    "raw_output": {
                                        
                                        "chat_response": (
                                            f" GitHub is currently down or experiencing server issues (HTTP {feedback_r.status_code}). "
                                            f"Retrying workflow dispatch for '{matched_repo_name}' (attempt {attempt}/{max_dispatch_retries})..."
                                        ),
                                    },
                                }
                            }
                        )
                        time.sleep(2 * attempt)
                    else:
                        break
                else:

                    break
            except requests.RequestException as e:
                print(f"GitHub dispatch network error (attempt {attempt}/{max_dispatch_retries}): {e}")
                if attempt < max_dispatch_retries:
                    async_to_sync(channel_layer.group_send)(
                        channel_name,
                        {
                            "type": "chat_message",
                            "payload": {
                                "type": "orchestration_result",
                                "raw_output": {
                                    
                                    "chat_response": (
                                        f" Network issue connecting to GitHub. "
                                        f"Retrying workflow dispatch for '{matched_repo_name}' (attempt {attempt}/{max_dispatch_retries})..."
                                    ),
                                },
                            }
                        }
                    )
                    time.sleep(2 * attempt)
                else:
                    err_msg = f"GitHub is currently unreachable or experiencing connection issues: {str(e)}"
                    print(
                        f" GITHUB NETWORK ERROR: {e}"
                    )
                    async_to_sync(channel_layer.group_send)(
                        channel_name,
                        {
                            "type": "chat_message",
                            "payload": {
                                "type": "orchestration_result",
                                "raw_output": {
                                    
                                    "chat_response": f" {err_msg}",
                                },
                            }
                        }
                    )
                    record_github_dispatch_failure(
                        pipeline_id=pipeline_id,
                        repository=matched_repo_name or repo_name,
                        error_message=err_msg,
                        target_branch=target_branch,
                        tools=yaml_tools_list,
                        error_details={"error": str(e), "is_github_error": True},
                    )
                    return {
                        "status": "error",
                        "pipeline_id": pipeline_id,
                        "repo": matched_repo_name or "",
                        "message": err_msg
                    }


        if feedback_r is not None and feedback_r.status_code == 204:
            print(
                "🎉 SUCCESS!"
            )
            print(
                "GitHub accepted the workflow dispatch."
            )
            print(
                " IMPORTANT:"
            )
            print(
                "This means ONLY that GitHub accepted the job."
            )
            print(
                "It does NOT mean the analysis has finished."
            )
            print(
                f"Pipeline {pipeline_id} "
                "is now waiting for webhook results."
            )

            #  Broadcast successful dispatch and waiting state
            async_to_sync(channel_layer.group_send)(
                channel_name,
                {
                    "type": "chat_message",
                    "payload": {
                        "type": "orchestration_result",
                        "raw_output": {
                            
                            "chat_response": (
                                "Workflow dispatched to GitHub successfully. "
                                "Waiting for analysis results..."
                            ),
                        },
                    }
                }
            )

            resolved_repo_name.update({
                "status": "success",
                "pipeline_id": pipeline_id,
                "tasks": "Deploy to Github",
                "repo": (
                    matched_repo_name
                    if matched_repo_name
                    else ""
                ),
                "message": (
                    "Repo and branch resolved. "
                    "Pipeline launched on github successfully. "
                    "Waiting for final webhook results."
                )
            })

            return resolved_repo_name


        else:
            status_code = feedback_r.status_code if feedback_r is not None else 0
            status_body = feedback_r.text if feedback_r is not None else "No response from GitHub"
            if isinstance(status_code, int) and status_code >= 500:
                err_msg = (
                    f"GitHub is currently down or experiencing a server outage (HTTP {status_code}) "
                    f"while dispatching the workflow for repository '{matched_repo_name}'. "
                    f"All retry attempts failed. Please try again later."
                )
                is_gh_down = True
            else:
                err_msg = f"GitHub rejected workflow dispatch [{status_code}]: {status_body}"
                is_gh_down = False

            print(
                f" GITHUB ERROR "
                f"[{status_code}]: "
                f"{status_body}"
            )

            async_to_sync(channel_layer.group_send)(
                channel_name,
                {
                    "type": "chat_message",
                    "payload": {
                        "type": "orchestration_result",
                        "raw_output": {
                            
                            "chat_response": f" {err_msg}",
                        },
                    }
                }
            )

            resolved_repo_name.update({
                "status": "validation_error",
                "pipeline_id": pipeline_id,
                "tasks": "Deploy to Github",
                "repo": (
                    matched_repo_name
                    if matched_repo_name
                    else repo_name
                ),
                "message": err_msg,
                "is_github_error": is_gh_down,
            })

            record_github_dispatch_failure(
                pipeline_id=pipeline_id,
                repository=matched_repo_name or repo_name,
                error_message=err_msg,
                target_branch=target_branch,
                tools=yaml_tools_list,
                error_details=resolved_repo_name,
            )

            return resolved_repo_name

    except Exception as exc:
        err_msg = f"Unexpected error during GitHub pipeline dispatch: {str(exc)}"
        print(f" UNEXPECTED ERROR IN run_agentic_pipeline: {exc}")
        traceback.print_exc()
        record_github_dispatch_failure(
            pipeline_id=pipeline_id,
            repository=repo_name,
            error_message=err_msg,
            target_branch=target_branch,
            tools=yaml_tools_list,
            error_details={"error": str(exc)},
        )
        return {
            "status": "error",
            "pipeline_id": pipeline_id,
            "repo": repo_name,
            "message": str(exc),
        }

@shared_task(
    bind=True,
    autoretry_for= UNIVERSAL_NETWORK_ERRORS,
    retry_kwargs={'max_retries': 3},
    retry_backoff=True,
    retry_backoff_max=30
)
def agentic_chat_follow_up(
    self,
    task_results: List[Any] = None,
    provider: str = "",
    model_name: str = "",
    api_key: str = "",
    channel_name: str = "",
    session_id: int = None,
    history_payload: List[Dict[str, str]] = None,
    auditjob_id: Optional[str] = None,
    pipeline_id: Optional[str] = None,
):
    """
    My final synthesis and reporting core.
    
    IMPORTANT: This task is ONLY called when there was an executable intent:
    - In local-only execution: Celery's chord callback triggers me when all local tasks finish.
    - In GitHub/hybrid execution: My Redis barrier gate (trigger_pipeline_follow_up_if_ready)
      triggers me when all local tasks and expected GitHub webhooks arrive.
    - On safety timeout: My watchdog task (pipeline_timeout_check) triggers me after 14 mins.
    
    If the user was just having a casual chat or asking an informational question
    (intents=[] or ['technical_query']), I am NEVER called.
    """
    # LIGHTWEIGHT SYSTEM INSTRUCTION
    short_followup_instruction = """
    You are the Error Resolution Core for Project Odozi, an autonomous agentic CI/CD gateway.

    Your task is to translate backend task results into a clear, concise,
    user-friendly response.

    ### RULES

    1. NEVER expose stack traces, IDs or internal backend implementation.
    2. Summarize successful operations.
    3. Explain failures in plain English:
       - GITHUB ERRORS: If a task failure or error indicates that GitHub is down, unreachable, or experiencing a server outage (such as HTTP 5xx, timeout, or connection issues to GitHub), EXPLICITLY state to the user that GitHub is currently down or experiencing server issues, and that retries were attempted. Do NOT describe it as a generic internal server error.
       - STRICT ORIGIN RULE: ONLY attribute an error to GitHub if the failure genuinely comes from GitHub. Do NOT blame GitHub for user configuration errors, invalid branch names, or local task failures.
       - AI/LLM ERRORS: If the task results indicate an AI or LLM model error (such as quota exceeded, timeout, or model unavailability), clearly explain to the user which AI model failed and why.
       - REPOSITORY ERRORS: If a failure is due to repository settings or user input (e.g. branch not found, permission denied), clearly explain that specific issue.
    4. If clarification is required, politely ask for it.
    
    Format the response using these rules:

    5. Use a ### heading for every major category.
    6. Every operation/result must be a separate bullet.
    7. Start each bullet with the relevant resource/entity in bold.
    8. Put repository names, workspace names, branch names, function names, file names, and technical identifiers in backticks.
    9. Do not combine multiple resources into one bullet.
    10. Do not use introductory phrases such as "Regarding environment keys:".
    11. Keep explanations after the bold resource name.
    12. Use nested bullets for details belonging to a specific result.
    13. Do not put multiple operations in the same paragraph.
    14. ALWAYS keep:
       - active_rules=[]
       - workspaces_to_create=[]
       - workspaces_to_delete=[]
       - env_keys_to_create=[]
       - env_keys_to_delete=[]
    6. ALWAYS set:
       ui_layout_route="FINISHED"
       intents=["technical_query"]
    """

    # Prompt Template
    prompt_template = ChatPromptTemplate.from_messages([
        ("system", short_followup_instruction),
        MessagesPlaceholder(variable_name="history"),
        ("human", "{input}")
    ])

    # LLM Factory
    if provider == "openai":
        llm = ChatOpenAI(
            model=model_name,
            temperature=0,
            api_key=api_key
        )
    else:
        llm = ChatGoogleGenerativeAI(
            model=model_name,
            temperature=0,
            google_api_key=settings.GEMINI_API_KEY
        )

    structured_llm = llm.with_structured_output(OrchestratorAction)
    chain = prompt_template | structured_llm

    # Restore Chat History
    history_messages: List[Any] = []

    if history_payload:
        for item in history_payload[-6:]:
            if item.get("role") == "user":
                history_messages.append(
                    HumanMessage(content=item.get("content", "")[:1000])
                )
            else:
                history_messages.append(
                    AIMessage(content=item.get("content", "")[:1000])
                )

    # Keep logs and large report payloads out of the follow-up prompt.
    compact_results = compact_task_results(task_results)

    # Build backend summary for the LLM
    backend_event_input = f"""
        The following backend tasks have completely finished executing.

        Task Results:

        {compact_results}

        Instructions:

        • Summarize what completed successfully.
        • Explain any failures clearly.
        • Do not expose backend implementation details.
        • If the user needs to clarify something, ask politely.
    """

    print("backend_event_input", backend_event_input)

    try:

        with llm_call("follow_up_summary", provider, model_name) as llm_span:
            with get_openai_callback() as cb:
                result = cast(
                    OrchestratorAction,
                    chain.invoke({
                        "history": history_messages,
                        "input": backend_event_input
                    })
                )
                prompt_tokens = cb.prompt_tokens
                completion_tokens = cb.completion_tokens

            record_llm_tokens(
                llm_span,
                provider,
                model_name,
                prompt_tokens,
                completion_tokens,
            )
            print("📊 Follow-up Result")
            print(result)

        evaluation = {
            "status": "not_run",
            "score": None,
            "passed": None,
            "rationale": "The judge runs only when a task result reports a failure.",
            "issues": [],
        }
        if has_failed_results(task_results):
            judge_prompt = ChatPromptTemplate.from_messages(
                [
                    (
                        "system",
                        "You are a strict quality judge for a CI results summary. "
                        "Compare the report only with the supplied task evidence. "
                        "Check factual accuracy, whether failures are explained, "
                        "whether success is overstated, and whether internal "
                        "secrets or stack traces are exposed. Do not invent facts. "
                        "Score from 1 to 5; pass only when score is at least 4 and "
                        "there are no material factual errors. Keep rationale and "
                        "issues brief.",
                    ),
                    ("human", "{evidence}"),
                ]
            )
            judge_chain = judge_prompt | llm.with_structured_output(FollowUpJudgment)
            try:
                with llm_call(
                    "follow_up_judge", provider, model_name
                ) as judge_span:
                    with get_openai_callback() as judge_callback:
                        judgment = cast(
                            FollowUpJudgment,
                            judge_chain.invoke(
                                {
                                    "evidence": compact_judge_evidence(
                                        task_results,
                                        result.chat_response,
                                    )
                                }
                            ),
                        )
                    record_llm_tokens(
                        judge_span,
                        provider,
                        model_name,
                        judge_callback.prompt_tokens,
                        judge_callback.completion_tokens,
                    )
                evaluation = {
                    "status": "passed" if judgment.passed else "needs_review",
                    **judgment.model_dump(),
                }
            except Exception:
                logger.exception("Follow-up judge failed; keeping generated report.")
                evaluation = {
                    "status": "error",
                    "score": None,
                    "passed": None,
                    "rationale": "The judge call failed; the generated report is unchanged.",
                    "issues": [],
                }

        final_chat_response = add_full_report_link(result.chat_response, pipeline_id)
        final_chat_response += f"\n\n---\n\n{format_quality_note(evaluation)}"

        # Output Safety Rail: ensure the generated follow-up summary does not
        # leak system instructions, raw credentials, or toxic text.
        with trace_span("guardrails.follow_up_output_validation") as out_span:
            out_rails_result = check_assistant_output(final_chat_response)
        out_rail_status = str(
            getattr(out_rails_result.status, "value", out_rails_result.status)
        ).casefold()
        out_span.set_attribute("guardrails.status", out_rail_status)
        if out_rail_status == "blocked":
            safe_fallback = (
                out_rails_result.content
                or "I couldn't share that summary safely because it contained restricted or sensitive content."
            )
            final_chat_response = add_full_report_link(safe_fallback, pipeline_id)
            final_chat_response += f"\n\n---\n\n{format_quality_note(evaluation)}"

        full_report_url = pipeline_report_url(pipeline_id) if pipeline_id else None

        # Save conversation
        with transaction.atomic():

            session = ChatSession.objects.get(pk=session_id)

            ChatMessage.objects.create(
                session=session,
                role="user",
                content=f"[Backend Task Results]: {json.dumps(task_results, default=str)}"
            )

            ChatMessage.objects.create(
                session=session,
                role="ai",
                content=final_chat_response
            )
        if auditjob_id:
            auditjob = AuditJob.objects.filter(id=auditjob_id).first()
            if auditjob:
                auditjob.report = final_chat_response
                auditjob.evaluation = evaluation
                auditjob.save(update_fields=["report", "evaluation"])
        print(f"stunned-{channel_name}")
        async_to_sync(get_channel_layer().group_send)(
            channel_name,
            {
                "type": "chat_message",
                "payload": {
                    "type": "follow_up_result",
                    "keep_loading": False,
                    "raw_output": {
                        "ui_layout_route": result.ui_layout_route,
                        "chat_response": final_chat_response,
                        "task_results": task_results,
                        "evaluation": evaluation,
                        "pipeline_id": pipeline_id,
                        "full_report_url": full_report_url,
                    },
                },
            },
        )

        print("follow-up-done")
        final_result = result.model_dump()
        final_result["chat_response"] = final_chat_response
        final_result["pipeline_id"] = pipeline_id
        final_result["full_report_url"] = full_report_url
        final_result["evaluation"] = evaluation
        return final_result

    except Exception as e:

        print("=" * 80)
        print("FOLLOW-UP FAILED")
        print(e)
        traceback.print_exc()
        print("=" * 80)

        provider_name = provider.capitalize() if provider else "AI"
        err_str = str(e).lower()
        if "quota" in err_str or "resource_exhausted" in err_str or "rate_limit" in err_str or "429" in err_str:
            chat_response = f"### System Alert\n*   **AI Service**: The {provider_name} AI model ({model_name}) exceeded its rate limit or daily quota. Please try again later or check your API key."
        elif "timeout" in err_str or "timed out" in err_str or "deadline" in err_str:
            chat_response = f"### System Alert\n*   **AI Service**: The {provider_name} AI model ({model_name}) timed out and failed to respond. Please try again."
        elif "503" in err_str or "overloaded" in err_str or "unavailable" in err_str:
            chat_response = f"### System Alert\n*   **AI Service**: The {provider_name} AI service ({model_name}) is temporarily overloaded or unavailable. Please try again shortly."
        elif "authentication" in err_str or "api key" in err_str or "unauthorized" in err_str or "401" in err_str:
            chat_response = f"### System Alert\n*   **AI Service**: Authentication failed for {provider_name} AI model ({model_name}). Please verify your API key."
        else:
            chat_response = f"### System Alert\n*   **AI Service**: The {provider_name} AI model ({model_name}) encountered an error and failed to generate a response ({str(e)})."

        chat_response = add_full_report_link(chat_response, pipeline_id)
        full_report_url = pipeline_report_url(pipeline_id) if pipeline_id else None

        if session_id:
            try:
                session = ChatSession.objects.get(pk=session_id)
                ChatMessage.objects.create(
                    session=session,
                    role="user",
                    content=f"[Backend Task Results]: {json.dumps(task_results, default=str)}"
                )
                ChatMessage.objects.create(
                    session=session,
                    role="ai",
                    content=chat_response
                )
            except Exception as db_err:
                print(f"Failed to persist follow-up LLM error to DB: {db_err}")

        if channel_name:
            try:
                async_to_sync(get_channel_layer().group_send)(
                    channel_name,
                    {
                        "type": "chat_message",
                        "payload": {
                            "type": "follow_up_result",
                            "raw_output": {
                                
                                "chat_response": chat_response,
                                "task_results": task_results,
                                "pipeline_id": pipeline_id,
                                "full_report_url": full_report_url,
                            },
                        },
                    },
                )
            except Exception as ch_err:
                print(f"Failed to broadcast follow-up LLM error: {ch_err}")

        return None


def handle_backend_error_followup( self,
    task_results: List[Any],
    error_data: Dict[str, Any],
    provider: str,
    model_name: str,
    api_key: str,
    channel_name: str,
    history_payload: List[Dict[str, str]] = None
    ):
    """
    Separate, lightweight function dedicated solely to error translation.
    """
    short_followup_instruction = """
        You are the Error Resolution Core for Project Odozi, an autonomous agentic CI/CD gateway. 
        Your sole task is to translate backend validation error dictionaries into helpful user feedback.

        ### 🛡️ CRITICAL SECURITY & OUTPUT BOUNDARIES:
        1. NEVER expose raw technical dictionary structures, IDs, or database stack trace strings to the user. Translate anomalies into clear, human-friendly guidance.
        2. ALWAYS keep 'active_rules', 'workspaces_to_delete', 'env_keys_to_create', and 'env_keys_to_delete' completely EMPTY [].
        3. ALWAYS set 'ui_layout_route' to "CHAT" and overwrite your 'intents' list to contain strictly one token: ["technical_query"].

        ### 📂 ERROR CONTEXT HANDLERS:
        - If 'repo_resolution' is present: State that you couldn't match the repository name cleanly. If multiple options are provided in the telemetry metrics, output them as a numbered list and ask the user to clarify which exact one they meant.
        - If 'workspace_resolution' is present: Politely notify the user that no active environment variables could be found associated with that specific workspace container path.

        Review the chat history to understand their intent, summarize what failed gracefully inside 'chat_response', and ask the user for clarification.
    """
     # Normalize the child task outputs into a consistent error list.
        # Child tasks may return dicts, strings, or simple status messages.
    
    def _normalize_child_result(value: Any) -> Dict[str, Any]:
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
            return {"message": value}
        if isinstance(value, (list, tuple)):
            return {"task_result": list(value)}
        return {"task_result": str(value)}

    normalized_child_errors = []
    seen_errors = set()

    for child_result in task_results or []:
        normalized = _normalize_child_result(child_result)
        is_error = (
            normalized.get("status") == "error"
            or normalized.get("error") is not None
            or normalized.get("exception") is not None
            or normalized.get("message") is not None
        )
        if is_error:
            error_key = json.dumps(normalized, sort_keys=True, default=str)
            if error_key not in seen_errors:
                seen_errors.add(error_key)
                normalized_child_errors.append(normalized)

    error_data = error_data or {}
    error_data["child_errors"] = normalized_child_errors
    # Scrub raw credentials or prompt-injection payloads from retrieved system errors
    # before sending error_data into the follow-up LLM.
    safe_error_data = sanitize_retrieved_context(error_data)
    

    session = ChatSession.objects.get(pk=session_id)
    past_messages = list(session.messages.all().order_by('created_at')[:10])
    
    # Assemble messages wrapper list array...
    history_messages = [] 
    # (Populate history_messages with HumanMessage/AIMessage objects from past_messages)

    prompt_template = ChatPromptTemplate.from_messages([
        ("system", short_followup_instruction),
        MessagesPlaceholder(variable_name="history"),
        ("human", "SYSTEM ERROR REPORT: {input}")                                        
    ])

    # Dynamic model vendor factory setup
    if provider == "openai":
        llm = ChatOpenAI(model=model_name, temperature=0, api_key=api_key)
    else:
        llm = ChatGoogleGenerativeAI(model=model_name, temperature=0, google_api_key=settings.GEMINI_API_KEY)

    structured_llm = llm.with_structured_output(OrchestratorAction)
        
    chain = prompt_template | structured_llm

    # Run the error analysis
    with llm_call("error_follow_up", provider, model_name) as llm_span:
        with get_openai_callback() as callback:
            result = chain.invoke({
                "history": history_messages,
                "input": json.dumps(safe_error_data) # Send the sanitized error dictionary here
            })
        record_llm_tokens(
            llm_span,
            provider,
            model_name,
            callback.prompt_tokens,
            callback.completion_tokens,
        )

    # Output Safety Rail on error-explanation text before saving or broadcasting.
    with trace_span("guardrails.error_output_validation") as err_out_span:
        err_rails_result = check_assistant_output(result.chat_response)
    err_rail_status = str(
        getattr(err_rails_result.status, "value", err_rails_result.status)
    ).casefold()
    err_out_span.set_attribute("guardrails.status", err_rail_status)
    safe_error_chat_response = result.chat_response
    if err_rail_status == "blocked":
        safe_error_chat_response = (
            err_rails_result.content
            or "An error occurred while running your request, and the raw details were withheld for safety."
        )

    with transaction.atomic():
        # Save a system note tracking user context alignment
        ChatMessage.objects.create(session=session, role="user", content=f"[System Error Handled: {json.dumps(safe_error_data)}]")
        # Save the friendly question the LLM built
        ChatMessage.objects.create(session=session, role="ai", content=safe_error_chat_response)

    #  Broadcast the message down to the screen over WebSockets
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        channel_name,
        {
            "type": "chat_message",
            "payload": {
                "type": "orchestration_result",
                "raw_output": { "chat_response": safe_error_chat_response}
            }
        }
    )





@shared_task
def process_scan_payload_task(run_id, repository_owner, repo, tool, raw_content_str, save_to_db, repo_findings):
    task_debug_id = uuid.uuid4().hex[:8]
    print(
    f"\n⚡ CELERY START:{tool.upper()}] "
    f"id={task_debug_id} "
    f"tool={tool} "
    f"run={run_id}"
)
    
    try:
        findings = []
        total_issues = 0
        high_severity = 0
        loc = 0
        status = 'passed'


        is_json_format = False
        parsed_json = None
        
        try:
            parsed_json = json.loads(raw_content_str)
            is_json_format = True
        except json.JSONDecodeError:
            is_json_format = False
            print(f" ALERT: {tool.upper()} payload is raw text (Possible infrastructure crash).")

        # THE PAYLOAD IS A CRASH TRACEBACK (Any Tool)
        if save_to_db:
            findings.append(repo_findings)  # Append any existing findings from the error logs processed from the view
        #  or THE PAYLOAD IS CLEAN VALID JSON (Normal Behavior)
        print(f"DEBUG: Parsed JSON content for {tool}: {save_to_db}")  
        if tool == 'bandit':
            totals = parsed_json.get('metrics', {}).get('_totals', {}) if parsed_json else {}
            loc = totals.get('loc', 0)
            high_severity = totals.get('SEVERITY.HIGH', 0)
            
            raw_results = parsed_json.get('results', []) if parsed_json else []
            total_issues = len(raw_results)
            status = 'failed' if high_severity > 0 else 'passed'
            
            for item in raw_results:
                findings.append({
                    'file': item.get('filename'),
                    'line': item.get('line_number'),
                    'name': item.get('test_id'),
                    'message': item.get('issue_text'),
                    'severity': item.get('issue_severity')
                })

        elif tool == 'ruff':
            # Ruff returns a flat list array of issue dicts when running --output-format json
            raw_results = parsed_json if isinstance(parsed_json, list) else []
            total_issues = len(raw_results)
            status = 'failed' if total_issues > 0 else 'passed'
            
            for item in raw_results:
                findings.append({
                    'file': item.get('filename'),
                    'line': item.get('location', {}).get('row'),
                    'name': item.get('code'),
                    'message': item.get('message'),
                    'severity': 'MEDIUM'
                })

        elif tool == 'odozi_visitors':
            raw_findings = parsed_json.get('findings', []) if parsed_json else []
            total_issues = len(raw_findings)
            status = 'failed' if total_issues > 0 else 'passed'
            
            for item in raw_findings:
                findings.append({
                    'file': item.get('file', './backend/task/views.py'),
                    'line': item.get('line'),
                    'name': item.get('name') or item.get('type') or item.get('function'),
                    'message': item.get('message') or f"{item.get('type')}: {item.get('function', '')}",
                    'severity': 'HIGH' if item.get('rule') == 'missing_authentication' or item.get('type') == 'missing_authentication' else 'LOW'
                })

        elif tool == 'pytest':
            print("pytest running")
            summary = parsed_json.get('summary', {}) if parsed_json else {}
            total_issues = summary.get('failed', 0)
            status = 'failed' if total_issues > 0 else 'passed'

        #  OPTIMIZED MULTI-TENANT DB SAVE ENGINE (Single DB Trip)
        workspace = Workspace.objects.get(name = repository_owner)

        repo_result, created = RepositoryScan.objects.update_or_create(
                run_id=run_id,
                tool=tool,
                defaults={
                    'repo': repo,
                    'workspace': workspace,
                    'status': status,
                    'total_issues': len(findings) if tool in ['pytest', 'ruff'] and is_json_format else total_issues,
                    'high_severity_count': high_severity,
                    'lines_of_code': loc,
                    'structured_findings': findings,
                    'raw_payload': parsed_json if is_json_format else {"log": raw_content_str}
                }
            )

            
        # Append chunks strictly for Pytest streams
        # if not created and tool == 'pytest' and not is_json_format:
        #     current_findings = repo_result.structured_findings or []
        #     for item in findings:
        #         if item not in current_findings:
        #             current_findings.append(item)
            
        #     old_log = repo_result.raw_payload.get("log", "") if isinstance(repo_result.raw_payload, dict) else ""
        #     repo_result.structured_findings = current_findings
        #     repo_result.total_issues = len(current_findings)
        #     repo_result.raw_payload = {"log": f"{old_log}\n{raw_content_str}"}
        #     repo_result.save()
        
        print(
            f"✅ CELERY DONE "
            f"id={task_debug_id}"
        )
        print(
            f"📡 WEBSOCKET SEND "
            f"tool={tool} "
            f"run={run_id}"
        )
    
    except Exception as e:
        print(f" CRITICAL GENERAL TASK EXCEPTION: {str(e)}")







@shared_task
def cleanup_and_report(results, path):
    # Runing the transformation code
    clean_report = transform_ci_results(results)
    print(f" [SIMPLIFIED REPORT]:\n{json.dumps(clean_report, indent=2)}")
    shutil.rmtree(path) # FINALLY delete the sandbox

"""Audited stateless strong-model formalization, independent review and checks.

Live model requests are explicit; Lean runs only in isolated containers. Injectable transports/checkers make offline tests ordinary checks.
No chat history, injected repository instructions or source annotations enter
model context. Requests/responses are frozen before conversion and decisions.
"""

from __future__ import annotations

import json
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import asdict
from pathlib import Path

from .runtime import ENVIRONMENT
from .sources import (
    SourceError,
    SourceRecord,
    encoded,
    private_write,
    sha256,
)

MODEL = "gpt-6.1-sol"
STAGE_REASONING = {
    "author": "xhigh",
    "repair": "high",
    "semantic_review": "high",
    "diagnostic_review": "high",
}
REASONING_POLICY = {
    "schema_version": 1,
    "id": "sol-author-xhigh-rest-high-v1",
    "stages": STAGE_REASONING,
}
ENDPOINT = "https://api.openai.com/v1/responses"
MAX_RESPONSE = 8_000_000
PACKAGE_ROOT = Path(__file__).resolve().parent
INSTRUCTIONS = PACKAGE_ROOT / "instructions"
# Hugging Face tokens are hf_ plus 34 alphanumerics. A shorter bound matched
# ordinary Lean hypothesis names (hf_differentiableAt...) and would reject a
# paid response as credential-like output.
SECRET_PATTERN = re.compile(r"\b(?:sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}|hf_[A-Za-z0-9]{30,})")
# Bounded retries only when no request reached the provider (connection refused
# or name resolution failed). Every other transport outcome is ambiguous.
NOT_SENT_RETRY_DELAYS = (5, 20, 60)
COMPILE_FIRST_POLICY = {
    "schema_version": 1,
    "id": "compile-first-bounded-repairs-v2",
    "max_repairs": 2,
    "definition_limit": 32,
    "lookup_max_bytes": 16000,
}
_WORKFLOW_INSTRUCTIONS = {
    "author": """\nFor compile-first-bounded-repairs-v2, use the following definition contract: prefix definitions with exactly `-- datapipelines-definitions-v2\\n`
to supply up to 32 ordinary def/abbrev declarations, optionally noncomputable.
The header ends with an actual newline, not literal backslash+n. Start every
declaration header at column zero; the marked body permits no comments or
string literals.
No structures, inductives, notation, namespaces, tactics or other commands are
allowed. Use the versioned header whenever definitions are nonempty.
Compiler repair feedback includes actual errors and bounded results from the
pinned Mathlib environment. Use only observed symbol names/types; do not invent
an API or treat lookup results as axioms. Return the complete faithful candidate.
Diagnostic repairs must address the actual source hypotheses simultaneously;
unrelated witnesses, tautological tests and unsupported/time-limited checks do
not establish nonvacuity or semantic fidelity. Never weaken the source to compile.
""",
    "semantic_review": "\nAudit the source and exact target independently. No author rationale, proof, compiler feedback or lookup results are supplied.\n",
    "diagnostic_review": "\nCheck that witnesses satisfy the actual simultaneous source hypotheses and that finite tests exercise the frozen definitions and claimed mapping. Preserve unknown, timeout and unsupported outcomes explicitly; never infer a pass from a successful unrelated example.\n",
}


def _workflow_from_request(request):
    metadata = request.get("metadata") or {}
    identity = metadata.get("authoring_workflow_id")
    if identity != COMPILE_FIRST_POLICY["id"] or metadata.get(
        "authoring_workflow_sha256"
    ) != sha256(encoded(COMPILE_FIRST_POLICY)):
        raise AuthoringError("authoring_workflow_changed")
    return COMPILE_FIRST_POLICY


def _instruction_text(stage, filename, workflow_policy=COMPILE_FIRST_POLICY):
    text = (INSTRUCTIONS / filename).read_text()
    if workflow_policy != COMPILE_FIRST_POLICY:
        raise AuthoringError("authoring_workflow_changed")
    text += _WORKFLOW_INSTRUCTIONS["author" if stage == "repair" else stage]
    return text


class AuthoringError(ValueError):
    """Sanitized, stable error code: never include provider body/credentials."""


class InvalidModelOutput(AuthoringError):
    """A fully received, accounted response has unusable structured content."""


def reasoning_policy_sha256(policy):
    return sha256(encoded(policy))


def reasoning_policy_matches(value, expected):
    return (
        isinstance(value, dict) and type(value.get("schema_version")) is int and value == expected
    )


def request_policy_metadata(stage, policy=None, workflow_policy=COMPILE_FIRST_POLICY):
    policy = REASONING_POLICY if policy is None else policy
    if not reasoning_policy_matches(policy, REASONING_POLICY) or stage not in STAGE_REASONING:
        raise AuthoringError("model_stage_policy_changed")
    metadata = {
        "authoring_stage": stage,
        "reasoning_policy_id": policy["id"],
        "reasoning_policy_sha256": reasoning_policy_sha256(policy),
    }
    if workflow_policy != COMPILE_FIRST_POLICY:
        raise AuthoringError("authoring_workflow_changed")
    metadata.update(
        authoring_workflow_id=workflow_policy["id"],
        authoring_workflow_sha256=sha256(encoded(workflow_policy)),
    )
    return metadata


def object_schema(properties: dict) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def candidate_schema() -> dict:
    string = {"type": "string"}
    return object_schema(
        {
            "decision": {"type": "string", "enum": ["candidate", "discard"]},
            "reason": string,
            "definitions": string,
            "statement": string,
            "reference_proof": string,
            "hypothesis_witness": object_schema({"statement": string, "proof": string}),
            "bounded_tests": {
                "type": "array",
                "maxItems": 12,
                "items": object_schema(
                    {"name": string, "proposition": string, "expected": {"type": "boolean"}}
                ),
            },
            "assumptions": {
                "type": "array",
                "items": object_schema({"natural_language": string, "formal_expression": string}),
            },
            "rationale": string,
        }
    )


def review_schema(*, diagnostics=False) -> dict:
    state = {"type": "string", "enum": ["pass", "fail", "uncertain"]}
    string = {"type": "string"}
    fields = {
        "verdict": {"type": "string", "enum": ["accept", "reject", "uncertain"]},
        "exactness": state,
        "assumptions_faithful": state,
        "conclusion_complete": state,
        "wellposed": state,
        "reasons": {"type": "array", "items": string},
        "unresolved_issues": {"type": "array", "items": string},
    }
    if diagnostics:
        diagnostic = object_schema(
            {
                "status": {
                    "type": "string",
                    "enum": ["passed", "not_applicable", "unknown", "unsupported"],
                },
                "reason": string,
            }
        )
        fields.update(
            {
                "nonvacuity": diagnostic,
                "bounded_tests": diagnostic,
                "limitations_resolved": {"type": "boolean"},
            }
        )
    return object_schema(fields)


def validate_shape(value, schema: dict) -> None:
    """Small strict validator for the schema subset used in our own requests."""
    kind = schema.get("type")
    expected = {"object": dict, "array": list, "string": str, "boolean": bool}
    if kind not in expected or type(value) is not expected[kind]:
        raise AuthoringError("invalid_structured_output_shape")
    if "enum" in schema and value not in schema["enum"]:
        raise AuthoringError("invalid_structured_output_enum")
    if kind == "object":
        if set(value) != set(schema["properties"]):
            raise AuthoringError("invalid_structured_output_keys")
        for key, child in schema["properties"].items():
            validate_shape(value[key], child)
    if kind == "array":
        if len(value) > schema.get("maxItems", 100):
            raise AuthoringError("oversize_structured_output_array")
        for item in value:
            validate_shape(item, schema["items"])
    if kind == "string" and ("\x00" in value or len(value.encode()) > 100_000):
        raise AuthoringError("invalid_or_oversize_output_string")


def formal_packet(source: SourceRecord, candidate: dict) -> dict:
    # Explicit allowlist; private author notes/proofs cannot leak accidentally.
    return {
        "source_problem": source.packet(),
        "candidate": {"definitions": candidate["definitions"], "statement": candidate["statement"]},
        "environment": dict(ENVIRONMENT),
    }


def build_request(
    stage: str,
    source: SourceRecord,
    *,
    candidate=None,
    feedback=None,
    checks=None,
    max_output_tokens=24576,
    workflow_policy=COMPILE_FIRST_POLICY,
) -> dict:
    if type(max_output_tokens) is not int or not 1024 <= max_output_tokens <= 65536:
        raise AuthoringError("invalid_output_budget")
    if stage in {"author", "repair"}:
        instruction = "statement_author.md"
        payload = {"source_problem": source.packet(), "environment": dict(ENVIRONMENT)}
        if stage == "repair":
            payload.update({"previous_candidate": candidate, "actual_feedback": feedback})
        schema = candidate_schema()
    elif stage == "semantic_review":
        instruction = "semantic_reviewer.md"
        payload = formal_packet(source, candidate)
        schema = review_schema()
    elif stage == "diagnostic_review":
        instruction = "diagnostic_reviewer.md"
        payload = formal_packet(source, candidate)
        payload["actual_programmatic_checks"] = diagnostic_summary(checks)
        payload["diagnostic_obligations"] = {
            "hypothesis_witness_statement": candidate.get("hypothesis_witness", {}).get(
                "statement", ""
            ),
            "bounded_tests": candidate.get("bounded_tests", []),
        }
        schema = review_schema(diagnostics=True)
    else:
        raise AuthoringError("unknown_model_stage")
    # No caller prompt or history is accepted; model/effort cannot be downgraded.
    return {
        "model": MODEL,
        "reasoning": {"effort": STAGE_REASONING[stage]},
        "store": False,
        "metadata": request_policy_metadata(stage, workflow_policy=workflow_policy),
        "tools": [],
        "max_output_tokens": max_output_tokens,
        "input": [
            {"role": "system", "content": _instruction_text(stage, instruction, workflow_policy)},
            {"role": "user", "content": encoded(payload).decode()},
        ],
        "text": {
            "format": {"type": "json_schema", "name": stage, "schema": schema, "strict": True}
        },
    }


def diagnostic_summary(checks: dict) -> dict:
    """Pass measured diagnostics but remove source programs/proof bodies."""
    if not isinstance(checks, dict):
        raise AuthoringError("invalid_checker_report")

    # Runtime logs may include a proof source; the final reviewer needs outcomes,
    # not the author's solution or stdout containing the supplied source term.
    def clean(value):
        if isinstance(value, dict):
            return {
                key: clean(item)
                for key, item in value.items()
                if key
                not in {
                    "source",
                    "source_code",
                    "proof",
                    "authoring_reuse",
                    "stdout",
                    "stderr",
                    "log",
                    "output",
                    "command",
                    "path",
                    "artifact_dir",
                    "report_path",
                }
                and (key != "reference_proof" or isinstance(item, dict))
            }
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    return clean(checks)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def transport(body: bytes, key: str, timeout: float) -> bytes:
    request = urllib.request.Request(
        ENDPOINT,
        data=body,
        method="POST",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    ca = Path("/etc/ssl/certs/ca-certificates.crt")
    context = ssl.create_default_context(cafile=str(ca) if ca.is_file() else None)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect(), urllib.request.HTTPSHandler(context=context)
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as error:
        raise AuthoringError("provider_http_" + str(error.code)) from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, (ConnectionRefusedError, socket.gaierror)):
            # The connection was never established, so no request was sent.
            raise AuthoringError("provider_connection_unavailable") from None
        raise AuthoringError("provider_transport_error") from None
    except Exception:
        raise AuthoringError("provider_transport_error") from None
    if len(raw) > MAX_RESPONSE:
        raise AuthoringError("oversize_provider_response")
    return raw


def decode(raw: bytes):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise AuthoringError("duplicate_json_key")
            result[key] = value
        return result

    try:
        return json.loads(
            raw,
            object_pairs_hook=pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(AuthoringError("nonfinite_json")),
        )
    except (ValueError, UnicodeError, RecursionError):
        raise AuthoringError("invalid_json") from None


def _request_stage(request):
    """Enforce the exact live stage, effort and stateless context boundary."""
    try:
        stage = request["text"]["format"]["name"]
        workflow_policy = _workflow_from_request(request)
        instruction = {
            "author": "statement_author.md",
            "repair": "statement_author.md",
            "semantic_review": "semantic_reviewer.md",
            "diagnostic_review": "diagnostic_reviewer.md",
        }[stage]
        schema = (
            candidate_schema()
            if stage in {"author", "repair"}
            else review_schema(diagnostics=stage == "diagnostic_review")
        )
        messages = request["input"]
        payload = decode(messages[1]["content"].encode())
        keys = {"source_problem", "environment"}
        keys |= (
            {"previous_candidate", "actual_feedback"}
            if stage == "repair"
            else {"candidate", "actual_programmatic_checks", "diagnostic_obligations"}
            if stage == "diagnostic_review"
            else {"candidate"}
            if stage == "semantic_review"
            else set()
        )
        valid = (
            set(request)
            == {
                "model",
                "reasoning",
                "metadata",
                "store",
                "tools",
                "max_output_tokens",
                "input",
                "text",
            }
            and request["model"] == MODEL
            and request["reasoning"] == {"effort": STAGE_REASONING[stage]}
            and request["metadata"]
            == request_policy_metadata(stage, workflow_policy=workflow_policy)
            and request["tools"] == []
            and request["store"] is False
            and type(request["max_output_tokens"]) is int
            and 1024 <= request["max_output_tokens"] <= 65536
            and request["text"]
            == {"format": {"type": "json_schema", "name": stage, "schema": schema, "strict": True}}
            and request["text"]["format"]["strict"] is True
            and isinstance(messages, list)
            and len(messages) == 2
            and messages[0]
            == {"role": "system", "content": _instruction_text(stage, instruction, workflow_policy)}
            and set(messages[1]) == {"role", "content"}
            and messages[1]["role"] == "user"
            and isinstance(payload, dict)
            and set(payload) == keys
            and payload["environment"] == ENVIRONMENT
        )
        if not valid:
            raise AuthoringError("model_or_stateless_stage_contract_changed")
    except (AttributeError, KeyError, IndexError, TypeError, UnicodeError) as error:
        raise AuthoringError("model_or_stateless_stage_contract_changed") from error
    return stage


def _accounting(response, stage):
    return {
        "requested_model": MODEL,
        "actual_model": response.get("model"),
        "stage": stage,
        "reasoning": STAGE_REASONING[stage],
        "requested_reasoning": STAGE_REASONING[stage],
        "reasoning_policy": {**REASONING_POLICY, "stages": dict(STAGE_REASONING)},
        "reasoning_policy_sha256": reasoning_policy_sha256(REASONING_POLICY),
        "response_id": response.get("id"),
        "usage": response.get("usage"),
        "status": response.get("status"),
        "incomplete_details": response.get("incomplete_details"),
    }


def parse_response(response: dict, request: dict) -> dict:
    _request_stage(request)
    if not isinstance(response, dict) or response.get("status") != "completed":
        raise AuthoringError("provider_response_not_completed")
    if (
        not isinstance(response.get("id"), str)
        or not response["id"]
        or not isinstance(response.get("model"), str)
        or not response["model"]
    ):
        raise AuthoringError("missing_provider_identity")
    if not (response["model"] == MODEL or response["model"].startswith(MODEL + "-")):
        raise AuthoringError("provider_model_mismatch")
    if "reasoning" in response and (
        not isinstance(response["reasoning"], dict)
        or response["reasoning"].get("effort") != request["reasoning"]["effort"]
    ):
        raise AuthoringError("provider_reasoning_effort_mismatch")
    usage = response.get("usage")
    if not isinstance(usage, dict) or not isinstance(usage.get("output_tokens_details"), dict):
        raise AuthoringError("missing_provider_usage")
    counters = [
        usage.get("input_tokens"),
        usage.get("output_tokens"),
        usage.get("total_tokens"),
        usage["output_tokens_details"].get("reasoning_tokens"),
    ]
    if any(type(value) is not int or value < 0 for value in counters):
        raise AuthoringError("invalid_provider_usage")
    if (
        counters[0] + counters[1] != counters[2]
        or counters[3] > counters[1]
        or counters[1] > request["max_output_tokens"]
    ):
        raise AuthoringError("invalid_provider_usage")
    blocks = []
    output = response.get("output")
    if not isinstance(output, list):
        raise AuthoringError("missing_provider_output")
    for item in output:
        if not isinstance(item, dict):
            raise AuthoringError("invalid_provider_output")
        if item.get("type") == "reasoning":
            continue
        if (
            item.get("type") != "message"
            or item.get("role") != "assistant"
            or item.get("status") != "completed"
        ):
            raise AuthoringError("unexpected_provider_output")
        for block in item.get("content", []):
            if block.get("type") != "output_text" or not isinstance(block.get("text"), str):
                raise AuthoringError("provider_refusal_or_invalid_content")
            blocks.append(block["text"])
    if len(blocks) != 1:
        raise AuthoringError("expected_one_structured_output")
    try:
        result = decode(blocks[0].encode())
        validate_shape(result, request["text"]["format"]["schema"])
    except AuthoringError as error:
        raise InvalidModelOutput(str(error)) from None
    return result


def verify_frozen_stage(directory: Path, request: dict) -> dict:
    stage = _request_stage(request)
    if (directory / "reuse.json").exists():
        origin = semantic_review_origin(directory, request)
        result = verify_frozen_stage(origin, request)
        if not approved_review(result):
            raise AuthoringError("reused_semantic_review_not_approved")
        return result
    if (directory / "freeze.json").is_symlink():
        raise AuthoringError("frozen_stage_hash_mismatch")
    freeze = decode((directory / "freeze.json").read_bytes())
    if freeze.get("request_sha256") != sha256(encoded(request)):
        raise AuthoringError("frozen_stage_context_changed")
    files = freeze.get("files")
    if (
        type(freeze.get("schema_version")) is not int
        or freeze.get("schema_version") != 1
        or freeze.get("source_context") != "stateless_explicit_packet_only"
        or freeze.get("context_sha256") != sha256(encoded(request["input"]))
        or not isinstance(files, list)
        or len(files) != 4
        or {entry.get("path") for entry in files if isinstance(entry, dict)}
        != {"request.json", "response.json", "accounting.json", "result.json"}
    ):
        raise AuthoringError("frozen_stage_context_changed")
    for entry in freeze["files"]:
        if (directory / entry["path"]).is_symlink() or sha256(
            (directory / entry["path"]).read_bytes()
        ) != entry["sha256"]:
            raise AuthoringError("frozen_stage_hash_mismatch")
    if encoded(decode((directory / "request.json").read_bytes())) != encoded(request):
        raise AuthoringError("frozen_stage_context_changed")
    result = decode((directory / "result.json").read_bytes())
    response = decode((directory / "response.json").read_bytes())
    if parse_response(response, request) != result or encoded(
        decode((directory / "accounting.json").read_bytes())
    ) != encoded(_accounting(response, stage)):
        raise AuthoringError("frozen_stage_policy_or_accounting_mismatch")
    return result


def semantic_review_origin(directory: Path, request: dict) -> Path:
    """Resolve hash-bound reuse only to a real earlier review in this attempt."""
    if _request_stage(request) != "semantic_review":
        raise AuthoringError("only_blind_semantic_review_can_be_reused")
    marker = decode((directory / "reuse.json").read_bytes())
    if not isinstance(marker, dict) or (directory / "reuse.json").is_symlink():
        raise AuthoringError("semantic_review_reuse_context_changed")
    attempt = directory.parent.parent
    origin_round = marker.get("origin_round")
    if (
        type(marker.get("schema_version")) is not int
        or marker.get("schema_version") != 1
        or set(marker)
        != {
            "schema_version",
            "kind",
            "origin_round",
            "source_sha256",
            "request_sha256",
            "context_sha256",
            "origin_freeze_sha256",
        }
        or marker.get("kind") != "semantic_review_exact_request_reuse_v1"
        or not isinstance(origin_round, str)
        or not re.fullmatch(r"round-[0-9]{2}", origin_round)
        or not re.fullmatch(r"round-[0-9]{2}", directory.parent.name)
        or origin_round >= directory.parent.name
        or directory.name != "semantic_review"
        or marker["source_sha256"] != sha256((attempt / "source.json").read_bytes())
        or marker["request_sha256"] != sha256(encoded(request))
        or marker["context_sha256"] != sha256(encoded(request["input"]))
        or {path.name for path in directory.iterdir()} != {"reuse.json"}
    ):
        raise AuthoringError("semantic_review_reuse_context_changed")
    origin = attempt / origin_round / "semantic_review"
    # Reject aliases, escaping symlinks and chains, even if their bytes match.
    if (
        origin.resolve() != attempt.resolve() / origin_round / "semantic_review"
        or directory.resolve() != attempt.resolve() / directory.parent.name / "semantic_review"
        or (origin / "reuse.json").exists()
        or marker["origin_freeze_sha256"] != sha256((origin / "freeze.json").read_bytes())
    ):
        raise AuthoringError("semantic_review_reuse_origin_changed")
    return origin


def frozen_stage_directory(directory: Path, request: dict) -> Path:
    """Validate evidence and return the actual charged call's stage directory."""
    verify_frozen_stage(directory, request)
    return (
        semantic_review_origin(directory, request)
        if (directory / "reuse.json").exists()
        else directory
    )


class SemanticReviewCache:
    """Only successful blind requests from this source attempt are reusable.

    Original wire/accounting files remain unique. A hit writes a provenance
    marker rather than a second frozen call or duplicated charged usage.
    """

    def __init__(self, attempt: Path):
        self.attempt = attempt
        self.source_sha256 = sha256((attempt / "source.json").read_bytes())
        self.approved = {}

    def review(self, request: dict, directory: Path, **kwargs) -> dict:
        if (
            _request_stage(request) != "semantic_review"
            or directory.parent.parent != self.attempt
            or sha256((self.attempt / "source.json").read_bytes()) != self.source_sha256
        ):
            raise AuthoringError("semantic_review_reuse_context_changed")
        request_hash = sha256(encoded(request))
        previous = self.approved.get(request_hash)
        if previous is None:
            result = call_model(request, directory, **kwargs)
            if approved_review(result):
                self.approved[request_hash] = (
                    directory,
                    sha256((directory / "freeze.json").read_bytes()),
                )
            return result
        origin, freeze_hash = previous
        # Mutation of retained evidence is an error, never a silent fresh call.
        if sha256((origin / "freeze.json").read_bytes()) != freeze_hash:
            raise AuthoringError("semantic_review_reuse_origin_changed")
        result = verify_frozen_stage(origin, request)
        if not approved_review(result):
            raise AuthoringError("reused_semantic_review_not_approved")
        directory.mkdir(mode=0o700)
        private_write(
            directory / "reuse.json",
            encoded(
                {
                    "schema_version": 1,
                    "kind": "semantic_review_exact_request_reuse_v1",
                    "origin_round": origin.parent.name,
                    "source_sha256": self.source_sha256,
                    "request_sha256": request_hash,
                    "context_sha256": sha256(encoded(request["input"])),
                    "origin_freeze_sha256": freeze_hash,
                }
            ),
        )
        return verify_frozen_stage(directory, request)


def _send_once_reached(send, body, key, timeout_seconds, directory, sleep=None):
    """One logical request; retry only attempts that provably sent nothing.

    The retry trace is written beside the frozen stage files (it is not one of
    the four frozen files). Total time stays within twice the stage timeout.
    """
    sleep = time.sleep if sleep is None else sleep
    deadline = time.monotonic() + 2 * timeout_seconds
    retries = []
    for index in range(len(NOT_SENT_RETRY_DELAYS) + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AuthoringError("provider_total_timeout")
        try:
            raw = send(body, key, min(timeout_seconds, remaining))
        except AuthoringError as error:
            delay = NOT_SENT_RETRY_DELAYS[index] if index < len(NOT_SENT_RETRY_DELAYS) else None
            if (
                str(error) != "provider_connection_unavailable"
                or delay is None
                or deadline - time.monotonic() <= delay + 1
            ):
                if retries:
                    private_write(
                        directory / "transport-retries.json",
                        encoded(
                            {
                                "schema_version": 1,
                                "kind": "not_sent_connection_retries",
                                "attempts": retries,
                                "succeeded": False,
                            }
                        ),
                        replace=True,
                    )
                raise
            retries.append(
                {"attempt_index": index, "error_code": str(error), "delay_seconds": delay}
            )
            sleep(delay)
            continue
        if retries:
            private_write(
                directory / "transport-retries.json",
                encoded(
                    {
                        "schema_version": 1,
                        "kind": "not_sent_connection_retries",
                        "attempts": retries,
                        "succeeded": True,
                    }
                ),
                replace=True,
            )
        return raw
    raise AuthoringError("provider_connection_unavailable")


def _provider_response_contains_secret(raw, credential):
    """Scan decoded content, excluding only Responses' opaque reasoning ciphertext.

    Exact loaded credentials are independently checked against all wire bytes.
    Malformed JSON gets no opaque-field exemption.
    """
    if credential.encode() in raw:
        return True
    try:
        response = decode(raw)
    except AuthoringError:
        return bool(SECRET_PATTERN.search(raw.decode(errors="replace")))
    # JSON escapes must not conceal the loaded credential, even in ciphertext.
    if credential in encoded(response).decode():
        return True
    if isinstance(response, dict) and isinstance(response.get("output"), list):
        response = {
            **response,
            "output": [
                {key: value for key, value in item.items() if key != "encrypted_content"}
                if (
                    isinstance(item, dict)
                    and item.get("type") == "reasoning"
                    and isinstance(item.get("encrypted_content"), str)
                )
                else item
                for item in response["output"]
            ],
        }
    return bool(SECRET_PATTERN.search(encoded(response).decode()))


def call_model(
    request: dict,
    directory: Path,
    *,
    send=transport,
    key_loader=None,
    timeout_seconds=1800,
    timings=None,
) -> dict:
    stage = _request_stage(request)
    if (directory / "freeze.json").exists() or (directory / "reuse.json").exists():
        return verify_frozen_stage(directory, request)
    if directory.exists():
        raise AuthoringError("incomplete_stage_requires_new_attempt")
    if key_loader is None:

        def key_loader():
            return os.environ.get("OPENAI_API_KEY", "")

    try:
        key = key_loader()
    except Exception:
        raise AuthoringError("credential_loading_failed") from None
    if not isinstance(key, str) or not key or any(char in key for char in "\r\n"):
        raise AuthoringError("invalid_credential")
    body = encoded(request)
    if key in body.decode() or SECRET_PATTERN.search(body.decode()):
        raise AuthoringError("credential_like_model_context")
    directory.mkdir(parents=True, mode=0o700)
    private_write(directory / "request.json", body)
    started_unix, started = time.time(), time.monotonic()
    outcome = "error"
    try:
        raw = _send_once_reached(send, body, key, timeout_seconds, directory)
        if not isinstance(raw, bytes) or len(raw) > MAX_RESPONSE:
            raise AuthoringError("invalid_provider_wire_data")
        # Preserve exact wire bytes unless secrecy requires redaction and failure.
        if _provider_response_contains_secret(raw, key):
            try:
                safe = encoded(decode(raw)).decode()
            except AuthoringError:
                safe = raw.decode(errors="replace")
            safe = safe.replace(key, "[REDACTED]")
            safe = SECRET_PATTERN.sub("[REDACTED]", safe)
            private_write(directory / "redacted_response.txt", safe.encode())
            raise AuthoringError("credential_like_provider_output")
        private_write(directory / "response.json", raw)
        response = decode(raw)
        if isinstance(response, dict):
            private_write(directory / "accounting.json", encoded(_accounting(response, stage)))
        result = parse_response(response, request)
        private_write(directory / "result.json", encoded(result))
        # Exactly the four frozen stage files; an optional retry trace is not frozen.
        files = [
            {"path": name, "sha256": sha256((directory / name).read_bytes())}
            for name in sorted(("request.json", "response.json", "accounting.json", "result.json"))
        ]
        private_write(
            directory / "freeze.json",
            encoded(
                {
                    "schema_version": 1,
                    "request_sha256": sha256(body),
                    "context_sha256": sha256(encoded(request["input"])),
                    "source_context": "stateless_explicit_packet_only",
                    "files": files,
                }
            ),
        )
        outcome = "ok"
        return result
    except AuthoringError as error:
        outcome = str(error)
        private_write(
            directory / "failure.json", encoded({"status": "error", "error_code": str(error)})
        )
        raise
    except Exception:
        outcome = "local_or_provider_failure"
        private_write(
            directory / "failure.json",
            encoded({"status": "error", "error_code": "local_or_provider_failure"}),
        )
        raise AuthoringError("local_or_provider_failure") from None
    finally:
        if timings is not None:
            timings(
                {
                    "kind": "api",
                    "stage": stage,
                    "directory": str(directory),
                    "started_unix": started_unix,
                    "seconds": time.monotonic() - started,
                    "outcome": outcome,
                }
            )


def approved_review(review: dict, *, diagnostics=False) -> bool:
    if not (
        review.get("verdict") == "accept"
        and not review.get("unresolved_issues")
        and all(
            review.get(key) == "pass"
            for key in ("exactness", "assumptions_faithful", "conclusion_complete", "wellposed")
        )
    ):
        return False
    if diagnostics and (
        not review.get("limitations_resolved")
        or any(
            not review.get(key, {}).get("reason", "").strip()
            for key in ("nonvacuity", "bounded_tests")
        )
    ):
        return False
    return True


def check_status(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("status", "unknown")
    return "unknown"


def checker_failed(checks: dict) -> bool:
    def failed(value):
        if isinstance(value, dict):
            return value.get("status") in {"fail", "failed"} or any(
                failed(item) for item in value.values()
            )
        if isinstance(value, list):
            return any(failed(item) for item in value)
        return False

    return failed(checks)


def statement_passed(checks: dict) -> bool:
    entries = checks.get("checks", {})
    return check_status(entries.get("wellformed", entries.get("statement"))) in {"pass", "passed"}


def programmatic_check(
    candidate: dict, directory: Path, *, reuse=None, runtime=None, phase="full"
) -> dict:
    from .runtime import check_candidate

    kwargs = {"artifact_dir": directory, "reuse": reuse, "runtime": runtime}
    if phase != "full":
        kwargs["phase"] = phase
    return check_candidate(candidate, **kwargs)


def _timed_checker(checker, candidate, directory, timings, reuse=None, runtime=None, phase="full"):
    from .process_resources import ProcessResourceError
    from .runtime import TIMING_SINK

    started_unix, started = time.time(), time.monotonic()
    status = "error"
    token = TIMING_SINK.set(timings)
    try:
        checks = (
            checker(candidate, directory, reuse=reuse, runtime=runtime, phase=phase)
            if checker is programmatic_check
            else checker.compile(candidate, directory)
            if phase == "compile" and hasattr(checker, "compile")
            else checker(candidate, directory)
        )
        status = checks.get("status", "unknown") if isinstance(checks, dict) else "invalid"
        return checks
    except ProcessResourceError:
        # The CPU lease's final resource check can raise after the checker has
        # retained its private report. Keep that report and classify the source
        # as infrastructure failure, never a generic mathematical failure.
        status = "aggregate_resource_error"
        raise AuthoringError("lean_aggregate_resource_error") from None
    finally:
        TIMING_SINK.reset(token)
        if timings is not None:
            timings(
                {
                    "kind": "lean_checks",
                    "directory": str(directory),
                    "started_unix": started_unix,
                    "seconds": time.monotonic() - started,
                    "status": status,
                }
            )


def _compiler_repair_feedback(candidate, checks, directory, checker, runtime):
    """Bound author-only compiler context; retain the complete report on disk."""
    entries = checks.get("checks", {})
    measured = entries.get("wellformed", entries.get("statement", {}))
    raw = encoded(measured)
    errors = (
        measured
        if len(raw) <= 24000
        else {
            "report_prefix": raw[:24000].decode(errors="replace"),
            "truncated": True,
            "full_report_sha256": sha256(raw),
        }
    )
    lookup = None
    if (
        checker is programmatic_check
        and isinstance(measured, dict)
        and isinstance(measured.get("diagnostics"), dict)
    ):
        from .runtime import lookup_candidate_symbols

        lookup = lookup_candidate_symbols(
            candidate, checks, artifact_dir=directory, runtime=runtime
        )
    elif hasattr(checker, "lookup_symbols"):
        lookup = checker.lookup_symbols(candidate, checks, directory)
    if lookup is not None:
        if not isinstance(lookup, dict):
            raise AuthoringError("invalid_mathlib_lookup")
        full = encoded(lookup)
        private_write(directory / "lookup-full.json", full)
        if len(full) > COMPILE_FIRST_POLICY["lookup_max_bytes"]:
            lookup = decode(full)
            lookup.update(truncated=True, full_lookup_sha256=sha256(full))
            if "diagnostics" in lookup:
                lookup["diagnostics"] = {
                    "omitted": True,
                    "sha256": sha256(encoded(lookup["diagnostics"])),
                }
            matches = lookup.get("matches")
            if isinstance(matches, list):
                while matches and len(encoded(lookup)) > COMPILE_FIRST_POLICY["lookup_max_bytes"]:
                    matches.pop()
            if len(encoded(lookup)) > COMPILE_FIRST_POLICY["lookup_max_bytes"]:
                lookup = {
                    "status": "results_retained_privately",
                    "matches": [],
                    "truncated": True,
                    "full_lookup_sha256": sha256(full),
                }
    private_write(directory / "lookup-feedback.json", encoded(lookup))
    return {
        "repair_route": "target_compile",
        "compiler_errors": errors,
        "pinned_mathlib_lookup": lookup,
    }


def process_source(
    source: SourceRecord,
    directory: Path,
    *,
    max_repairs=2,
    send=transport,
    key_loader=None,
    checker=programmatic_check,
    max_output_tokens=24576,
    timeout_seconds=1800,
    expected_runtime_identity=None,
    timings=None,
    checker_runtime=None,
    workflow_policy=COMPILE_FIRST_POLICY,
) -> dict:
    """One source, immutable attempt history; no semantic acceptance on errors.

    The current workflow always gates blind review on target elaboration.
    """
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    existing = sorted(directory.glob("attempt-*"))
    attempt = directory / f"attempt-{len(existing) + 1:04d}"
    attempt.mkdir(mode=0o700)
    private_write(attempt / "source.json", encoded(asdict(source)))
    semantic_reviews = SemanticReviewCache(attempt)
    if checker is programmatic_check:
        from .runtime import CandidateCheckCache

        candidate_checks = CandidateCheckCache(attempt.resolve(), public_context=asdict(source))
    else:
        candidate_checks = None
    candidate = feedback = None
    try:
        if (
            workflow_policy != COMPILE_FIRST_POLICY
            or type(max_repairs) is not int
            or not 0 <= max_repairs <= COMPILE_FIRST_POLICY["max_repairs"]
        ):
            raise AuthoringError("invalid_authoring_workflow_or_repair_budget")
        for index in range(max_repairs + 1):
            round_dir = attempt / f"round-{index:02d}"
            round_dir.mkdir(mode=0o700)
            stage = "author" if index == 0 else "repair"
            request = build_request(
                stage,
                source,
                candidate=candidate,
                feedback=feedback,
                max_output_tokens=max_output_tokens,
                workflow_policy=workflow_policy,
            )
            candidate = call_model(
                request,
                round_dir / stage,
                send=send,
                key_loader=key_loader,
                timeout_seconds=timeout_seconds,
                timings=timings,
            )
            private_write(round_dir / "candidate.json", encoded(candidate))
            if candidate["decision"] == "discard":
                result = {
                    "status": "discarded",
                    "reason": candidate["reason"],
                    "source_key": source.source_key,
                    "attempt": str(attempt),
                }
                break
            if not candidate["statement"].strip():
                raise AuthoringError("empty_candidate_statement")
            compiled = None
            if workflow_policy is not None:
                compiled = _timed_checker(
                    checker,
                    candidate,
                    round_dir / "compile",
                    timings,
                    candidate_checks,
                    checker_runtime,
                    phase="compile",
                )
                if not isinstance(compiled, dict):
                    raise AuthoringError("invalid_checker_report")
                private_write(round_dir / "compile_checks.json", encoded(compiled))
                if (
                    expected_runtime_identity is not None
                    and (compiled.get("environment") is not None or statement_passed(compiled))
                    and compiled.get("environment") != expected_runtime_identity
                ):
                    raise AuthoringError("runtime_identity_changed")
                if compiled.get("infrastructure_error"):
                    raise AuthoringError("lean_infrastructure_error")
                if not statement_passed(compiled):
                    if index == max_repairs:
                        result = {
                            "status": "discarded",
                            "source_key": source.source_key,
                            "reason": "unresolved_target_compilation",
                            "attempt": str(attempt),
                            "round": str(round_dir),
                        }
                    else:
                        feedback = _compiler_repair_feedback(
                            candidate,
                            compiled,
                            round_dir / "mathlib-lookup",
                            checker,
                            checker_runtime,
                        )
                    continue
            # The blind reviewer receives no author rationale/proof/check result.
            review_request = build_request(
                "semantic_review",
                source,
                candidate=candidate,
                max_output_tokens=max_output_tokens,
                workflow_policy=workflow_policy,
            )
            # A new thread inherits this worker thread's CPU slice for Lean.
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="lean-checks") as background:
                # Simple injected test checkers return a full compile report.
                # Production and explicit compile adapters run full checks.
                use_compiled = (
                    compiled is not None
                    and checker is not programmatic_check
                    and not hasattr(checker, "compile")
                )
                pending_checks = (
                    None
                    if use_compiled
                    else background.submit(
                        copy_context().run,
                        _timed_checker,
                        checker,
                        candidate,
                        round_dir / "lean",
                        timings,
                        candidate_checks,
                        checker_runtime,
                    )
                )
                review = semantic_reviews.review(
                    review_request,
                    round_dir / "semantic_review",
                    send=send,
                    key_loader=key_loader,
                    timeout_seconds=timeout_seconds,
                    timings=timings,
                )
                private_write(round_dir / "semantic_review.json", encoded(review))
                checks = compiled if use_compiled else pending_checks.result()
            if not isinstance(checks, dict):
                raise AuthoringError("invalid_checker_report")
            private_write(round_dir / "programmatic_checks.json", encoded(checks))
            if (
                expected_runtime_identity is not None
                and checks.get("environment") != expected_runtime_identity
            ):
                raise AuthoringError("runtime_identity_changed")
            if checks.get("infrastructure_error"):
                raise AuthoringError("lean_infrastructure_error")
            final = None
            if approved_review(review) and statement_passed(checks) and not checker_failed(checks):
                final = call_model(
                    build_request(
                        "diagnostic_review",
                        source,
                        candidate=candidate,
                        checks=checks,
                        max_output_tokens=max_output_tokens,
                        workflow_policy=workflow_policy,
                    ),
                    round_dir / "diagnostic_review",
                    send=send,
                    key_loader=key_loader,
                    timeout_seconds=timeout_seconds,
                    timings=timings,
                )
                private_write(round_dir / "diagnostic_review.json", encoded(final))
            if (
                final
                and approved_review(final, diagnostics=True)
                and diagnostic_review_consistent(candidate, checks, final)
            ):
                result = {
                    "status": "accepted",
                    "source_key": source.source_key,
                    "source_sha256": source.source_sha256,
                    "attempt": str(attempt),
                    "round": str(round_dir),
                    "candidate_sha256": sha256(encoded(candidate)),
                    "semantic_review_sha256": sha256(encoded(review)),
                    "diagnostic_review_sha256": sha256(encoded(final)),
                    "programmatic_checks_sha256": sha256(encoded(checks)),
                }
                break
            # Reuse bookkeeping belongs to private evidence, not the repair
            # model's context. Preserve every actual diagnostic, including logs.
            repair_checks = {
                key: value for key, value in checks.items() if key != "authoring_reuse"
            }
            feedback = {
                "semantic_review": review,
                "programmatic_checks": repair_checks,
                "diagnostic_review": final,
            }
            if workflow_policy is not None:
                feedback["repair_route"] = (
                    "semantic"
                    if not approved_review(review)
                    else "witness_or_test_diagnostics"
                    if checker_failed(checks)
                    or any(
                        check_status(checks.get("checks", {}).get(name)) not in {"pass", "passed"}
                        for name in ("hypothesis_witness", "bounded_tests")
                    )
                    else "diagnostic_review"
                )
            if index == max_repairs:
                result = {
                    "status": "discarded",
                    "source_key": source.source_key,
                    "reason": "unresolved_semantics_or_programmatic_diagnostics",
                    "attempt": str(attempt),
                    "round": str(round_dir),
                }
        private_write(attempt / "decision.json", encoded(result))
        return result
    except InvalidModelOutput as error:
        # No ambiguous transport or unfinished provider work: retain the exact
        # failed response/accounting and reject this source without another call.
        # Never sanitize the model text into a purported successful review.
        result = {
            "status": "discarded",
            "source_key": source.source_key,
            "reason": "invalid_completed_model_output",
            "error_code": str(error),
            "attempt": str(attempt),
        }
        private_write(attempt / "decision.json", encoded(result))
        return result
    except (AuthoringError, SourceError) as error:
        result = {
            "status": "error",
            "source_key": source.source_key,
            "error_code": str(error),
            "attempt": str(attempt),
        }
        private_write(attempt / "decision.json", encoded(result))
        return result
    except Exception:
        result = {
            "status": "error",
            "source_key": source.source_key,
            "error_code": "local_pipeline_failure",
            "attempt": str(attempt),
        }
        private_write(attempt / "decision.json", encoded(result))
        return result


def diagnostic_review_consistent(candidate: dict, checks: dict, review: dict) -> bool:
    """A reviewer may explain limitations but cannot manufacture measured passes."""
    entries = checks.get("checks", {})
    for field, measured_key in (
        ("nonvacuity", "hypothesis_witness"),
        ("bounded_tests", "bounded_tests"),
    ):
        status = review.get(field, {}).get("status")
        measured = check_status(entries.get(measured_key))
        if status == "passed" and measured not in {"pass", "passed"}:
            return False
        if status == "not_applicable":
            supplied = (
                bool(candidate.get("hypothesis_witness", {}).get("statement", "").strip())
                if field == "nonvacuity"
                else bool(candidate.get("bounded_tests"))
            )
            if supplied:
                return False
    return True

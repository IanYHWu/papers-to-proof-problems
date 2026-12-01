import json
from dataclasses import asdict

import pytest

from papers_to_proof_problems.lean.authoring import (
    COMPILE_FIRST_POLICY,
    MODEL,
    REASONING_POLICY,
    STAGE_REASONING,
    AuthoringError,
    build_request,
    call_model,
    diagnostic_review_consistent,
    parse_response,
    process_source,
    request_policy_metadata,
    statement_passed,
)
from papers_to_proof_problems.lean.sources import SourceRecord, encoded


@pytest.fixture
def source():
    return SourceRecord(
        "source-key",
        "17",
        "local",
        "Prove that the square of an even integer is even.",
        "source-hash",
    )


def candidate():
    return {
        "decision": "candidate",
        "reason": "faithful",
        "definitions": "",
        "statement": "∀ n : ℤ, Even n → Even (n ^ 2)",
        "reference_proof": "AUTHOR_PRIVATE_PROOF",
        "rationale": "AUTHOR_PRIVATE_RATIONALE",
        "hypothesis_witness": {"statement": "∃ n : ℤ, Even n", "proof": "AUTHOR_PRIVATE_WITNESS"},
        "bounded_tests": [{"name": "zero", "proposition": "Even (0 : ℤ)", "expected": True}],
        "assumptions": [{"natural_language": "even integer", "formal_expression": "n : ℤ, Even n"}],
    }


def review(*, diagnostics=False):
    result = {
        "verdict": "accept",
        "exactness": "pass",
        "assumptions_faithful": "pass",
        "conclusion_complete": "pass",
        "wellposed": "pass",
        "reasons": ["Faithful."],
        "unresolved_issues": [],
    }
    if diagnostics:
        result.update(
            nonvacuity={"status": "passed", "reason": "Zero witnesses the actual even hypothesis."},
            bounded_tests={"status": "passed", "reason": "The declared case checks zero."},
            limitations_resolved=True,
        )
    return result


def checks():
    return {
        "status": "unknown",
        "checks": {
            "wellformed": {"status": "pass"},
            "hypothesis_witness": {"status": "pass"},
            "bounded_tests": {"status": "pass"},
            "reference_proof": {"status": "unknown"},
            "contradiction_search": {"status": "unsupported"},
        },
    }


def wire(value, request, **overrides):
    result = {
        "id": "resp_offline",
        "model": MODEL,
        "status": "completed",
        "usage": {
            "input_tokens": 9,
            "output_tokens": 13,
            "total_tokens": 22,
            "output_tokens_details": {"reasoning_tokens": 8},
        },
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": json.dumps(value)}],
            }
        ],
    }
    result.update(overrides)
    return encoded(result)


def fake_transport(calls, author=None, *, failing_stage=None):
    def send(body, key, timeout):
        request = json.loads(body)
        stage = request["text"]["format"]["name"]
        calls.append(request)
        if stage == failing_stage:
            raise AuthoringError("provider_http_429")
        value = (
            (author or candidate())
            if stage in {"author", "repair"}
            else review(diagnostics=stage == "diagnostic_review")
        )
        return wire(value, request)

    return send


def test_opaque_reasoning_ciphertext_does_not_trigger_visible_secret_heuristic(source, tmp_path):
    request = build_request("author", source)
    marker = "sk-" + "a" * 30
    response = json.loads(wire(candidate(), request))
    response["output"].insert(0, {"type": "reasoning", "encrypted_content": marker, "summary": []})
    raw = encoded(response)
    directory = tmp_path / "call"
    assert (
        call_model(request, directory, send=lambda *_: raw, key_loader=lambda: "offline-key")
        == candidate()
    )
    assert (directory / "response.json").read_bytes() == raw
    assert (directory / "accounting.json").exists()


@pytest.mark.parametrize(
    "location",
    [
        "visible",
        "reasoning_summary",
        "message_ciphertext",
        "exact_key_ciphertext",
        "escaped_key_ciphertext",
        "malformed",
    ],
)
def test_secret_checks_remain_fail_closed_outside_opaque_heuristic_exemption(
    source, tmp_path, location
):
    request = build_request("author", source)
    marker = "sk-" + "a" * 30
    response = json.loads(wire(candidate(), request))
    if location == "visible":
        response["output"][0]["content"][0]["text"] = json.dumps(
            {**candidate(), "rationale": marker}
        )
    elif location == "reasoning_summary":
        response["output"].insert(
            0, {"type": "reasoning", "encrypted_content": "opaque", "summary": [{"text": marker}]}
        )
    elif location == "message_ciphertext":
        response["output"][0]["encrypted_content"] = marker
    else:
        response["output"].insert(0, {"type": "reasoning", "encrypted_content": "offline-key"})
    raw = b'{"incomplete": "' + marker.encode() if location == "malformed" else encoded(response)
    if location == "escaped_key_ciphertext":
        raw = raw.replace(b"offline-key", b"offline-\\u006bey")
    directory = tmp_path / "call"
    with pytest.raises(AuthoringError, match="credential_like_provider_output"):
        call_model(request, directory, send=lambda *_: raw, key_loader=lambda: "offline-key")
    assert not (directory / "response.json").exists()
    assert not (directory / "accounting.json").exists()
    assert (directory / "failure.json").exists()
    assert marker not in (directory / "redacted_response.txt").read_text()
    assert "offline-key" not in (directory / "redacted_response.txt").read_text()
    assert "offline-\\u006bey" not in (directory / "redacted_response.txt").read_text()


def test_live_stage_efforts_are_explicit_and_stateless(source):
    for stage in ("author", "semantic_review", "diagnostic_review", "repair"):
        request = build_request(stage, source, candidate=candidate(), checks=checks(), feedback={})
        assert request["model"] == MODEL == "gpt-6.1-sol"
        assert request["reasoning"] == {
            "effort": {
                "author": "xhigh",
                "repair": "high",
                "semantic_review": "high",
                "diagnostic_review": "high",
            }[stage]
        }
        assert request["metadata"] == request_policy_metadata(
            stage, workflow_policy=COMPILE_FIRST_POLICY
        )
        assert request["store"] is False and request["tools"] == []
        assert len(request["input"]) == 2
        assert "previous_response_id" not in request
        assert "DO NOT SEND THIS" not in encoded(request).decode()


def test_initial_review_is_blind_to_author_rationale_proof_and_diagnostics(source):
    initial = encoded(
        build_request("semantic_review", source, candidate=candidate(), checks=checks())
    ).decode()
    assert "AUTHOR_PRIVATE" not in initial
    assert "actual_programmatic_checks" not in initial
    final_request = build_request(
        "diagnostic_review", source, candidate=candidate(), checks=checks()
    )
    final = encoded(final_request).decode()
    assert "AUTHOR_PRIVATE" not in final
    payload = json.loads(final_request["input"][1]["content"])
    assert payload["diagnostic_obligations"]["hypothesis_witness_statement"] == "∃ n : ℤ, Even n"
    assert payload["diagnostic_obligations"]["bounded_tests"][0]["proposition"] == "Even (0 : ℤ)"


def test_accounting_missing_or_incomplete_is_error_not_math_rejection(source):
    request = build_request("author", source)
    with pytest.raises(AuthoringError, match="missing_provider_usage"):
        parse_response(json.loads(wire(candidate(), request, usage={})), request)
    with pytest.raises(AuthoringError, match="provider_response_not_completed"):
        parse_response(json.loads(wire(candidate(), request, status="incomplete")), request)


def test_frozen_requests_exact_wire_accounting_and_hash_validation(source, tmp_path):
    calls = []
    request = build_request("author", source)
    directory = tmp_path / "call"
    returned = call_model(
        request, directory, send=fake_transport(calls), key_loader=lambda: "offline-key"
    )
    assert returned == candidate() and len(calls) == 1
    assert (directory / "request.json").read_bytes() == encoded(request)
    accounting = json.loads((directory / "accounting.json").read_text())
    assert accounting["requested_model"] == MODEL and accounting["actual_model"] == MODEL
    assert accounting["usage"]["output_tokens_details"]["reasoning_tokens"] == 8
    assert accounting["stage"] == "author" and accounting["requested_reasoning"] == "xhigh"
    assert accounting["reasoning_policy"] == REASONING_POLICY
    assert (
        call_model(request, directory, send=fake_transport(calls), key_loader=lambda: "offline-key")
        == returned
    )
    assert len(calls) == 1
    (directory / "result.json").write_text("{}")
    with pytest.raises(AuthoringError, match="frozen_stage_hash_mismatch"):
        call_model(request, directory, send=fake_transport(calls), key_loader=lambda: "offline-key")


def test_compile_failure_repairs_before_spending_blind_review(source, tmp_path):
    calls, rounds = [], []

    def checker(value, path):
        rounds.append(path)
        measured = checks()
        if len(rounds) == 1:
            measured["checks"]["wellformed"] = {
                "status": "fail",
                "reason": "actual syntax diagnostic",
            }
        return measured

    result = process_source(
        source,
        tmp_path / "problem",
        max_repairs=1,
        send=fake_transport(calls),
        key_loader=lambda: "offline-key",
        checker=checker,
        workflow_policy=COMPILE_FIRST_POLICY,
    )
    assert result["status"] == "accepted"
    stages = [request["text"]["format"]["name"] for request in calls]
    assert stages == ["author", "repair", "semantic_review", "diagnostic_review"]
    for request in calls:
        if request["text"]["format"]["name"] == "semantic_review":
            assert "actual syntax diagnostic" not in encoded(request).decode()


def test_compile_repair_lookup_is_bounded_and_only_repair_author_receives_it(source, tmp_path):
    from papers_to_proof_problems.lean import authoring as a

    calls = []

    class Checker:
        count = 0

        def compile(self, value, path):
            self.count += 1
            report = checks()
            if self.count == 1:
                report["checks"]["wellformed"] = {
                    "status": "fail",
                    "diagnostics": {
                        "log": "unknown identifier 'Mathlib.exactObservedSymbol'",
                        "returncode": 1,
                    },
                }
            return report

        def lookup_symbols(self, value, report, path):
            assert report["checks"]["wellformed"]["status"] == "fail"
            return {
                "status": "available",
                "matches": [
                    {
                        "query": "Mathlib.exactObservedSymbol",
                        "name": "Mathlib.actual_symbol",
                        "type": "x" * 512,
                    }
                    for _ in range(128)
                ],
            }

        def __call__(self, value, path):
            return checks()

    result = process_source(
        source,
        tmp_path / "problem",
        checker=Checker(),
        send=fake_transport(calls),
        key_loader=lambda: "offline-key",
        workflow_policy=a.COMPILE_FIRST_POLICY,
    )
    assert result["status"] == "accepted"
    assert [r["text"]["format"]["name"] for r in calls] == [
        "author",
        "repair",
        "semantic_review",
        "diagnostic_review",
    ]
    feedback = json.loads(calls[1]["input"][1]["content"])["actual_feedback"]
    assert feedback["repair_route"] == "target_compile"
    assert "unknown identifier" in json.dumps(feedback["compiler_errors"])
    lookup = feedback["pinned_mathlib_lookup"]
    assert (
        lookup["truncated"] and len(encoded(lookup)) <= a.COMPILE_FIRST_POLICY["lookup_max_bytes"]
    )
    assert lookup["matches"] and all(
        r["name"] == "Mathlib.actual_symbol" for r in lookup["matches"]
    )
    blind = json.loads(calls[2]["input"][1]["content"])
    assert set(blind) == {"source_problem", "candidate", "environment"}
    assert set(blind["candidate"]) == {"definitions", "statement"}
    assert "exactObservedSymbol" not in encoded(blind).decode()
    round0 = tmp_path / "problem/attempt-0001/round-00"
    assert not (round0 / "semantic_review").exists()
    assert (round0 / "compile_checks.json").exists() and (
        round0 / "mathlib-lookup/lookup-full.json"
    ).exists()


def test_compile_failures_exhaust_one_shared_two_repair_budget_without_review(source, tmp_path):
    from papers_to_proof_problems.lean.authoring import COMPILE_FIRST_POLICY

    calls = []

    def fail(value, path):
        report = checks()
        report["checks"]["wellformed"] = {"status": "fail", "reason": "actual compiler failure"}
        return report

    result = process_source(
        source,
        tmp_path / "problem",
        checker=fail,
        send=fake_transport(calls),
        key_loader=lambda: "offline-key",
        workflow_policy=COMPILE_FIRST_POLICY,
    )
    assert result["status"] == "discarded" and result["reason"] == "unresolved_target_compilation"
    assert [r["text"]["format"]["name"] for r in calls] == ["author", "repair", "repair"]
    assert len(list((tmp_path / "problem/attempt-0001").glob("round-*/compile_checks.json"))) == 3


def test_witness_failure_routes_to_diagnostics_without_contaminating_blind_review(source, tmp_path):
    from papers_to_proof_problems.lean.authoring import COMPILE_FIRST_POLICY

    calls = []

    class Checker:
        count = 0

        def compile(self, value, path):
            return checks()

        def __call__(self, value, path):
            self.count += 1
            report = checks()
            if self.count == 1:
                report["checks"]["hypothesis_witness"] = {
                    "status": "fail",
                    "log": "actual simultaneous witness failed",
                }
            return report

    result = process_source(
        source,
        tmp_path / "problem",
        checker=Checker(),
        send=fake_transport(calls),
        key_loader=lambda: "offline-key",
        workflow_policy=COMPILE_FIRST_POLICY,
    )
    assert result["status"] == "accepted"
    repair = next(r for r in calls if r["text"]["format"]["name"] == "repair")
    feedback = json.loads(repair["input"][1]["content"])["actual_feedback"]
    assert feedback["repair_route"] == "witness_or_test_diagnostics"
    assert (
        feedback["programmatic_checks"]["checks"]["hypothesis_witness"]["log"]
        == "actual simultaneous witness failed"
    )
    blind = [r for r in calls if r["text"]["format"]["name"] == "semantic_review"]
    assert len(blind) == 1 and "simultaneous witness failed" not in encoded(blind).decode()


def test_compiled_changed_target_gets_fresh_blind_review(source, tmp_path):
    calls = []

    class Checker:
        count = 0

        def compile(self, value, path):
            return checks()

        def __call__(self, value, path):
            self.count += 1
            report = checks()
            if self.count == 1:
                report["checks"]["bounded_tests"] = {"status": "fail"}
            return report

    base = fake_transport(calls)

    def send(body, key, timeout):
        request = json.loads(body)
        if request["text"]["format"]["name"] == "repair":
            calls.append(request)
            changed = candidate()
            changed["statement"] = "∀ n : ℤ, Even n → Even (n * n)"
            return wire(changed, request)
        return base(body, key, timeout)

    result = process_source(
        source,
        tmp_path / "problem",
        checker=Checker(),
        workflow_policy=COMPILE_FIRST_POLICY,
        send=send,
        key_loader=lambda: "offline-key",
    )
    assert result["status"] == "accepted"
    blind = [
        json.loads(r["input"][1]["content"])
        for r in calls
        if r["text"]["format"]["name"] == "semantic_review"
    ]
    assert (
        len(blind) == 2 and blind[0]["candidate"]["statement"] != blind[1]["candidate"]["statement"]
    )


@pytest.mark.parametrize("field", ["hypothesis_witness", "bounded_tests"])
@pytest.mark.parametrize("status", ["unknown", "unsupported", "timeout"])
def test_compile_success_cannot_turn_unmeasured_diagnostics_into_passes(
    source, tmp_path, field, status
):
    calls = []

    def checker(value, path):
        report = checks()
        report["checks"][field] = {"status": status, "reason": "retained actual limitation"}
        return report

    result = process_source(
        source,
        tmp_path / "problem",
        checker=checker,
        max_repairs=0,
        workflow_policy=COMPILE_FIRST_POLICY,
        send=fake_transport(calls),
        key_loader=lambda: "offline-key",
    )
    assert result["status"] == "discarded"
    report = json.loads(
        (tmp_path / "problem/attempt-0001/round-00/programmatic_checks.json").read_text()
    )
    assert report["checks"][field]["status"] == status
    assert [r["text"]["format"]["name"] for r in calls] == [
        "author",
        "semantic_review",
        "diagnostic_review",
    ]


def test_uncertain_semantics_and_failed_diagnostics_cannot_be_accepted(source, tmp_path):
    calls = []

    def send(body, key, timeout):
        request = json.loads(body)
        stage = request["text"]["format"]["name"]
        calls.append(stage)
        value = candidate() if stage == "author" else review()
        if stage != "author":
            value["verdict"] = "uncertain"
            value["unresolved_issues"] = ["domain ambiguous"]
        return wire(value, request)

    result = process_source(
        source,
        tmp_path / "problem",
        max_repairs=0,
        send=send,
        key_loader=lambda: "offline-key",
        checker=lambda *_: checks(),
    )
    assert result["status"] == "discarded"
    assert calls == ["author", "semantic_review"]
    measured = checks()
    measured["checks"]["hypothesis_witness"]["status"] = "unknown"
    assert not diagnostic_review_consistent(candidate(), measured, review(diagnostics=True))
    assert not statement_passed({"checks": {}})


def test_provider_failure_remains_error_with_private_audit(source, tmp_path):
    result = process_source(
        source,
        tmp_path / "problem",
        max_repairs=0,
        send=fake_transport([], failing_stage="author"),
        key_loader=lambda: "offline-key",
        checker=lambda *_: checks(),
    )
    assert result["status"] == "error" and result["error_code"] == "provider_http_429"
    assert not (
        tmp_path / "problem" / "attempt-0001" / "round-00" / "author" / "freeze.json"
    ).exists()
    assert (tmp_path / "problem" / "attempt-0001" / "round-00" / "author" / "failure.json").exists()


@pytest.mark.parametrize("bad_stage", ["author", "semantic_review", "diagnostic_review"])
def test_completed_nul_output_discards_only_this_source_without_retry(source, tmp_path, bad_stage):
    calls = []
    responses = {}

    def send(body, key, timeout):
        request = json.loads(body)
        stage = request["text"]["format"]["name"]
        calls.append(stage)
        value = (
            candidate() if stage == "author" else review(diagnostics=stage == "diagnostic_review")
        )
        if stage == bad_stage:
            if stage == "author":
                value["rationale"] = "Invalid\x00explanation"
            else:
                value["reasons"] = ["Invalid\x00explanation"]
        responses[stage] = wire(value, request)
        return responses[stage]

    result = process_source(
        source,
        tmp_path / "problem",
        max_repairs=2,
        send=send,
        key_loader=lambda: "offline-key",
        checker=lambda *_: checks(),
    )
    assert result["status"] == "discarded"
    assert result["reason"] == "invalid_completed_model_output"
    assert result["error_code"] == "invalid_or_oversize_output_string"
    assert calls.count(bad_stage) == 1 and "repair" not in calls
    stage = tmp_path / "problem/attempt-0001/round-00" / bad_stage
    assert (stage / "response.json").read_bytes() == responses[bad_stage]
    assert (stage / "accounting.json").exists() and (stage / "failure.json").exists()
    assert not (stage / "freeze.json").exists()


def test_author_discard_preserves_original_source_and_never_reviews(source, tmp_path):
    discarded = candidate()
    discarded.update(decision="discard", reason="Uncertain interpretation")
    calls = []
    result = process_source(
        source,
        tmp_path / "problem",
        send=fake_transport(calls, author=discarded),
        key_loader=lambda: "offline-key",
        checker=lambda *_: pytest.fail("must not check discarded source"),
    )
    assert result["status"] == "discarded" and len(calls) == 1
    raw_source = json.loads((tmp_path / "problem" / "attempt-0001" / "source.json").read_text())
    assert raw_source == asdict(source)


def test_diagnostic_review_strips_nested_lean_logs_and_keeps_obligations(source):
    measured = checks()
    measured["checks"]["reference_proof"]["diagnostics"] = {
        "log": "PRIVATE_REFERENCE_PROOF_FRAGMENT_SENTINEL",
        "returncode": 1,
    }
    measured["checks"]["hypothesis_witness"]["diagnostics"] = {
        "log": "PRIVATE_WITNESS_PROOF_FRAGMENT_SENTINEL",
        "returncode": 0,
    }
    measured["checks"]["bounded_tests"]["tests"] = [
        {"status": "pass", "diagnostics": {"log": "PRIVATE_NESTED_TEST_PROOF_SENTINEL"}}
    ]
    request = build_request("diagnostic_review", source, candidate=candidate(), checks=measured)
    payload = json.loads(request["input"][1]["content"])
    serialized = encoded(request).decode()
    assert "PRIVATE_REFERENCE_PROOF_FRAGMENT_SENTINEL" not in serialized
    assert "PRIVATE_WITNESS_PROOF_FRAGMENT_SENTINEL" not in serialized
    assert "PRIVATE_NESTED_TEST_PROOF_SENTINEL" not in serialized
    assert payload["actual_programmatic_checks"]["checks"]["reference_proof"] == {
        "status": "unknown",
        "diagnostics": {"returncode": 1},
    }
    assert payload["diagnostic_obligations"]["hypothesis_witness_statement"] == "∃ n : ℤ, Even n"
    assert payload["diagnostic_obligations"]["bounded_tests"][0]["proposition"] == "Even (0 : ℤ)"


@pytest.mark.parametrize(
    "stage,wrong",
    [
        ("author", "high"),
        ("repair", "xhigh"),
        ("semantic_review", "medium"),
        ("diagnostic_review", "low"),
    ],
)
def test_wrong_effort_is_rejected_before_credentials_or_transport(source, tmp_path, stage, wrong):
    request = build_request(stage, source, candidate=candidate(), checks=checks(), feedback={})
    request["reasoning"] = {"effort": wrong}
    with pytest.raises(AuthoringError, match="stage_contract_changed"):
        call_model(
            request,
            tmp_path / "call",
            key_loader=lambda: pytest.fail("must not load keys"),
            send=lambda *args: pytest.fail("must not call provider"),
        )
    assert not (tmp_path / "call").exists()


@pytest.mark.parametrize(
    "before,after",
    [
        ("author", "repair"),
        ("repair", "author"),
        ("author", "semantic_review"),
        ("semantic_review", "diagnostic_review"),
    ],
)
def test_stage_relabeling_cannot_select_a_different_effort(source, tmp_path, before, after):
    request = build_request(before, source, candidate=candidate(), checks=checks(), feedback={})
    request["text"]["format"]["name"] = after
    request["metadata"] = request_policy_metadata(after)
    request["reasoning"] = {"effort": STAGE_REASONING[after]}
    with pytest.raises(AuthoringError, match="stage_contract_changed"):
        call_model(
            request,
            tmp_path / "call",
            key_loader=lambda: pytest.fail("must not load keys"),
            send=lambda *args: pytest.fail("must not call provider"),
        )


@pytest.mark.parametrize(
    "field", ["reasoning", "requested_reasoning", "stage", "policy_boolean_version"]
)
def test_rehashed_frozen_accounting_cannot_change_stage_policy(source, tmp_path, field):
    calls = []
    request = build_request("semantic_review", source, candidate=candidate())
    directory = tmp_path / "call"
    call_model(request, directory, send=fake_transport(calls), key_loader=lambda: "offline-key")
    accounting = json.loads((directory / "accounting.json").read_bytes())
    if field == "policy_boolean_version":
        accounting["reasoning_policy"]["schema_version"] = True
    else:
        accounting[field] = "author" if field == "stage" else "xhigh"
    (directory / "accounting.json").write_bytes(encoded(accounting))
    freeze = json.loads((directory / "freeze.json").read_bytes())
    from papers_to_proof_problems.lean.sources import sha256

    for entry in freeze["files"]:
        entry["sha256"] = sha256((directory / entry["path"]).read_bytes())
    (directory / "freeze.json").write_bytes(encoded(freeze))
    with pytest.raises(AuthoringError, match="policy_or_accounting"):
        call_model(
            request,
            directory,
            send=lambda *args: pytest.fail("frozen audit must not call provider"),
            key_loader=lambda: pytest.fail("frozen audit must not load keys"),
        )
    assert len(calls) == 1


def test_provider_echoed_effort_must_match_requested_stage(source):
    request = build_request("semantic_review", source, candidate=candidate())
    response = json.loads(wire(review(), request, reasoning={"effort": "xhigh"}))
    with pytest.raises(AuthoringError, match="provider_reasoning_effort"):
        parse_response(response, request)


def test_background_checks_keep_the_parent_cpu_and_memory_lease(source, tmp_path, lean_execution):
    import os

    from papers_to_proof_problems.lean.resources import (
        cpu_lease,
        current_cpu_ids,
        current_process_budget,
    )

    available = sorted(os.sched_getaffinity(0))
    if len(available) < 9:
        pytest.skip("requires more than the old eight-CPU fallback")
    selected = available[:9]
    observed = []

    class Checker:
        def compile(self, value, path):
            return checks()

        def __call__(self, value, path):
            with cpu_lease():
                observed.append((current_cpu_ids(), current_process_budget()))
            return checks()

    with cpu_lease(cpu_ids=selected):
        parent = current_process_budget()
        result = process_source(
            source,
            tmp_path / "problem",
            checker=Checker(),
            send=fake_transport([]),
            key_loader=lambda: "offline-key",
        )
    assert result["status"] == "accepted"
    assert observed == [(tuple(selected), parent)]

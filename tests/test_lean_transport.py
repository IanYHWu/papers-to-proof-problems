import hashlib
import json
import sys

import pytest

from papers_to_proof_problems.lean import runtime as lean


@pytest.mark.parametrize("digits", [4301, 6001, lean.MAX_PACKET_INTEGER_DIGITS])
@pytest.mark.parametrize("negative", [False, True])
def test_large_integer_round_trip_is_exact_without_changing_global_limit(digits, negative):
    before = sys.get_int_max_str_digits()
    number = ("-" if negative else "") + "9" * digits
    source = '{"literal":' + number + "}"
    value = lean.lean_json_loads(source.encode())
    assert isinstance(value["literal"], int)
    assert value["literal"] == (-1 if negative else 1) * (10**digits - 1)
    assert lean.lean_json_dumps(value) == source
    assert sys.get_int_max_str_digits() == before


def test_integer_cap_rejects_before_conversion_and_serialization(monkeypatch):
    oversized = "1" * (lean.MAX_PACKET_INTEGER_DIGITS + 1)
    with monkeypatch.context() as scoped:
        scoped.setattr(
            lean,
            "int",
            lambda *_: pytest.fail("oversized token reached integer conversion"),
            raising=False,
        )
        with pytest.raises(ValueError, match="Lean JSON transport integer digit limit"):
            lean._parse_lean_integer(oversized)
        with pytest.raises(ValueError, match="Lean JSON transport integer digit limit"):
            lean._parse_lean_integer("-" + oversized)
    for value in (
        10**lean.MAX_PACKET_INTEGER_DIGITS,
        -(10**lean.MAX_PACKET_INTEGER_DIGITS),
        1 << 1000000,
    ):
        with pytest.raises(ValueError, match="Lean JSON transport integer digit limit"):
            lean.lean_json_dumps({"literal": value})
    with pytest.raises(ValueError, match="Lean JSON transport integer digit limit"):
        lean.lean_json_loads('{"literal":' + oversized + "}")


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        0,
        -1,
        10**1000,
        {"z": [1, -2, 1.25, -0.0, 'α\n"\\'], "a": {"ok": True}},
        {1: "one", 2.5: "float key"},
        (1, 2, "tuple"),
    ],
)
def test_ordinary_canonical_bytes_are_unchanged(value):
    expected = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()
    assert lean._canonical(value) == expected
    assert hashlib.sha256(lean._canonical(value)).digest() == hashlib.sha256(expected).digest()


@pytest.mark.parametrize(
    "source", ['{"x":1,"x":2}', '{"outer":{"x":1,"x":2}}', "NaN", "Infinity", "-Infinity", "1e9999"]
)
def test_duplicate_and_nonfinite_packet_values_are_rejected(source):
    with pytest.raises(ValueError):
        lean.lean_json_loads(source)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_output_is_rejected(value):
    with pytest.raises(ValueError, match="nonfinite"):
        lean.lean_json_dumps({"value": value})

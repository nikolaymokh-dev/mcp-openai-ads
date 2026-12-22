from decimal import Decimal

import pytest

from mcp_openai_ads.errors import GuardError
from mcp_openai_ads.money import annotate, display, from_micros, to_micros


@pytest.mark.parametrize(
    "amount, micros",
    [(50, 50_000_000), ("12.5", 12_500_000), (0.1, 100_000), (Decimal("1.234567"), 1_234_567),
     (0, 0)],
)
def test_to_micros(amount, micros):
    assert to_micros(amount) == micros


@pytest.mark.parametrize("bad", ["abc", -1, "1.0000001", float("nan")])
def test_to_micros_rejects(bad):
    with pytest.raises(GuardError):
        to_micros(bad)


def test_round_trip():
    assert from_micros(to_micros("19.99")) == Decimal("19.99")


@pytest.mark.parametrize(
    "micros, text",
    [(50_000_000, "50.00 USD"), (1_500_000, "1.50 USD"), (1_234_567, "1.234567 USD"),
     (0, "0.00 USD")],
)
def test_display(micros, text):
    assert display(micros, "USD") == text


def test_annotate_adds_readable_siblings():
    data = {
        "budget": {"daily_spend_limit_micros": 50_000_000},
        "items": [{"max_bid_micros": 2_000_000}],
        "flag_micros": True,
    }
    out = annotate(data, "EUR")
    assert out["budget"] == {"daily_spend_limit_micros": 50_000_000,
                             "daily_spend_limit": "50.00 EUR"}
    assert out["items"][0]["max_bid"] == "2.00 EUR"
    assert "flag" not in out


@pytest.mark.parametrize(
    "bad",
    [0.1 + 0.2, True, False, "1,5", "$5", "NaN", "Infinity", 1e21, 1e400, "1e400",
     2**63 // 10**6 + 1, None, [1]],
)
def test_to_micros_rejects_more(bad):
    with pytest.raises(GuardError):
        to_micros(bad)


def test_to_micros_too_large_message_and_limit():
    with pytest.raises(GuardError, match="too large"):
        to_micros("9223372036855")
    assert to_micros("9223372036854") == 9223372036854_000_000


def test_not_a_number_hint():
    with pytest.raises(GuardError, match=r"plain digits.*'\.'"):
        to_micros("1,5")


@pytest.mark.parametrize("bad", [1.5, "5", None, True])
def test_from_micros_rejects(bad):
    with pytest.raises(GuardError):
        from_micros(bad)


def test_from_micros_negative_ok():
    assert from_micros(-1_500_000) == Decimal("-1.5")


def test_annotate_edge_keys():
    assert annotate({"x_micros": "5"}, "USD") == {"x_micros": "5"}
    assert annotate({"x_micros": None}, "USD") == {"x_micros": None}
    assert annotate({"x": "keep", "x_micros": 1_000_000}, "USD")["x"] == "keep"
    assert annotate({"_micros": 5}, "USD") == {"_micros": 5}


def test_to_micros_does_not_round_excess_precision():
    with pytest.raises(GuardError, match="precision"):
        to_micros("1.0000000000000000000000000000001")

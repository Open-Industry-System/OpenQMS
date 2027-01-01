import pytest

from app.services.supply_chain_risk_map.aggregator import validate_period


def test_supply_chain_period_rejects_malformed_values_before_date_math():
    for value in ("2027-1", "2027-00", "2027-13", "2027/01", "garbage", 202701):
        with pytest.raises(ValueError, match="YYYY-MM"):
            validate_period(value)

    assert validate_period("2027-01") == "2027-01"

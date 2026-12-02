"""Every engine default must be founder-editable.

A key in ALERT_DEFAULTS that is missing from the AlertConfig request schema is
dropped by Pydantic on PATCH /api/auth/org, so the founder's saved value
vanishes without an error. That is how the R4/R5 routing thresholds (including
the re-churn kill switch) were un-settable.
"""

import pytest
from pydantic import ValidationError

from app.schemas_auth import AlertConfig
from app.services.dashboard_common import ALERT_DEFAULTS, merge_alert_config


def test_every_default_has_a_schema_field():
    missing = set(ALERT_DEFAULTS) - set(AlertConfig.model_fields)
    assert not missing, f"ALERT_DEFAULTS keys not editable via AlertConfig: {sorted(missing)}"


def test_routing_thresholds_survive_a_round_trip():
    body = {
        "first_call_sla_minutes": 45,
        "rechurn_max_cycles": 3,
        "rechurn_enabled": 1,
        "speed_to_lead_minutes": 0,
        "missed_call_minutes": 10,
        "escalation_hourly_max": 50,
    }
    stored = AlertConfig(**body).model_dump()
    merged = merge_alert_config(stored)
    for key, value in body.items():
        assert merged[key] == value


def test_blank_fields_fall_back_to_defaults():
    merged = merge_alert_config(AlertConfig().model_dump())
    assert merged == ALERT_DEFAULTS


@pytest.mark.parametrize(
    "field,value",
    [("rechurn_enabled", 2), ("first_call_sla_minutes", 1), ("escalation_hourly_max", 0)],
)
def test_out_of_range_values_are_rejected(field, value):
    with pytest.raises(ValidationError):
        AlertConfig(**{field: value})

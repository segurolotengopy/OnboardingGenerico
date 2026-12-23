"""Regla de retención legal: plazos por jurisdicción, límite exacto y falla cerrada.

Los plazos no están verificados con asesoría legal: aquí se prueba la configuración, no la ley.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from onboarding_generico.domain.retention import EU_MEMBER_STATES, RetentionPolicy
from onboarding_generico.errors import ConfigurationError, ValidationError

CREATED = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
ENDED = datetime(2027, 5, 1, 8, 30, tzinfo=UTC)


@pytest.mark.parametrize(("jurisdiction", "years"), [("BO", 10), ("MX", 10), ("PY", 5), ("EU", 5)])
def test_the_table_applies_when_the_merchant_configured_nothing(
    jurisdiction: str, years: int
) -> None:
    # `min_years` viene en toda configuración por defecto: no acorta ni alarga nada.
    config = {"jurisdiction": jurisdiction, "retention": {"min_years": 5}}

    assert RetentionPolicy.from_config(config) == RetentionPolicy(regulated=True, years=years)


@pytest.mark.parametrize("jurisdiction", sorted(EU_MEMBER_STATES))
def test_a_member_state_has_the_eu_period(jurisdiction: str) -> None:
    assert RetentionPolicy.from_config({"jurisdiction": jurisdiction}).years == 5


@pytest.mark.parametrize(("stored", "years"), [("bo", 10), (" BO ", 10), ("mx", 10), ("es", 5)])
def test_a_stored_jurisdiction_has_its_period_in_any_spelling(stored: str, years: int) -> None:
    # Las configuraciones admiten minúsculas y espacios: el plazo propio corto no lo acorta.
    config = {"jurisdiction": stored, "retention": {"kyc_file_retention_days": 30}}

    assert RetentionPolicy.from_config(config) == RetentionPolicy(True, years=years, days=30)


def test_there_are_twenty_seven_member_states() -> None:
    assert len(EU_MEMBER_STATES) == 27


@pytest.mark.parametrize(
    ("jurisdiction", "days", "years_later"),
    [("PY", 3653, 10), ("PY", 30, 5), ("BO", 1825, 10), ("ES", 3653, 10), ("AR", 1826, 5)],
)
def test_the_longer_of_the_country_and_the_own_period_applies(
    jurisdiction: str, days: int, years_later: int
) -> None:
    config = {"jurisdiction": jurisdiction, "retention": {"kyc_file_retention_days": days}}
    deadline = RetentionPolicy.from_config(config).purgeable_from(CREATED, ENDED)

    assert deadline is not None
    assert deadline.year == ENDED.year + years_later
    assert deadline >= ENDED + timedelta(days=days)


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"jurisdiction": "AR"},
        {"jurisdiction": None},
        {"jurisdiction": ["MX"]},
        {"jurisdiction": "AR", "retention": {"regulated_entity": False}},
        {"jurisdiction": "MX", "retention": "10"},
        {"jurisdiction": "MX", "retention": {"kyc_file_years": 12}},
        {"jurisdiction": "MX", "retention": {"min_years": 12}},
        {"jurisdiction": "ES", "retention": {"kyc_file_retention_days": 3654}},
        {"jurisdiction": "MX", "retention": {"kyc_file_retention_days": 0}},
        {"jurisdiction": "MX", "retention": {"kyc_file_retention_days": 36_501}},
        {"jurisdiction": "MX", "retention": {"kyc_file_retention_days": "3650"}},
        {"jurisdiction": "MX", "retention": {"kyc_file_retention_days": 3650.0}},
        {"jurisdiction": "MX", "retention": {"kyc_file_retention_days": True}},
        {"jurisdiction": "MX", "retention": {"kyc_file_retention_days": None}},
    ],
)
def test_an_invalid_configuration_fails_closed(config: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError):
        RetentionPolicy.from_config(config)


@pytest.mark.parametrize("value", [True, None, 0, "false"])
def test_only_the_boolean_false_exempts(value: Any) -> None:
    config = {"jurisdiction": "MX", "retention": {"regulated_entity": value}}

    assert RetentionPolicy.from_config(config).regulated is True


def test_an_exempt_merchant_has_no_period() -> None:
    config = {"jurisdiction": "MX", "retention": {"regulated_entity": False}}

    assert RetentionPolicy.from_config(config) == RetentionPolicy(regulated=False, years=0)


def test_an_exempt_merchant_keeps_its_own_period_and_not_the_country_one() -> None:
    config = {
        "jurisdiction": "MX",
        "retention": {"regulated_entity": False, "kyc_file_retention_days": 100},
    }

    policy = RetentionPolicy.from_config(config)

    assert policy == RetentionPolicy(regulated=False, years=0, days=100)
    assert policy.purgeable_from(CREATED, ENDED) == ENDED + timedelta(days=100)
    assert policy.purgeable_from(CREATED, None) is None


def test_without_an_end_of_relationship_the_period_never_expires() -> None:
    assert RetentionPolicy(regulated=True, years=5).purgeable_from(CREATED, None) is None


def test_the_period_runs_from_the_later_of_creation_and_end() -> None:
    policy = RetentionPolicy(regulated=True, years=5)

    assert policy.purgeable_from(CREATED, ENDED) == ENDED.replace(year=2032)
    early = CREATED - timedelta(days=400)
    assert policy.purgeable_from(CREATED, early) == CREATED.replace(year=2031)


def test_a_leap_day_without_equivalent_moves_to_the_first_of_march() -> None:
    leap = datetime(2028, 2, 29, 23, 59, tzinfo=UTC)

    assert RetentionPolicy(True, 5).purgeable_from(leap, leap) == datetime(
        2033, 3, 1, 23, 59, tzinfo=UTC
    )
    assert RetentionPolicy(True, 4).purgeable_from(leap, leap) == leap.replace(year=2032)


def test_an_end_date_beyond_the_calendar_is_a_validation_error() -> None:
    far = datetime(9999, 12, 31, tzinfo=UTC)

    with pytest.raises(ValidationError):
        RetentionPolicy(regulated=True, years=5).purgeable_from(CREATED, far)

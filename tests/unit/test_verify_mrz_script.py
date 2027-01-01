"""El guion de la MRZ informa cada dígito de control sin imprimir datos personales."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parents[2] / "scripts/verify_mrz.py"

#: Datos personales de los ejemplos del Doc 9303: nombres, números y fechas (en ISO y en MRZ).
_PERSONAL_DATA = (
    "ERIKSSON",
    "ANNA",
    "MARIA",
    "D23145890",
    "L898902C3",
    "ZE184226B",
    "1974-08-12",
    "2012-04-15",
    "740812",
    "120415",
)


def _run(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - intérprete y guion fijos, argumentos de la prueba
        [sys.executable, str(_SCRIPT), *arguments],
        capture_output=True,
        check=False,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


def _assert_without_personal_data(result: subprocess.CompletedProcess[str]) -> None:
    output = result.stdout + result.stderr
    assert [value for value in _PERSONAL_DATA if value in output] == []


@pytest.mark.parametrize("example", ["td1", "td2", "td3"])
def test_example_reports_checks_without_personal_data(example: str) -> None:
    result = _run("--ejemplo", example)

    assert result.returncode == 0, result.stderr
    assert "correcto" in result.stdout
    assert "INCORRECTO" not in result.stdout
    _assert_without_personal_data(result)


def test_failed_check_digit_is_reported_without_personal_data() -> None:
    result = _run(
        "P<UTOERIKSSON<<ANNA<MARIA<<<<<<<<<<<<<<<<<<<",
        "L898902C37UTO7408122F1204159ZE184226B<<<<<10",
    )

    assert result.returncode == 1, result.stderr
    assert "INCORRECTO" in result.stdout
    _assert_without_personal_data(result)


def test_issuing_state_is_not_printed_for_lines_out_of_order() -> None:
    result = _run(
        "I<UTOD231458907<<<<<<<<<<<<<<<",
        "ERIKSSON<<ANNA<MARIA<<<<<<<<<<",
        "7408122F1204159UTO<<<<<<<<<<<6",
    )
    swapped = _run(
        "ERIKSSON<<ANNA<MARIA<<<<<<<<<<",
        "I<UTOD231458907<<<<<<<<<<<<<<<",
        "7408122F1204159UTO<<<<<<<<<<<6",
    )

    for attempt in (result, swapped):
        assert attempt.returncode == 1, attempt.stderr
        assert "Estado emisor" not in attempt.stdout
        _assert_without_personal_data(attempt)
    # Con la línea de nombres primero, el campo del emisor son letras del apellido.
    assert "KSS" not in swapped.stdout


@pytest.mark.parametrize(
    "arguments",
    [
        ("-ERIKSSON<<ANNA<MARIA",),
        ("--ejemplo", "L898902C36UTO7408122F1204159ZE184226B<<<<<10"),
    ],
    ids=["leading_dash", "invalid_example"],
)
def test_rejected_arguments_are_not_echoed(arguments: tuple[str, ...]) -> None:
    result = _run(*arguments)

    assert result.returncode == 2
    assert result.stderr
    _assert_without_personal_data(result)


def test_unreadable_input_is_not_echoed() -> None:
    result = _run("P<UTOERIKSSON<<ANNA<MARIA", "L898902C36UTO7408122F1204159")

    assert result.returncode == 2, result.stderr
    _assert_without_personal_data(result)

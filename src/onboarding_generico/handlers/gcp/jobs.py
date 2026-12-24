"""Trabajos por lotes de Cloud Run.

::

    python -m onboarding_generico.handlers.gcp.jobs retention-sweep
    python -m onboarding_generico.handlers.gcp.jobs expire
    python -m onboarding_generico.handlers.gcp.jobs purge --tenant-id T [--session-id S] [--dry-run]
    python -m onboarding_generico.handlers.gcp.jobs purge --tenant-id T --shred-tenant-key

`retention-sweep` y `expire` recorren los inquilinos de `OG_TENANT_IDS`; el fallo de uno
no detiene a los demás. `purge` atiende un solo inquilino, indicado de forma expresa: no
hay forma de convertirlo en un barrido por omisión. La salida es distinta de cero si algo
quedó sin completar. Con `--dry-run` no se borra nada: el registro cuenta lo que se purgaría
y lista los expedientes sin aviso de fin de relación; lo que no se pudo evaluar va en el
registro y el trabajo termina bien, salvo que no haya informe. `--shred-tenant-key` pide la
baja de un comercio suspendido: la clave se destruye recién en un barrido, o al repetir el
pedido, pasadas 2 horas (ADR-0024).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping, Sequence
from typing import Any, NoReturn

from ...observability import get_logger
from .entrypoints import expire_sessions_job, purge_job, retention_sweep_job

_logger = get_logger("handlers.gcp.jobs")

#: El registro recorta las listas más largas: los identificadores van en tandas.
_LOG_BATCH = 20


class _QuietParser(argparse.ArgumentParser):
    """No repite en el error lo que recibió: un argumento puede traer un dato sensible."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: argumentos no válidos\n")


def _parser() -> argparse.ArgumentParser:
    parser = _QuietParser(prog="onboarding_generico.handlers.gcp.jobs")
    commands = parser.add_subparsers(dest="job", required=True)
    purge = commands.add_parser("purge", help="purga de un inquilino o de una sesión")
    purge.add_argument("--tenant-id", required=True)
    purge.add_argument("--session-id")
    purge.add_argument("--dry-run", action="store_true")
    purge.add_argument("--shred-tenant-key", action="store_true")
    commands.add_parser("retention-sweep", help="barrido de retención")
    commands.add_parser("expire", help="vencimiento de sesiones sin decidir")
    return parser


def _report_dry_run(outcome: Mapping[str, Any]) -> None:
    """Registra cantidades e identificadores de sesión del simulacro, sin datos del titular."""
    failed = list(outcome.get("failed", ()))
    _logger.info(
        "informe del simulacro",
        sessions_purged=len(outcome.get("sessions_purged", ())),
        retained=len(outcome.get("retained", ())),
        skipped_blocked=len(outcome.get("skipped_blocked", ())),
        failed=len(failed),
        unnotified=len(outcome.get("unnotified", ())),
        key_withheld=outcome.get("key_withheld"),
        scan_limit_reached=outcome.get("scan_limit_reached", False),
    )
    for start in range(0, len(failed), _LOG_BATCH):
        _logger.warning(
            "sesiones que el simulacro no pudo evaluar",
            session_ids=failed[start : start + _LOG_BATCH],
        )


def main(argv: Sequence[str] | None = None) -> int:
    """Ejecuta el trabajo pedido y devuelve el código de salida del proceso."""
    args = _parser().parse_args(argv)
    try:
        if args.job == "expire":
            expire_sessions_job()
        elif args.job == "retention-sweep":
            retention_sweep_job()
        else:
            payload = {
                "tenant_id": args.tenant_id,
                "dry_run": args.dry_run,
                "shred_tenant_key": args.shred_tenant_key,
            }
            # Ausente no es vacío: un `--session-id ""` se rechaza, no amplía la purga.
            if args.session_id is not None:
                payload["session_id"] = args.session_id
            outcome = purge_job(payload)
            if args.dry_run:
                _report_dry_run(outcome)
                return 0
            if outcome["failed"] or outcome.get("offboarding_error"):
                _logger.error("trabajo sin completar", job=args.job, code="OG_PURGE_INCOMPLETE")
                return 1
    except Exception as exc:
        # Solo el código o el tipo: el mensaje podría citar datos.
        _logger.error(
            "trabajo sin completar",
            job=args.job,
            code=str(getattr(exc, "code", type(exc).__name__)),
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Región del documento y ubicación de los rostros (ADR-0021)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from onboarding_generico.adapters.inmemory import InMemoryFaceMatch
from onboarding_generico.config import load_settings
from onboarding_generico.domain.document_region import (
    BoundingBox,
    DocumentFaceCheck,
    check_faces,
    locate_text_area,
)
from onboarding_generico.domain.enums import DocumentType
from onboarding_generico.domain.session import OnboardingSession
from onboarding_generico.domain.value_objects import (
    FlowSpecRef,
    ObjectRef,
    SessionId,
    SubjectRef,
    TenantId,
)
from onboarding_generico.ports import ocr
from onboarding_generico.ports.face_match import DocumentFace

CLAIMS = {
    "id_number": "D23145890",
    "first_name": "ANNA MARIA",
    "last_name": "ERIKSSON",
    "birth_date": "1974-08-12",
    "expiry_date": "2012-04-15",
}
TEXTS = ("D23145890", "Anna María", "Eriksson", "12/08/1974", "2012-04-15")
AREA = BoundingBox(0.40, 0.30, 0.40, 0.30)
FACE = BoundingBox(0.20, 0.30, 0.15, 0.20)


def _box(index: int) -> BoundingBox:
    return BoundingBox(0.40, 0.30 + index * 0.05, 0.30, 0.04)


def _lines(*texts: str) -> list[tuple[str, BoundingBox | None]]:
    return [(text, _box(index)) for index, text in enumerate(texts)]


def test_the_port_reexports_the_bounding_box() -> None:
    assert ocr.BoundingBox is BoundingBox


def test_the_area_is_the_envelope_of_the_recognised_fields_only() -> None:
    lines = [*_lines(*TEXTS), ("texto cualquiera", BoundingBox(0.0, 0.9, 1.0, 0.05))]
    area = locate_text_area(lines, CLAIMS)
    assert area is not None
    assert (area.left, area.top) == pytest.approx((0.40, 0.30))
    assert (area.width, area.height) == pytest.approx((0.30, 0.24))


@pytest.mark.parametrize(
    "texts",
    [
        ("D23145890", "Anna María", "nada"),  # solo dos campos
        ("XD23145890X", "Anna María", "Eriksson"),  # el número exige el token completo
        ("D23145890", "ERIKSSON", "ERIKSSON", "12/08/1974"),  # repetido: se descarta
        ("D23145890", "ANNA", "MARIA", "Eriksson"),  # nombre repartido en dos bloques
        ("D23145890", "12 AGO 1974", "Eriksson"),  # mes en letras
    ],
)
def test_without_every_field_anchored_there_is_no_area(texts: tuple[str, ...]) -> None:
    assert locate_text_area(_lines(*texts), CLAIMS) is None


@pytest.mark.parametrize("text", ["12-08-1974", "12.08.1974", "1974/8/12", "12 08 1974"])
def test_the_accepted_date_formats(text: str) -> None:
    claims = {name: CLAIMS[name] for name in ("id_number", "last_name", "birth_date")}
    assert locate_text_area(_lines("D23145890", "Eriksson", text), claims) is not None


def test_name_words_out_of_order_in_one_block_anchor_it() -> None:
    claims = {name: CLAIMS[name] for name in ("id_number", "first_name", "last_name")}
    assert locate_text_area(_lines("D23145890", "MARIA, ANNA", "Eriksson"), claims) is not None


def test_blocks_without_a_usable_box_do_not_anchor() -> None:
    lines = _lines("D23145890", "Anna María", "Eriksson")
    assert locate_text_area([(lines[0][0], None), *lines[1:]], CLAIMS) is None
    broken = BoundingBox(float("nan"), 0.1, 0.1, 0.1)
    assert locate_text_area([(lines[0][0], broken), *lines[1:]], CLAIMS) is None
    outside = BoundingBox(0.9, 0.1, 0.5, 0.1)
    assert locate_text_area([(lines[0][0], outside), *lines[1:]], CLAIMS) is None


def test_the_checks_and_their_order() -> None:
    assert check_faces(None, None) is DocumentFaceCheck.NO_GEOMETRY
    assert check_faces(None, ()) is DocumentFaceCheck.NO_PORTRAIT
    assert check_faces(None, [FACE]) is DocumentFaceCheck.NO_GEOMETRY
    assert check_faces(AREA, [FACE]) is DocumentFaceCheck.INSIDE
    far = BoundingBox(0.0, 0.75, 0.10, 0.20)
    assert check_faces(AREA, [FACE, far]) is DocumentFaceCheck.OUTSIDE
    tiny = BoundingBox(0.40, 0.30, 0.02, 0.02)
    assert check_faces(AREA, [tiny]) is DocumentFaceCheck.IMPLAUSIBLE_SIZE
    huge = BoundingBox(0.30, 0.20, 0.50, 0.50)
    assert check_faces(AREA, [huge]) is DocumentFaceCheck.IMPLAUSIBLE_SIZE


def test_a_portrait_and_its_ghost_are_inside() -> None:
    ghost = BoundingBox(0.75, 0.50, 0.06, 0.08)
    assert check_faces(AREA, [FACE, ghost]) is DocumentFaceCheck.INSIDE


@pytest.mark.parametrize(
    "change",
    [
        {"left": float("nan")},
        {"top": float("inf")},
        {"width": float("-inf")},
        {"width": 0.0},
        {"height": -0.1},
        {"width": -0.1},
        {"left": -0.2},
        {"left": 0.95},
        {"top": 0.90},
    ],
)
def test_an_invalid_box_is_never_inside(change: dict[str, float]) -> None:
    assert check_faces(AREA, [replace(FACE, **change)]) is not DocumentFaceCheck.INSIDE
    assert check_faces(replace(AREA, **change), [FACE]) is not DocumentFaceCheck.INSIDE


def test_the_in_memory_face_match_reports_scripted_faces() -> None:
    matcher = InMemoryFaceMatch()
    reference = ObjectRef.build(scheme="mem", bucket="b", key="k/ref", sha256="0" * 64)
    document = ObjectRef.build(scheme="mem", bucket="b", key="k/doc", sha256="0" * 64)
    default = matcher.compare(TenantId("acme"), reference, document)
    assert default.target_faces == (DocumentFace(InMemoryFaceMatch.DEFAULT_FACE, 0.91),)
    matcher.script_faces(document, None)
    assert matcher.compare(TenantId("acme"), reference, document).target_faces is None
    matcher.script_faces(document, (), partial_match=True)
    scripted = matcher.compare(TenantId("acme"), reference, document)
    assert scripted.target_faces == () and scripted.partial_match is True


def _bound(area: BoundingBox | None) -> OnboardingSession:
    session = OnboardingSession(
        session_id=SessionId("a" * 32),
        tenant_id=TenantId("acme"),
        subject=SubjectRef("subj-1"),
        country="MX",
        document_type=DocumentType.INE_2019,
        tier="standard",
        spec_ref=FlowSpecRef(key="GLOBAL:x", version="1.0.0", content_hash="sha256:x"),
    )
    ref = ObjectRef.build(scheme="mem", bucket="b", key="k/doc", sha256="0" * 64)
    return session.bind_document_image(ref, area)


def test_the_session_keeps_the_area_as_four_integers() -> None:
    session = _bound(BoundingBox(0.05, 0.3, 0.9, 0.24))
    assert session.attributes["document_text_area"] == [500, 3000, 9000, 2400]
    assert session.document_text_area == BoundingBox(0.05, 0.3, 0.9, 0.24)
    assert _bound(None).document_text_area is None


@pytest.mark.parametrize(
    "stored", [None, "1,2,3,4", [1, 2, 3], [1, 2, 3, "4"], [1, 2, 3, True], [10**400, 1, 2, 3]]
)
def test_a_malformed_stored_area_is_ignored(stored: object) -> None:
    session = replace(_bound(None), attributes={"document_text_area": stored})
    assert session.document_text_area is None


def test_the_auto_match_switch_is_off_by_default() -> None:
    assert load_settings({}).document_face_auto_match is False
    enabled = load_settings({"OG_DOCUMENT_FACE_AUTO_MATCH": "true"})
    assert enabled.document_face_auto_match is True


def test_one_field_with_a_value_that_does_not_anchor_leaves_no_area() -> None:
    assert locate_text_area(_lines(*TEXTS[:4]), CLAIMS) is None
    without_expiry = {k: v for k, v in CLAIMS.items() if k != "expiry_date"}
    assert locate_text_area(_lines(*TEXTS[:4]), without_expiry) is not None


@pytest.mark.parametrize(
    "box",
    [
        BoundingBox(0.40, 0.30, 0.30, 0.11),  # demasiado alta
        BoundingBox(0.05, 0.30, 0.90, 0.095),  # demasiada superficie
        BoundingBox(0.39, 0.34, 0.35, 0.07),  # contiene a otro bloque anclado
    ],
)
def test_a_block_that_is_not_a_text_line_leaves_no_area(box: BoundingBox) -> None:
    lines = _lines(*TEXTS)
    assert locate_text_area([(lines[0][0], box), *lines[1:]], CLAIMS) is None


def test_fields_spread_over_the_whole_image_leave_no_area() -> None:
    lines = _lines(*TEXTS)
    far = BoundingBox(0.02, 0.95, 0.20, 0.04)
    wide = [(lines[0][0], far), *lines[1:4], (lines[4][0], BoundingBox(0.78, 0.02, 0.20, 0.04))]
    assert locate_text_area(wide, CLAIMS) is None


#: Retrato tapado: los datos del documento arriba a la izquierda y la cara propia fuera.
_OUTER_FACE = BoundingBox(0.65, 0.35, 0.15, 0.25)
_PRINTED_BY_THE_FACE = BoundingBox(0.62, 0.62, 0.25, 0.04)


def _document_block(index: int) -> BoundingBox:
    return BoundingBox(0.05, 0.20 + index * 0.05, 0.30, 0.04)


def _attack(*document: str, printed: tuple[str, BoundingBox]) -> DocumentFaceCheck:
    lines: list[tuple[str, BoundingBox | None]] = [
        (text, _document_block(index)) for index, text in enumerate(document)
    ]
    return check_faces(locate_text_area([*lines, printed], CLAIMS), [_OUTER_FACE])


def test_documented_limit_a_recognisable_date_printed_by_an_outer_face() -> None:
    """Límite documentado (ADR-0021): el documento trae el mes en letras."""
    check = _attack(
        "D23145890",
        "Anna María",
        "Eriksson",
        "12 AUG 1974",
        "15/04/2012",
        printed=("12/08/1974", _PRINTED_BY_THE_FACE),
    )
    assert check is DocumentFaceCheck.INSIDE


def test_documented_limit_a_missing_expiry_printed_by_an_outer_face() -> None:
    """Límite documentado (ADR-0021): el documento no trae la caducidad legible."""
    check = _attack(
        "D23145890",
        "Anna María",
        "Eriksson",
        "12/08/1974",
        printed=("VENCE 15/04/2012", _PRINTED_BY_THE_FACE),
    )
    assert check is DocumentFaceCheck.INSIDE


def test_a_diagonal_line_across_the_image_locates_nothing() -> None:
    check = _attack(
        "D-231",
        "A. M.",
        "12 AUG 1974",
        printed=(
            "D23145890 ANNA MARIA ERIKSSON 12/08/1974 15/04/2012",
            BoundingBox(0.02, 0.05, 0.95, 0.90),
        ),
    )
    assert check is DocumentFaceCheck.NO_GEOMETRY


@pytest.mark.parametrize("ratio", [0.01, 0.25])
def test_the_exact_edges_of_the_face_ratio_are_inside(ratio: float) -> None:
    expanded = (AREA.width * 2.2) * (AREA.height * 2.2)
    face = BoundingBox(0.40, 0.30, 0.20, ratio * expanded / 0.20)
    assert check_faces(AREA, [face]) is DocumentFaceCheck.INSIDE

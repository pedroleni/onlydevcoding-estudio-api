"""Escenas de voz grabadas por partes: lo que ve el teleprompter y la edición de textos."""

import copy
import json

import pytest
from fastapi.testclient import TestClient

from estudio_api.app import crear_app
from estudio_api.guion_textos import CambiosTextos, aplicar_textos
from tests.ayudas import TOKEN

RUTA_TELEPROMPTER = "/api/cursos/react/lecciones/4/teleprompter"
CARPETA_PUBLICA = "cursos/REACT/04-importar-y-exportar/grabaciones"


def _bloque(palabra: str, palabras: int = 25) -> dict[str, str]:
    return {"texto": " ".join([palabra] * palabras) + "."}


ESCENAS = [
    {
        "id": "E01",
        "modo": "camara",
        "titulo": "Presentación",
        "cues": [_bloque("hola")],
    },
    {
        "id": "E05",
        "modo": "voz",
        "titulo": "Explicación larga",
        "cues": [_bloque("uno"), _bloque("dos"), _bloque("tres")],
    },
    {"id": "E06", "modo": "voz", "titulo": "Corta", "cues": [_bloque("cuatro", 8)]},
]


@pytest.fixture
def partes(cfg):
    ruta_guion = cfg.estudio_dir / "lecciones" / "react-04.json"
    guion = json.loads(ruta_guion.read_text(encoding="utf-8"))
    guion["escenas"] = copy.deepcopy(ESCENAS)
    ruta_guion.write_text(json.dumps(guion), encoding="utf-8")
    grabaciones = cfg.cursos_dir / "REACT" / "04-importar-y-exportar" / "grabaciones"
    (grabaciones / "partes").mkdir(parents=True)
    config = cfg.model_copy(update={"token_escritura": TOKEN})
    with TestClient(crear_app(config), base_url="http://127.0.0.1:8000") as cliente:
        yield cliente, grabaciones, guion


def _escena(cliente, identificador):
    respuesta = cliente.get(RUTA_TELEPROMPTER)
    assert respuesta.status_code == 200
    return next(e for e in respuesta.json()["escenas"] if e["id"] == identificador)


def _sin_grabar(numero, desde, hasta):
    return {
        "numero": numero,
        "desde": desde,
        "hasta": hasta,
        "grabada": False,
        "toma": None,
        "version_toma": None,
    }


def test_escena_larga_sale_con_sus_partes_y_la_corta_sin_ellas(partes):
    cliente, _, _ = partes

    assert _escena(cliente, "E05")["partes"] == [
        _sin_grabar(1, 0, 1),
        _sin_grabar(2, 1, 2),
        _sin_grabar(3, 2, 3),
    ]
    assert _escena(cliente, "E06")["partes"] == []
    assert _escena(cliente, "E01")["partes"] == []


def test_parte_grabada_sale_con_su_toma(partes):
    cliente, grabaciones, _ = partes
    parte = grabaciones / "partes" / "E05-2de3.wav"
    parte.write_bytes(b"RIFF-parte-WAVE")

    escena = _escena(cliente, "E05")

    assert escena["grabada"] is False
    assert [p["grabada"] for p in escena["partes"]] == [False, True, False]
    assert escena["partes"][1]["toma"] == f"{CARPETA_PUBLICA}/partes/E05-2de3.wav"
    assert escena["partes"][1]["version_toma"] == parte.stat().st_mtime_ns


def test_escena_grabada_entera_cuenta_todas_sus_partes_como_grabadas(partes):
    cliente, grabaciones, _ = partes
    (grabaciones / "E05.wav").write_bytes(b"RIFF-entera-WAVE")

    escena = _escena(cliente, "E05")

    assert escena["grabada"] is True
    assert [p["grabada"] for p in escena["partes"]] == [True, True, True]
    assert {p["toma"] for p in escena["partes"]} == {f"{CARPETA_PUBLICA}/E05.wav"}


def test_con_una_parte_regrabada_la_entera_ya_no_cubre_las_demas(partes):
    cliente, grabaciones, _ = partes
    (grabaciones / "E05.wav").write_bytes(b"RIFF-entera-WAVE")
    (grabaciones / "partes" / "E05-1de3.wav").write_bytes(b"RIFF-parte-WAVE")

    escena = _escena(cliente, "E05")

    assert [p["grabada"] for p in escena["partes"]] == [True, False, False]
    assert escena["partes"][0]["toma"] == f"{CARPETA_PUBLICA}/partes/E05-1de3.wav"


def test_partes_grabadas_con_otro_reparto_no_cuentan(partes):
    cliente, grabaciones, _ = partes
    (grabaciones / "partes" / "E05-2de2.wav").write_bytes(b"RIFF-vieja-WAVE")

    assert [p["grabada"] for p in _escena(cliente, "E05")["partes"]] == [False] * 3


# ---------- edición de textos de una parte ----------


def _cambios(guion, identificador, cues):
    return CambiosTextos(
        version="0" * 64,
        escenas=[{"id": identificador, "cues": cues}],
    ), guion


def test_editar_una_parte_cambia_solo_sus_bloques(partes):
    _, _, guion = partes
    cambios, _ = _cambios(guion, "E05-2", ["Texto nuevo de la parte dos."])

    resultado = aplicar_textos(guion, cambios)

    textos = [cue["texto"] for cue in resultado["escenas"][1]["cues"]]
    assert textos == [
        ESCENAS[1]["cues"][0]["texto"],
        "Texto nuevo de la parte dos.",
        ESCENAS[1]["cues"][2]["texto"],
    ]


@pytest.mark.parametrize(
    ("identificador", "cues", "mensaje"),
    [
        ("E05-2", ["Uno.", "Dos."], "tiene 1 frases y se han enviado 2"),
        ("E05-4", ["Uno."], "La parte E05-4 no existe"),
        ("E06-1", ["Uno."], "La parte E06-1 no existe"),
        ("E01-1", ["Uno."], "La parte E01-1 no existe"),
    ],
)
def test_editar_una_parte_que_no_cuadra_se_rechaza(
    partes, identificador, cues, mensaje
):
    _, _, guion = partes
    cambios, _ = _cambios(guion, identificador, cues)

    with pytest.raises(ValueError, match=mensaje):
        aplicar_textos(guion, cambios)


def test_una_parte_no_tiene_puntos_que_editar(partes):
    _, _, guion = partes
    guion["escenas"][0]["cues"] = [_bloque("hola"), _bloque("adios")]
    guion["escenas"][0]["puntos"] = ["Un punto"]
    cambios = CambiosTextos(
        version="0" * 64,
        escenas=[{"id": "E01-1", "puntos": ["Otro punto"]}],
    )

    with pytest.raises(ValueError, match="La parte E01-1 no existe"):
        aplicar_textos(guion, cambios)

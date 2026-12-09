"""Escenas de voz grabadas por partes: lo que ve el teleprompter y la edición de textos."""

import copy
import io
import json
import math
import wave
from array import array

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


# ---------- subir partes y unirlas ----------

RUTA_TOMA = "/api/cursos/react/lecciones/4/grabaciones/{escena}"
CABECERAS_WAV = {"Content-Type": "audio/wav", "X-Estudio-Token": TOKEN}


def _wav_voz(frecuencia: int = 16_000, ancho: int = 2) -> bytes:
    """1 s de silencio, medio segundo de tono y otro medio de silencio."""
    silencio = [0] * frecuencia
    tono = [
        round(8000 * math.sin(2 * math.pi * 220 * i / frecuencia))
        for i in range(frecuencia // 2)
    ]
    muestras = silencio + tono + silencio[: frecuencia // 2]
    salida = io.BytesIO()
    with wave.open(salida, "wb") as archivo:
        archivo.setnchannels(1)
        archivo.setsampwidth(ancho)
        archivo.setframerate(frecuencia)
        if ancho == 2:
            archivo.writeframes(array("h", muestras).tobytes())
        else:
            archivo.writeframes(bytes(len(muestras)))
    return salida.getvalue()


def _subir(cliente, escena, cuerpo=None):
    return cliente.put(
        RUTA_TOMA.format(escena=escena),
        content=cuerpo if cuerpo is not None else _wav_voz(),
        headers=CABECERAS_WAV,
    )


def _duracion(ruta) -> float:
    with wave.open(str(ruta)) as archivo:
        return archivo.getnframes() / archivo.getframerate()


def test_subir_una_parte_la_guarda_sin_unir(partes):
    cliente, grabaciones, _ = partes

    respuesta = _subir(cliente, "E05-1")

    assert respuesta.status_code == 201
    datos = respuesta.json()
    assert datos["escena"] == "E05-1"
    assert datos["ruta"] == f"{CARPETA_PUBLICA}/partes/E05-1de3.wav"
    assert datos["unida"] is False
    assert (grabaciones / "partes" / "E05-1de3.wav").read_bytes() == _wav_voz()
    assert not (grabaciones / "E05.wav").exists()


def test_con_todas_las_partes_se_unen_en_la_toma_de_la_escena(partes):
    cliente, grabaciones, _ = partes

    unidas = [_subir(cliente, f"E05-{numero}").json()["unida"] for numero in (1, 3, 2)]

    assert unidas == [False, False, True]
    # Primera entera (2 s) + dos huecos de 0,6 s + dos partes recortadas (0,3 + 0,5 + 0,4).
    assert _duracion(grabaciones / "E05.wav") == pytest.approx(
        2 + 2 * (0.6 + 1.2), abs=0.1
    )
    assert _escena(cliente, "E05")["grabada"] is True
    assert [
        ruta.name for ruta in grabaciones.iterdir() if ruta.name.startswith(".")
    ] == []


def test_regrabar_una_parte_vuelve_a_unir_y_guarda_lo_anterior(partes):
    cliente, grabaciones, _ = partes
    for numero in (1, 2, 3):
        _subir(cliente, f"E05-{numero}")

    respuesta = _subir(cliente, "E05-2")

    assert respuesta.json()["unida"] is True
    anteriores = [ruta.name for ruta in (grabaciones / "tomas").iterdir()]
    assert len(anteriores) == 1
    assert anteriores[0].startswith("E05-")
    partes_anteriores = [
        ruta.name for ruta in (grabaciones / "partes" / "tomas").iterdir()
    ]
    assert len(partes_anteriores) == 1
    assert partes_anteriores[0].startswith("E05-2de3-")


def test_la_toma_entera_se_conserva_hasta_tener_todas_las_partes(partes):
    cliente, grabaciones, _ = partes
    (grabaciones / "E05.wav").write_bytes(b"RIFF-entera-WAVE")

    _subir(cliente, "E05-1")

    assert (grabaciones / "E05.wav").read_bytes() == b"RIFF-entera-WAVE"


@pytest.mark.parametrize(
    ("escena", "estado"),
    [("E05-4", 404), ("E06-1", 404), ("E01-1", 422), ("E05-100", 422), ("E05-", 422)],
)
def test_partes_que_no_existen_se_rechazan(partes, escena, estado):
    cliente, grabaciones, _ = partes

    assert _subir(cliente, escena).status_code == estado
    assert list((grabaciones / "partes").iterdir()) == []


def test_una_parte_que_no_es_un_wav_de_16_bits_se_rechaza(partes):
    cliente, grabaciones, _ = partes

    respuesta = _subir(cliente, "E05-1", _wav_voz(ancho=1))

    assert respuesta.status_code == 422
    assert list((grabaciones / "partes").iterdir()) == []
    assert [
        ruta.name for ruta in grabaciones.iterdir() if ruta.name.startswith(".")
    ] == []


def test_una_parte_grande_se_acepta_como_una_toma(partes):
    # Más de 256 KiB, el límite de las demás peticiones: 10 s a 16 kHz.
    cliente, grabaciones, _ = partes
    grande = io.BytesIO()
    with wave.open(grande, "wb") as archivo:
        archivo.setnchannels(1)
        archivo.setsampwidth(2)
        archivo.setframerate(16_000)
        archivo.writeframes(bytes(2 * 16_000 * 10))

    respuesta = _subir(cliente, "E05-1", grande.getvalue())

    assert respuesta.status_code == 201
    assert (grabaciones / "partes" / "E05-1de3.wav").stat().st_size > 256 * 1024

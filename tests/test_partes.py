import io
import math
import random
import wave
from array import array

import pytest

from estudio_api.partes import (
    nombre_parte,
    partes_de,
    separar_id,
    unir_partes,
)


def _textos(*palabras: int) -> list[str]:
    return [" ".join(["palabra"] * n) for n in palabras]


@pytest.mark.parametrize(
    ("palabras", "esperado"),
    [
        ((50, 2, 36, 29), [(0, 1), (1, 3), (3, 4)]),
        ((30, 30), [(0, 1), (1, 2)]),
        ((30, 30, 5), [(0, 1), (1, 3)]),
        ((30, 5), []),
        ((7,), []),
        ((5, 5, 5, 30), []),
        ((5, 5, 15, 30, 40), [(0, 3), (3, 4), (4, 5)]),
        ((), []),
    ],
)
def test_partes_de_une_los_bloques_cortos_al_siguiente(palabras, esperado):
    assert partes_de(_textos(*palabras)) == esperado


def test_separar_id_distingue_escena_y_parte():
    assert separar_id("E07-2") == ("E07", 2)
    assert separar_id("E07-12") == ("E07", 12)
    assert separar_id("E07") == ("E07", None)


def test_nombre_parte_lleva_el_total():
    assert nombre_parte("E07", 2, 3) == "E07-2de3.wav"


# ---------- unión ----------

RUIDO = 40
TONO = 8000


def _ruido(segundos: float, frecuencia: int, semilla: int) -> list[int]:
    azar = random.Random(semilla)
    return [azar.randint(-RUIDO, RUIDO) for _ in range(round(segundos * frecuencia))]


def _tono(segundos: float, frecuencia: int) -> list[int]:
    return [
        round(TONO * math.sin(2 * math.pi * 220 * i / frecuencia))
        for i in range(round(segundos * frecuencia))
    ]


def _parte(frecuencia: int = 16_000, semilla: int = 1, clic: bool = True) -> list[int]:
    muestras = (
        _ruido(2, frecuencia, semilla)
        + _tono(1, frecuencia)
        + _ruido(1.5, frecuencia, semilla + 1)
    )
    if clic:
        # El clic de la tecla Espacio al parar: 10 ms fuertes justo al final.
        largo = round(0.01 * frecuencia)
        muestras[-2 * largo : -largo] = [20_000] * largo
    return muestras


def _wav(muestras: list[int], frecuencia: int = 16_000, canales: int = 1) -> bytes:
    salida = io.BytesIO()
    with wave.open(salida, "wb") as archivo:
        archivo.setnchannels(canales)
        archivo.setsampwidth(2)
        archivo.setframerate(frecuencia)
        archivo.writeframes(array("h", muestras).tobytes())
    return salida.getvalue()


def _leer(datos: bytes) -> tuple[array, int, int]:
    with wave.open(io.BytesIO(datos)) as archivo:
        muestras = array("h")
        muestras.frombytes(archivo.readframes(archivo.getnframes()))
        return muestras, archivo.getframerate(), archivo.getnchannels()


def test_unir_recorta_antes_y_despues_de_la_voz_y_deja_hueco():
    unida, frecuencia, canales = _leer(
        unir_partes([_wav(_parte(semilla=1)), _wav(_parte(semilla=5))])
    )
    assert (frecuencia, canales) == (16_000, 1)
    # Primera: 2 s de silencio inicial + 1 s de voz + 0,4 s. Hueco de 0,6 s.
    # Segunda: 0,3 s antes de la voz + 1 s de voz + 0,4 s.
    assert len(unida) / frecuencia == pytest.approx(
        2 + 1 + 0.4 + 0.6 + 0.3 + 1 + 0.4, abs=0.1
    )
    # El clic del final de cada parte no llega a la unión.
    assert max(abs(x) for x in unida) < 20_000


def test_unir_no_corta_un_final_dicho_deprisa():
    # «…y cincuenta y tres» dicho deprisa: sílabas de 140 ms con cortes de 40 ms
    # entre ellas; ninguna llega sola a los 160 ms de un tramo de voz.
    frecuencia = 16_000
    silabas: list[int] = []
    for numero in range(5):
        silabas += _tono(0.14, frecuencia) + _ruido(0.04, frecuencia, 20 + numero)
    final = (
        _ruido(2, frecuencia, 1)
        + _tono(1, frecuencia)
        + _ruido(0.04, frecuencia, 2)
        + silabas
        + _ruido(1.5, frecuencia, 3)
    )
    unida, _, _ = _leer(unir_partes([_wav(_parte(semilla=1)), _wav(final)]))
    # Primera: 3,4 s. Hueco: 0,6 s. Segunda: 0,3 s + 1 s de voz + 0,04 s de corte
    # + 0,86 s de sílabas (cinco de 0,14 s y cuatro cortes de 0,04 s) + 0,4 s.
    assert len(unida) / frecuencia == pytest.approx(
        3.4 + 0.6 + 0.3 + 1 + 0.04 + 0.86 + 0.4, abs=0.1
    )


def test_unir_conserva_entera_una_parte_sin_voz():
    silencio = _ruido(3, 16_000, 9)
    unida, frecuencia, _ = _leer(
        unir_partes([_wav(_parte(clic=False)), _wav(silencio)])
    )
    assert len(unida) / frecuencia == pytest.approx(2 + 1 + 0.4 + 0.6 + 3, abs=0.1)


def test_unir_remuestrea_a_la_frecuencia_de_la_primera():
    unida, frecuencia, _ = _leer(
        unir_partes([_wav(_parte(44_100), 44_100), _wav(_parte(48_000), 48_000)])
    )
    assert frecuencia == 44_100
    assert len(unida) / frecuencia == pytest.approx(5.7, abs=0.1)


def test_unir_pasa_el_estereo_a_mono():
    mono = _parte(clic=False)
    estereo = [x for muestra in mono for x in (muestra, muestra)]
    unida, _, canales = _leer(unir_partes([_wav(estereo, canales=2), _wav(mono)]))
    assert canales == 1
    assert len(unida) / 16_000 == pytest.approx(5.7, abs=0.1)


def test_unir_rechaza_lo_que_no_es_un_wav_de_16_bits():
    salida = io.BytesIO()
    with wave.open(salida, "wb") as archivo:
        archivo.setnchannels(1)
        archivo.setsampwidth(1)
        archivo.setframerate(8000)
        archivo.writeframes(bytes(800))
    with pytest.raises(ValueError, match="16 bits"):
        unir_partes([salida.getvalue()])
    with pytest.raises(ValueError):
        unir_partes([])

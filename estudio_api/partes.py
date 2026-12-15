"""Partes de una escena de voz: cómo se parte y cómo se unen sus grabaciones.

Una escena de voz larga se graba por partes (una por bloque de texto) para no
leerla de un tirón. Cuando están todas, se unen en el ``E<NN>.wav`` de siempre,
así que la alineación y el montaje no cambian.
"""

import io
import math
import re
import sys
import wave
from array import array
from dataclasses import dataclass
from typing import Any

# Un bloque más corto que esto se graba junto al siguiente (el último, con el anterior).
MINIMO_PALABRAS_PARTE = 20
PATRON_PARTE = re.compile(r"^(E\d{2})-(\d{1,2})$")

# Unión: la voz se busca en ventanas de 20 ms; un tramo cuenta si dura 160 ms o más
# (el clic de la tecla al parar no llega). Entre sílabas la voz cae un instante bajo el
# umbral: los cortes de hasta 240 ms no parten el tramo. Si no, un final dicho deprisa
# («…y cincuenta y tres») no sumaba 160 ms seguidos y se recortaba.
_VENTANA = 0.02
_TRAMO_MINIMO = 0.16
_CORTE_ENTRE_SILABAS = 0.24
_UMBRAL_MINIMO = 200
_VECES_RUIDO = 4
_ANTES_DE_LA_VOZ = 0.3
_DESPUES_DE_LA_VOZ = 0.4
# Entre dos partes: ruido de sala sacado del silencio con el que empieza cada parte.
_HUECO = 0.6
_RUIDO_DESDE = 0.3


def textos_de_escena(escena: dict[str, Any]) -> list[str]:
    cues = escena.get("cues")
    if not isinstance(cues, list):
        return []
    return [
        cue["texto"]
        for cue in cues
        if isinstance(cue, dict) and isinstance(cue.get("texto"), str)
    ]


def partes_de(textos: list[str]) -> list[tuple[int, int]]:
    """Rangos ``[desde, hasta)`` de bloques de cada parte; vacío si sale una sola."""
    grupos: list[list[int]] = []
    for indice in range(len(textos)):
        if grupos and _palabras(textos, grupos[-1]) < MINIMO_PALABRAS_PARTE:
            grupos[-1].append(indice)
        else:
            grupos.append([indice])
    if len(grupos) > 1 and _palabras(textos, grupos[-1]) < MINIMO_PALABRAS_PARTE:
        grupos[-2].extend(grupos.pop())
    if len(grupos) < 2:
        return []
    return [(grupo[0], grupo[-1] + 1) for grupo in grupos]


def _palabras(textos: list[str], grupo: list[int]) -> int:
    return sum(len(textos[indice].split()) for indice in grupo)


def separar_id(escena: str) -> tuple[str, int | None]:
    """``E07-2`` → (``E07``, 2); ``E07`` → (``E07``, None)."""
    coincidencia = PATRON_PARTE.fullmatch(escena)
    if coincidencia is None:
        return escena, None
    return coincidencia.group(1), int(coincidencia.group(2))


def nombre_parte(escena: str, numero: int, total: int) -> str:
    # El total va en el nombre: si al editar textos cambia el número de partes,
    # las grabadas con el reparto anterior dejan de contar.
    return f"{escena}-{numero}de{total}.wav"


# ---------- unión ----------


@dataclass(frozen=True)
class _Audio:
    muestras: array
    frecuencia: int


def unir_partes(wavs: list[bytes]) -> bytes:
    """Une las partes (WAV de 16 bits) en un WAV mono a la frecuencia de la primera."""
    if not wavs:
        raise ValueError("No hay partes que unir")
    audios = [_leer_wav(datos) for datos in wavs]
    frecuencia = audios[0].frecuencia
    unida = array("h")
    for numero, audio in enumerate(audios):
        muestras = _remuestrear(audio, frecuencia)
        voz = _tramo_de_voz(muestras, frecuencia)
        if numero:
            unida.extend(_hueco(muestras, frecuencia, voz))
        unida.extend(_recortar(muestras, frecuencia, voz, conservar_inicio=numero == 0))
    return _escribir_wav(unida, frecuencia)


def validar_parte(datos: bytes) -> None:
    """Lanza ``ValueError`` si la parte no es un WAV de 16 bits que se pueda unir."""
    _leer_wav(datos)


def _leer_wav(datos: bytes) -> _Audio:
    try:
        with wave.open(io.BytesIO(datos)) as archivo:
            canales = archivo.getnchannels()
            ancho = archivo.getsampwidth()
            frecuencia = archivo.getframerate()
            crudo = archivo.readframes(archivo.getnframes())
    except (wave.Error, EOFError) as error:
        raise ValueError("La parte no es un WAV válido") from error
    if ancho != 2:
        raise ValueError("La parte no es un WAV de 16 bits")
    muestras = array("h")
    muestras.frombytes(crudo[: len(crudo) - len(crudo) % 2])
    if sys.byteorder == "big":
        muestras.byteswap()
    if canales > 1:
        muestras = array(
            "h",
            (
                sum(muestras[i : i + canales]) // canales
                for i in range(0, len(muestras) - canales + 1, canales)
            ),
        )
    return _Audio(muestras, frecuencia)


def _remuestrear(audio: _Audio, destino: int) -> array:
    """Interpolación lineal: basta para voz que después se vuelve a procesar."""
    origen = audio.frecuencia
    muestras = audio.muestras
    if origen == destino or not muestras:
        return muestras
    largo = len(muestras)
    paso = origen / destino
    salida = array("h", bytes(2 * int(largo / paso)))
    for i in range(len(salida)):
        posicion = i * paso
        j = int(posicion)
        siguiente = muestras[j + 1] if j + 1 < largo else muestras[j]
        salida[i] = int(muestras[j] + (siguiente - muestras[j]) * (posicion - j))
    return salida


def _tramo_de_voz(muestras: array, frecuencia: int) -> tuple[int, int] | None:
    """Primera y última muestra con voz, o None si la parte es solo silencio."""
    ventana = max(1, round(frecuencia * _VENTANA))
    energias = [
        math.sqrt(math.sumprod(trozo, trozo) / len(trozo))
        for trozo in (
            muestras[i : i + ventana] for i in range(0, len(muestras), ventana)
        )
    ]
    if not energias:
        return None
    ruido = sorted(energias)[len(energias) // 10]
    umbral = max(_UMBRAL_MINIMO, ruido * _VECES_RUIDO)
    voz = _sin_cortes_entre_silabas([energia > umbral for energia in energias])
    minimo = math.ceil(_TRAMO_MINIMO / _VENTANA)
    tramos: list[tuple[int, int]] = []
    inicio: int | None = None
    for indice, hay_voz in enumerate([*voz, False]):
        if hay_voz:
            inicio = indice if inicio is None else inicio
            continue
        if inicio is not None and indice - inicio >= minimo:
            tramos.append((inicio, indice))
        inicio = None
    if not tramos:
        return None
    return tramos[0][0] * ventana, min(len(muestras), tramos[-1][1] * ventana)


def _sin_cortes_entre_silabas(voz: list[bool]) -> list[bool]:
    """Rellena los cortes cortos entre dos ventanas con voz (ver ``_CORTE_ENTRE_SILABAS``)."""
    maximo = round(_CORTE_ENTRE_SILABAS / _VENTANA)
    rellena = list(voz)
    anterior: int | None = None
    for indice, hay_voz in enumerate(voz):
        if not hay_voz:
            continue
        if anterior is not None and indice - anterior - 1 <= maximo:
            rellena[anterior + 1 : indice] = [True] * (indice - anterior - 1)
        anterior = indice
    return rellena


def _recortar(
    muestras: array,
    frecuencia: int,
    voz: tuple[int, int] | None,
    *,
    conservar_inicio: bool,
) -> array:
    # Sin voz detectable se deja entera: mejor sobra silencio que perder una palabra.
    if voz is None:
        return muestras
    desde = (
        0 if conservar_inicio else max(0, voz[0] - round(_ANTES_DE_LA_VOZ * frecuencia))
    )
    hasta = min(len(muestras), voz[1] + round(_DESPUES_DE_LA_VOZ * frecuencia))
    return muestras[desde:hasta]


def _hueco(muestras: array, frecuencia: int, voz: tuple[int, int] | None) -> array:
    desde = round(_RUIDO_DESDE * frecuencia)
    hasta = desde + round(_HUECO * frecuencia)
    if (voz is None or voz[0] >= hasta) and len(muestras) >= hasta:
        return muestras[desde:hasta]
    return array("h", bytes(2 * (hasta - desde)))


def _escribir_wav(muestras: array, frecuencia: int) -> bytes:
    if sys.byteorder == "big":
        muestras = array("h", muestras)
        muestras.byteswap()
    salida = io.BytesIO()
    with wave.open(salida, "wb") as archivo:
        archivo.setnchannels(1)
        archivo.setsampwidth(2)
        archivo.setframerate(frecuencia)
        archivo.writeframes(muestras.tobytes())
    return salida.getvalue()

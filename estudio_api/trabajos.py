import codecs
import errno
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import threading
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep
from typing import Literal

from pydantic import BaseModel

from estudio_api.decisiones import abrir_bd

logger = logging.getLogger(__name__)

_BLOQUEO = threading.Lock()
_HILOS: dict[int, threading.Thread] = {}
# Una operación síncrona (colocar las tomas) que ocupa el hueco de los trabajos.
_OCUPADO_SIN_TRABAJO = False

PROGRESO_REMOTION = re.compile(r"(\d+)/(\d+)")
PROGRESO_HERRAMIENTA = re.compile(r"^PROGRESO (\d+)/(\d+)$")

TIEMPO_MAXIMO_RENDER = 2 * 60 * 60
_GRACIA_TERMINAR = 10
_ESPERA_HILOS_AL_APAGAR = 5
_VARIABLES_ENTORNO = ("PATH", "HOME", "TMPDIR", "LANG", "USER", "NODE_ENV")


@dataclass(frozen=True)
class Mensajes:
    codigo: str
    arranque: str
    guardado: str
    tiempo: str


MENSAJES_REMOTION = Mensajes(
    codigo="Remotion terminó con el código {codigo}",
    arranque="No se pudo arrancar la herramienta",
    guardado="No se pudo guardar el resultado",
    tiempo="El trabajo ha tardado demasiado y se ha cancelado",
)
MENSAJES_HERRAMIENTA = Mensajes(
    codigo="La herramienta terminó con el código {codigo}",
    arranque="No se pudo arrancar la herramienta",
    guardado="No se pudo guardar el resultado",
    tiempo="El trabajo ha tardado demasiado y se ha cancelado",
)
MENSAJES_PREVIA = Mensajes(
    codigo="Remotion terminó con el código {codigo}",
    arranque="No se pudo arrancar el render",
    guardado="No se pudo guardar la vista previa",
    tiempo="La vista previa ha tardado demasiado y se ha cancelado",
)

# Mensajes comunes: el detalle técnico (excepción y rutas) solo va al log.
ERROR_INTERRUMPIDO = "El trabajo se ha interrumpido al cerrar la API"
ERROR_CANCELADO = "Cancelado"
ERROR_SIN_PISAR = "Ya existe una versión con ese número; vuelve a lanzarlo"
# Errores con los que un sistema de archivos dice que no admite enlaces duros
# (exFAT en macOS: ENOTSUP; FAT en Linux: EPERM).
_ERRNOS_SIN_ENLACES_DUROS = frozenset({errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM})


@dataclass(frozen=True)
class PlanTrabajo:
    accion: str
    objetivo: str | None
    comando: list[str]
    cwd: Path
    temporal: Path | None = None
    destino: Path | None = None
    copia: Path | None = None
    instalar: Literal["reemplazar", "sin_pisar", "archivar"] = "reemplazar"
    entorno: Mapping[str, str] = field(default_factory=dict)
    patron_progreso: re.Pattern[str] = PROGRESO_REMOTION
    tiempo_maximo: float = TIEMPO_MAXIMO_RENDER
    mensajes: Mensajes = MENSAJES_REMOTION
    # Prepara la carpeta del resultado y quita el temporal que hubiera. Se
    # ejecuta dentro de ``lanzar`` con el trabajo ya reservado, así que no
    # crea ni borra nada si se va a responder «Ya hay un trabajo en marcha».
    # Si lanza una excepción, no se registra el trabajo y la excepción llega
    # a quien llamó a ``lanzar``.
    preparar: Callable[[], None] | None = field(
        default=None,
        compare=False,
        repr=False,
    )


@dataclass
class _EnCurso:
    """Render en marcha en este proceso, con lo necesario para pararlo."""

    bd_ruta: Path
    temporal: Path | None
    proceso: subprocess.Popen[bytes] | None = None
    # None mientras corre; después indica cómo acaba. Solo se cambia con el
    # cerrojo para que cancelar, el temporizador y el apagado no compitan.
    motivo: Literal["tiempo", "apagado", "cancelado", "fin"] | None = None
    cerrojo: threading.Lock = field(default_factory=threading.Lock)


_EN_CURSO: dict[int, _EnCurso] = {}


class Trabajo(BaseModel):
    id: int
    accion: str
    curso: str | None
    numero: int | None
    objetivo: str | None
    estado: Literal["en_marcha", "hecho", "error", "interrumpido", "cancelado"]
    progreso: float
    inicio: datetime
    fin: datetime | None
    error: str | None


class TrabajoEnMarcha(Exception):
    pass


def _ahora() -> str:
    return datetime.now().astimezone().isoformat()


def _desde_fila(fila: sqlite3.Row | tuple) -> Trabajo:
    return Trabajo(
        id=fila[0],
        accion=fila[1],
        curso=fila[2],
        numero=fila[3],
        objetivo=fila[4],
        estado=fila[5],
        progreso=fila[6],
        inicio=fila[7],
        fin=fila[8],
        error=fila[9],
    )


def leer_trabajo(bd: sqlite3.Connection, id: int) -> Trabajo | None:
    fila = bd.execute(
        """
        SELECT id, accion, curso, numero, objetivo, estado, progreso,
               inicio, fin, error
        FROM trabajo
        WHERE id = ?
        """,
        (id,),
    ).fetchone()
    return _desde_fila(fila) if fila is not None else None


def ultimo_trabajo(
    bd: sqlite3.Connection,
    accion: str,
    curso: str | None,
    numero: int | None,
    objetivo: str | None = None,
) -> Trabajo | None:
    fila = bd.execute(
        """
        SELECT id, accion, curso, numero, objetivo, estado, progreso,
               inicio, fin, error
        FROM trabajo
        WHERE accion = ? AND curso IS ? AND numero IS ? AND objetivo IS ?
        ORDER BY id DESC
        LIMIT 1
        """,
        (accion, curso, numero, objetivo),
    ).fetchone()
    return _desde_fila(fila) if fila is not None else None


def hay_trabajo_en_leccion(
    bd: sqlite3.Connection,
    curso: str,
    numero: int,
    acciones: Collection[str],
) -> bool:
    """Indica si hay un trabajo ``en_marcha`` de alguna de ``acciones`` en la lección."""
    filas = bd.execute(
        """
        SELECT accion
        FROM trabajo
        WHERE estado = 'en_marcha' AND curso = ? AND numero = ?
        """,
        (curso, numero),
    ).fetchall()
    return any(fila[0] in acciones for fila in filas)


def listar_trabajos(bd: sqlite3.Connection, limite: int) -> list[Trabajo]:
    filas = bd.execute(
        """
        SELECT id, accion, curso, numero, objetivo, estado, progreso,
               inicio, fin, error
        FROM trabajo
        ORDER BY id DESC
        LIMIT ?
        """,
        (limite,),
    ).fetchall()
    return [_desde_fila(fila) for fila in filas]


def _guardar_avance(
    bd_ruta: Path, trabajo_id: int, progreso: float, registro: list[str]
) -> None:
    with closing(abrir_bd(bd_ruta)) as bd, bd:
        bd.execute(
            "UPDATE trabajo SET progreso = ?, registro = ? WHERE id = ?",
            (progreso, json.dumps(registro, ensure_ascii=False), trabajo_id),
        )


def _finalizar(
    bd_ruta: Path,
    trabajo_id: int,
    estado: Literal["hecho", "error", "cancelado"],
    progreso: float,
    registro: list[str],
    error: str | None,
) -> None:
    with closing(abrir_bd(bd_ruta)) as bd, bd:
        bd.execute(
            """
            UPDATE trabajo
            SET estado = ?, progreso = ?, fin = ?, error = ?, registro = ?
            WHERE id = ? AND estado = 'en_marcha'
            """,
            (
                estado,
                progreso,
                _ahora(),
                error,
                json.dumps(registro, ensure_ascii=False),
                trabajo_id,
            ),
        )


def _finalizar_con_reintento(
    bd_ruta: Path,
    trabajo_id: int,
    estado: Literal["hecho", "error", "cancelado"],
    progreso: float,
    registro: list[str],
    error: str | None,
) -> bool:
    for intento in range(2):
        try:
            _finalizar(
                bd_ruta,
                trabajo_id,
                estado,
                progreso,
                registro,
                error,
            )
            return True
        except Exception:
            if intento == 0:
                logger.warning(
                    "No se pudo finalizar el trabajo %s; se reintentará",
                    trabajo_id,
                    exc_info=True,
                )
            else:
                logger.exception(
                    "No se pudo finalizar el trabajo %s tras reintentarlo",
                    trabajo_id,
                )
    return False


def _borrar_temporal(temporal: Path | None) -> None:
    if temporal is not None:
        temporal.unlink(missing_ok=True)


def _borrar_temporal_sin_fallar(temporal: Path | None, trabajo_id: int) -> None:
    try:
        _borrar_temporal(temporal)
    except OSError:
        logger.exception("No se pudo borrar el temporal del trabajo %s", trabajo_id)


def _entorno_render() -> dict[str, str]:
    return {
        nombre: os.environ[nombre]
        for nombre in _VARIABLES_ENTORNO
        if nombre in os.environ
    }


def _senal_al_grupo(pgid: int, senal: int) -> bool:
    try:
        os.killpg(pgid, senal)
    except ProcessLookupError:
        return False
    except PermissionError:
        logger.warning("Sin permiso para enviar %s al grupo %s", senal, pgid)
        return False
    return True


def _terminar_grupo(
    proceso: subprocess.Popen[bytes], gracia: float | None = None
) -> None:
    """SIGTERM al grupo del render y, si sigue vivo tras la gracia, SIGKILL.

    Con ``start_new_session`` el pid del proceso es también el id de su grupo,
    así que llega a npx, Node y Chromium aunque el hijo directo ya no exista.
    """
    pgid = proceso.pid
    if not _senal_al_grupo(pgid, signal.SIGTERM):
        return
    limite = monotonic() + (_GRACIA_TERMINAR if gracia is None else gracia)
    while monotonic() < limite:
        proceso.poll()
        if not _senal_al_grupo(pgid, 0):
            return
        sleep(0.05)
    _senal_al_grupo(pgid, signal.SIGKILL)
    proceso.poll()


def _vencer_tiempo(en_curso: _EnCurso, trabajo_id: int) -> None:
    with en_curso.cerrojo:
        if en_curso.motivo is not None or en_curso.proceso is None:
            return
        en_curso.motivo = "tiempo"
        proceso = en_curso.proceso
    logger.warning("El trabajo %s ha superado el tiempo máximo", trabajo_id)
    _terminar_grupo(proceso)


def _incorporar_linea(
    linea: str,
    registro: list[str],
    progreso: float,
    *,
    patron_progreso: re.Pattern[str] = PROGRESO_REMOTION,
    reescribir: bool = False,
) -> float:
    if not linea:
        return progreso
    if reescribir and registro:
        registro[-1] = linea[:500]
    else:
        registro.append(linea[:500])
    del registro[:-40]
    for coincidencia in patron_progreso.finditer(linea.strip()):
        actual = int(coincidencia.group(1))
        total = int(coincidencia.group(2))
        if total > 0:
            progreso = min(1.0, max(0.0, actual / total))
    return progreso


def _marca_archivo() -> str:
    return datetime.now().strftime("%Y%m%dT%H%M%S%f")


class _InstalacionInsegura(OSError):
    """El temporal, el destino o ``anteriores/`` no son lo que deben ser."""


def _lstat_o_none(ruta: Path) -> os.stat_result | None:
    try:
        return os.lstat(ruta)
    except FileNotFoundError:
        return None


def _exigir_temporal_regular(temporal: Path) -> None:
    datos = _lstat_o_none(temporal)
    if datos is None or not stat.S_ISREG(datos.st_mode):
        raise _InstalacionInsegura("El temporal no es un archivo regular")


def _destino_actual(destino: Path) -> os.stat_result | None:
    """``lstat`` del destino; un enlace o algo que no es un archivo se rechaza."""
    datos = _lstat_o_none(destino)
    if datos is not None and not stat.S_ISREG(datos.st_mode):
        raise _InstalacionInsegura("El destino no es un archivo regular")
    return datos


def _carpeta_anteriores(destino: Path) -> Path:
    anteriores = destino.parent / "anteriores"
    datos = _lstat_o_none(anteriores)
    if datos is None:
        anteriores.mkdir()
        datos = os.lstat(anteriores)
    if not stat.S_ISDIR(datos.st_mode):
        raise _InstalacionInsegura("anteriores no es un directorio real")
    return anteriores


def _ruta_archivada(destino: Path) -> Path:
    anteriores = _carpeta_anteriores(destino)
    base = f"{destino.stem}-{_marca_archivo()}"
    indice = 1
    while True:
        sufijo = "" if indice == 1 else f"-{indice}"
        candidata = anteriores / f"{base}{sufijo}{destino.suffix}"
        if not os.path.lexists(candidata):
            return candidata
        indice += 1


def instalar_archivando(temporal: Path, destino: Path) -> Path | None:
    """Instala ``temporal`` en ``destino``; devuelve dónde quedó el anterior."""
    destino_existente = _destino_actual(destino)
    if destino_existente is None:
        os.replace(temporal, destino)
        return None
    archivado = _ruta_archivada(destino)
    os.replace(destino, archivado)
    try:
        os.replace(temporal, destino)
    except OSError:
        try:
            os.replace(archivado, destino)
        except OSError:
            logger.critical(
                "No se pudo restaurar el resultado anterior tras fallar la instalación",
                exc_info=True,
            )
        raise
    return archivado


def _instalar_resultado(plan: PlanTrabajo, trabajo_id: int) -> None:
    """Instala el temporal en su destino sin seguir enlaces simbólicos.

    El temporal tiene que ser un archivo regular y el destino, si existe,
    también; ``anteriores/`` tiene que ser un directorio real. Si algo no
    cuadra no se mueve ni se pisa nada.
    """
    temporal = plan.temporal
    destino = plan.destino
    if temporal is None or destino is None:
        return
    _exigir_temporal_regular(temporal)
    _destino_actual(destino)
    if plan.instalar == "reemplazar":
        os.replace(temporal, destino)
        return
    if plan.instalar == "sin_pisar":
        _instalar_sin_pisar(temporal, destino, trabajo_id)
        return

    instalar_archivando(temporal, destino)


def _instalar_sin_pisar(temporal: Path, destino: Path, trabajo_id: int) -> None:
    """Instala sin pisar un destino que ya exista (``FileExistsError`` si existe).

    Con un enlace duro es atómico. Los discos que no los admiten (exFAT, como el
    disco externo de los cursos) reservan el nombre y mueven el temporal encima.
    """
    try:
        os.link(temporal, destino, follow_symlinks=False)
    except OSError as error:
        if error.errno not in _ERRNOS_SIN_ENLACES_DUROS:
            raise
        _reservar_y_mover(temporal, destino)
        return
    _borrar_temporal_sin_fallar(temporal, trabajo_id)


def _reservar_y_mover(temporal: Path, destino: Path) -> None:
    """Reserva ``destino`` con ``O_EXCL`` y mueve el temporal sobre la reserva.

    ``O_CREAT | O_EXCL`` falla si el destino existe, también si es un enlace,
    así que nunca se pisa nada ajeno. Si el movimiento falla, la reserva vacía
    se quita para no dejar una versión vacía.
    """
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    os.close(os.open(destino, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600))
    try:
        os.replace(temporal, destino)
    except OSError:
        destino.unlink(missing_ok=True)
        raise


def _temporal_copia(copia: Path) -> Path:
    return copia.with_name(f".{copia.stem}.copiando{copia.suffix}")


def _copiar_resultado(origen: Path, temporal: Path) -> None:
    """Copia un resultado regular a un temporal nuevo sin seguir enlaces."""
    temporal.unlink(missing_ok=True)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    descriptor_origen = os.open(origen, os.O_RDONLY | nofollow)
    try:
        if not stat.S_ISREG(os.fstat(descriptor_origen).st_mode):
            raise _InstalacionInsegura("El resultado no es un archivo regular")
        descriptor_temporal = os.open(
            temporal,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
            0o600,
        )
        try:
            with (
                os.fdopen(descriptor_origen, "rb") as fuente,
                os.fdopen(descriptor_temporal, "wb") as salida,
            ):
                descriptor_origen = -1
                descriptor_temporal = -1
                shutil.copyfileobj(fuente, salida)
                salida.flush()
                os.fsync(salida.fileno())
        finally:
            if descriptor_temporal >= 0:
                os.close(descriptor_temporal)
    finally:
        if descriptor_origen >= 0:
            os.close(descriptor_origen)


def _guardar_copia(plan: PlanTrabajo) -> None:
    """Guarda la copia durable del resultado.

    Un apagado del proceso a mitad de la copia puede dejar
    ``.<escena>.copiando.mov``. La preparación del siguiente ``mejorar-toma``
    de esa escena elimina ese temporal antes de lanzar la herramienta.
    """
    copia = plan.copia
    if copia is None:
        return
    if plan.destino is None:
        raise _InstalacionInsegura("La copia no tiene un resultado de origen")
    temporal = _temporal_copia(copia)
    try:
        _copiar_resultado(plan.destino, temporal)
        _exigir_temporal_regular(temporal)
        instalar_archivando(temporal, copia)
    except BaseException:
        temporal.unlink(missing_ok=True)
        raise


@dataclass
class _Ejecucion:
    """Un trabajo mientras corre en su hilo: lo que acumula y cómo cerrarlo.

    El avance y el registro viven aquí, y no en variables de cada fase, para
    que un fallo inesperado en cualquier punto guarde lo acumulado hasta él.
    """

    bd_ruta: Path
    trabajo_id: int
    plan: PlanTrabajo
    en_curso: _EnCurso
    registro: list[str] = field(default_factory=list)
    progreso: float = 0.0
    proceso: subprocess.Popen[bytes] | None = None
    temporizador: threading.Timer | None = None

    def borrar_temporal(self) -> None:
        _borrar_temporal_sin_fallar(self.plan.temporal, self.trabajo_id)

    def finalizar(
        self, estado: Literal["hecho", "error", "cancelado"], error: str | None
    ) -> None:
        _finalizar_con_reintento(
            self.bd_ruta,
            self.trabajo_id,
            estado,
            self.progreso,
            self.registro,
            error,
        )


@dataclass
class _LineaPendiente:
    """Texto de la salida que aún no ha terminado en ``\\r`` ni en ``\\n``."""

    texto: str = ""
    reescribir: bool = False


def _arrancar_proceso(ejecucion: _Ejecucion) -> subprocess.Popen[bytes] | None:
    """Lanza el proceso del plan; ``None`` si el trabajo ya quedó cerrado."""
    en_curso = ejecucion.en_curso
    plan = ejecucion.plan
    with en_curso.cerrojo:
        if en_curso.motivo is not None:
            # Cancelar o apagar pudo adelantarse al arranque del proceso.
            motivo_inicial = en_curso.motivo
            ejecucion.borrar_temporal()
            if motivo_inicial == "cancelado":
                ejecucion.finalizar("cancelado", ERROR_CANCELADO)
            return None
        try:
            proceso = subprocess.Popen(
                list(plan.comando),
                cwd=plan.cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                shell=False,
                start_new_session=True,
                env=_entorno_render() | dict(plan.entorno),
            )
        except OSError:
            en_curso.motivo = "fin"
            logger.exception("No se pudo arrancar el trabajo %s", ejecucion.trabajo_id)
            ejecucion.borrar_temporal()
            ejecucion.finalizar("error", plan.mensajes.arranque)
            return None
        ejecucion.proceso = proceso
        en_curso.proceso = proceso
    return proceso


def _arrancar_temporizador(ejecucion: _Ejecucion) -> threading.Timer:
    ejecucion.temporizador = threading.Timer(
        ejecucion.plan.tiempo_maximo,
        _vencer_tiempo,
        args=(ejecucion.en_curso, ejecucion.trabajo_id),
    )
    ejecucion.temporizador.daemon = True
    ejecucion.temporizador.start()
    return ejecucion.temporizador


def _incorporar_pendiente(ejecucion: _Ejecucion, pendiente: _LineaPendiente) -> None:
    ejecucion.progreso = _incorporar_linea(
        pendiente.texto,
        ejecucion.registro,
        ejecucion.progreso,
        patron_progreso=ejecucion.plan.patron_progreso,
        reescribir=pendiente.reescribir,
    )


def _incorporar_texto(
    ejecucion: _Ejecucion, pendiente: _LineaPendiente, texto: str
) -> None:
    for caracter in texto:
        if caracter == "\r":
            tenia_pendiente = bool(pendiente.texto)
            _incorporar_pendiente(ejecucion, pendiente)
            pendiente.texto = ""
            pendiente.reescribir = pendiente.reescribir or tenia_pendiente
        elif caracter == "\n":
            _incorporar_pendiente(ejecucion, pendiente)
            pendiente.texto = ""
            pendiente.reescribir = False
        elif len(pendiente.texto) < 500:
            pendiente.texto += caracter


def _leer_salida(ejecucion: _Ejecucion, proceso: subprocess.Popen[bytes]) -> None:
    """Lee la salida hasta que se cierra y guarda el avance como mucho cada segundo."""
    assert proceso.stdout is not None
    pendiente = _LineaPendiente()
    ultima_escritura = monotonic()
    decodificador = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        while trozo := proceso.stdout.read1(4096):
            _incorporar_texto(ejecucion, pendiente, decodificador.decode(trozo))
            ahora = monotonic()
            if ahora - ultima_escritura >= 1:
                try:
                    _guardar_avance(
                        ejecucion.bd_ruta,
                        ejecucion.trabajo_id,
                        ejecucion.progreso,
                        ejecucion.registro,
                    )
                except Exception:  # noqa: BLE001 -- el avance no debe abortar el render
                    logger.warning(
                        "No se pudo guardar el avance del trabajo %s",
                        ejecucion.trabajo_id,
                    )
                else:
                    ultima_escritura = ahora
        _incorporar_texto(ejecucion, pendiente, decodificador.decode(b"", final=True))
    finally:
        proceso.stdout.close()

    if pendiente.texto:
        _incorporar_pendiente(ejecucion, pendiente)


def _fijar_motivo_final(
    en_curso: _EnCurso,
) -> Literal["tiempo", "apagado", "cancelado", "fin"]:
    with en_curso.cerrojo:
        if en_curso.motivo is None:
            en_curso.motivo = "fin"
        return en_curso.motivo


def _cerrar_sin_resultado(
    ejecucion: _Ejecucion,
    proceso: subprocess.Popen[bytes],
    temporizador: threading.Timer,
    motivo: Literal["tiempo", "apagado", "cancelado", "fin"],
    codigo: int,
) -> None:
    """Cierra un trabajo parado (apagado, tiempo, cancelado) o que terminó mal."""
    if motivo == "apagado":
        # El apagado ya ha marcado el trabajo como interrumpido.
        ejecucion.borrar_temporal()
        return
    if motivo == "tiempo":
        # Se espera a que el grupo muera antes de borrar lo que escribía.
        temporizador.join()
        ejecucion.borrar_temporal()
        ejecucion.finalizar("error", ejecucion.plan.mensajes.tiempo)
        return
    if motivo == "cancelado":
        # El líder puede haber muerto antes que un descendiente que no
        # hereda stdout. No se borra ni se finaliza hasta parar el grupo.
        _terminar_grupo(proceso)
        ejecucion.borrar_temporal()
        ejecucion.finalizar("cancelado", ERROR_CANCELADO)
        return
    ejecucion.borrar_temporal()
    ejecucion.finalizar("error", ejecucion.plan.mensajes.codigo.format(codigo=codigo))


def _instalar_y_finalizar(ejecucion: _Ejecucion) -> None:
    plan = ejecucion.plan
    trabajo_id = ejecucion.trabajo_id
    try:
        _instalar_resultado(plan, trabajo_id)
        _guardar_copia(plan)
    except OSError as error:
        if plan.instalar == "sin_pisar" and isinstance(error, FileExistsError):
            logger.warning("El destino del trabajo %s ya existe", trabajo_id)
            mensaje = ERROR_SIN_PISAR
        else:
            logger.exception(
                "No se pudo instalar el resultado del trabajo %s", trabajo_id
            )
            mensaje = plan.mensajes.guardado
        ejecucion.borrar_temporal()
        ejecucion.finalizar("error", mensaje)
        return
    ejecucion.finalizar("hecho", None)


def _cerrar_tras_fallo_inesperado(ejecucion: _Ejecucion) -> None:
    """Para el grupo si sigue vivo, borra el temporal y guarda cómo acaba."""
    en_curso = ejecucion.en_curso
    with en_curso.cerrojo:
        motivo = en_curso.motivo
        en_curso.motivo = en_curso.motivo or "fin"
    proceso = ejecucion.proceso
    if proceso is not None and (motivo == "cancelado" or proceso.poll() is None):
        _terminar_grupo(proceso)
        proceso.wait()
    ejecucion.borrar_temporal()
    if motivo == "cancelado":
        ejecucion.finalizar("cancelado", ERROR_CANCELADO)
    elif motivo != "apagado":
        ejecucion.finalizar("error", ejecucion.plan.mensajes.guardado)


def _ejecutar(bd_ruta: Path, trabajo_id: int, plan: PlanTrabajo) -> None:
    with _BLOQUEO:
        # ``lanzar`` lo registra siempre antes de arrancar el hilo.
        en_curso = _EN_CURSO[trabajo_id]
    ejecucion = _Ejecucion(bd_ruta, trabajo_id, plan, en_curso)
    try:
        proceso = _arrancar_proceso(ejecucion)
        if proceso is None:
            return
        temporizador = _arrancar_temporizador(ejecucion)
        _leer_salida(ejecucion, proceso)
        codigo = proceso.wait()
        temporizador.cancel()
        motivo = _fijar_motivo_final(en_curso)
        if motivo != "fin" or codigo != 0:
            _cerrar_sin_resultado(ejecucion, proceso, temporizador, motivo, codigo)
            return
        _instalar_y_finalizar(ejecucion)
    except Exception:
        logger.exception("Fallo inesperado en el trabajo %s", trabajo_id)
        _cerrar_tras_fallo_inesperado(ejecucion)
    finally:
        if ejecucion.temporizador is not None:
            ejecucion.temporizador.cancel()


def _ejecutar_y_olvidar(
    bd_ruta: Path,
    trabajo_id: int,
    plan: PlanTrabajo,
) -> None:
    try:
        _ejecutar(bd_ruta, trabajo_id, plan)
    finally:
        with _BLOQUEO:
            _HILOS.pop(trabajo_id, None)
            _EN_CURSO.pop(trabajo_id, None)


def lanzar(
    bd_ruta: Path,
    curso: str | None,
    numero: int | None,
    plan: PlanTrabajo,
) -> Trabajo:
    reciclados: list[tuple[int, str | None]] = []
    with _BLOQUEO, closing(abrir_bd(bd_ruta)) as bd:
        aislamiento_anterior = bd.isolation_level
        bd.isolation_level = None
        try:
            bd.execute("BEGIN IMMEDIATE")
            en_marcha = bd.execute(
                "SELECT id, temporal FROM trabajo WHERE estado = 'en_marcha'"
            ).fetchall()
            if _OCUPADO_SIN_TRABAJO or any(
                (hilo := _HILOS.get(fila[0])) is not None and hilo.is_alive()
                for fila in en_marcha
            ):
                raise TrabajoEnMarcha
            if plan.preparar is not None:
                plan.preparar()
            if en_marcha:
                bd.executemany(
                    """
                    UPDATE trabajo
                    SET estado = 'interrumpido', fin = ?, error = ?
                    WHERE id = ? AND estado = 'en_marcha'
                    """,
                    [(_ahora(), ERROR_INTERRUMPIDO, fila[0]) for fila in en_marcha],
                )
                reciclados = [(fila[0], fila[1]) for fila in en_marcha]
            cursor = bd.execute(
                """
                INSERT INTO trabajo
                    (accion, curso, numero, objetivo, estado, inicio, temporal)
                VALUES (?, ?, ?, ?, 'en_marcha', ?, ?)
                """,
                (
                    plan.accion,
                    curso,
                    numero,
                    plan.objetivo,
                    _ahora(),
                    str(plan.temporal) if plan.temporal is not None else None,
                ),
            )
            trabajo_id = cursor.lastrowid
            assert trabajo_id is not None
            bd.execute("COMMIT")
        except Exception:
            if bd.in_transaction:
                bd.execute("ROLLBACK")
            raise
        finally:
            bd.isolation_level = aislamiento_anterior

        for reciclado_id, temporal_reciclado in reciclados:
            if temporal_reciclado is not None:
                _borrar_temporal_sin_fallar(Path(temporal_reciclado), reciclado_id)

        trabajo = leer_trabajo(bd, trabajo_id)
        assert trabajo is not None
        hilo = threading.Thread(
            target=_ejecutar_y_olvidar,
            args=(bd_ruta, trabajo_id, plan),
            daemon=True,
            name=f"trabajo-{trabajo_id}",
        )
        _HILOS[trabajo_id] = hilo
        _EN_CURSO[trabajo_id] = _EnCurso(
            bd_ruta=bd_ruta,
            temporal=plan.temporal,
        )
        try:
            hilo.start()
        except Exception:
            logger.exception("No se pudo iniciar el hilo del trabajo %s", trabajo_id)
            _HILOS.pop(trabajo_id, None)
            _EN_CURSO.pop(trabajo_id, None)
            _borrar_temporal_sin_fallar(plan.temporal, trabajo_id)
            _finalizar_con_reintento(
                bd_ruta,
                trabajo_id,
                "error",
                0.0,
                [],
                plan.mensajes.arranque,
            )
            fallido = leer_trabajo(bd, trabajo_id)
            assert fallido is not None
            return fallido
        return trabajo


@contextmanager
def ocupar_sin_trabajo() -> Iterator[None]:
    """Ocupa el hueco de los trabajos durante una operación síncrona.

    Mientras dura, ``lanzar`` responde ``TrabajoEnMarcha``; y no se puede
    ocupar si ya hay un trabajo vivo u otra operación ocupándolo.
    """
    global _OCUPADO_SIN_TRABAJO
    with _BLOQUEO:
        if _OCUPADO_SIN_TRABAJO or any(hilo.is_alive() for hilo in _HILOS.values()):
            raise TrabajoEnMarcha
        _OCUPADO_SIN_TRABAJO = True
    try:
        yield
    finally:
        with _BLOQUEO:
            _OCUPADO_SIN_TRABAJO = False


def cancelar(bd_ruta: Path, id: int) -> Trabajo | None:
    with _BLOQUEO:
        en_curso = _EN_CURSO.get(id)
        hilo = _HILOS.get(id)
    if (
        en_curso is None
        or hilo is None
        or en_curso.bd_ruta != bd_ruta
        or not hilo.is_alive()
    ):
        return None

    with en_curso.cerrojo:
        if en_curso.motivo is None:
            en_curso.motivo = "cancelado"
        proceso = en_curso.proceso if en_curso.motivo == "cancelado" else None

    limite = monotonic() + 15
    if proceso is not None:
        try:
            _terminar_grupo(proceso)
        except Exception:
            logger.exception("No se pudo cancelar el trabajo %s", id)
    hilo.join(max(0.0, limite - monotonic()))

    with closing(abrir_bd(bd_ruta)) as bd:
        return leer_trabajo(bd, id)


def interrumpir_huerfanos(bd: sqlite3.Connection) -> int:
    filas = bd.execute(
        "SELECT id, temporal FROM trabajo WHERE estado = 'en_marcha'"
    ).fetchall()
    if not filas:
        return 0

    ids = [fila[0] for fila in filas]
    with bd:
        bd.executemany(
            """
            UPDATE trabajo
            SET estado = 'interrumpido', fin = ?, error = ?
            WHERE id = ? AND estado = 'en_marcha'
            """,
            [(_ahora(), ERROR_INTERRUMPIDO, trabajo_id) for trabajo_id in ids],
        )
    for trabajo_id, temporal in filas:
        if temporal is None:
            continue
        try:
            Path(temporal).unlink(missing_ok=True)
        except OSError:
            logger.exception(
                "No se pudo borrar el temporal del trabajo interrumpido %s",
                trabajo_id,
            )
    return len(filas)


def _marcar_interrumpido(bd_ruta: Path, trabajo_id: int) -> None:
    try:
        with closing(abrir_bd(bd_ruta)) as bd, bd:
            bd.execute(
                """
                UPDATE trabajo
                SET estado = 'interrumpido', fin = ?, error = ?
                WHERE id = ? AND estado = 'en_marcha'
                """,
                (_ahora(), ERROR_INTERRUMPIDO, trabajo_id),
            )
    except Exception:
        logger.exception("No se pudo marcar interrumpido el trabajo %s", trabajo_id)


def apagar_trabajos(bd_ruta: Path) -> None:
    """Al apagar la API: mata el grupo de cada render de esta base y lo cierra.

    Cada trabajo queda ``interrumpido`` y sin temporal. Un SIGKILL a la API no
    pasa por aquí; ese caso lo recoge ``interrumpir_huerfanos`` al arrancar.
    """
    with _BLOQUEO:
        candidatos = [
            (trabajo_id, en_curso, _HILOS.get(trabajo_id))
            for trabajo_id, en_curso in _EN_CURSO.items()
            if en_curso.bd_ruta == bd_ruta
        ]
    for trabajo_id, en_curso, _ in candidatos:
        with en_curso.cerrojo:
            if en_curso.motivo is None:
                en_curso.motivo = "apagado"
            motivo = en_curso.motivo
            proceso = en_curso.proceso
        if motivo == "fin":
            continue
        if motivo == "apagado":
            _marcar_interrumpido(bd_ruta, trabajo_id)
        if proceso is not None:
            try:
                _terminar_grupo(proceso)
            except Exception:
                logger.exception(
                    "No se pudo parar el render del trabajo %s", trabajo_id
                )
        if motivo == "apagado":
            _borrar_temporal_sin_fallar(en_curso.temporal, trabajo_id)
    for _, _, hilo in candidatos:
        if hilo is not None:
            hilo.join(_ESPERA_HILOS_AL_APAGAR)


def esperar(id: int, timeout: float) -> None:
    with _BLOQUEO:
        hilo = _HILOS.get(id)
    if hilo is not None:
        hilo.join(timeout)

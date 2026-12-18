import re
from datetime import datetime
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, model_validator

HOSTS_PUBLICACION = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "youtu.be",
        "instagram.com",
        "www.instagram.com",
        "tiktok.com",
        "www.tiktok.com",
        # Enlaces cortos: la app de TikTok solo da estos al compartir.
        "vm.tiktok.com",
        "vt.tiktok.com",
        "linkedin.com",
        "www.linkedin.com",
    }
)


# Una lección larga se publica en partes: «leccion» es la parte 1 y las demás son
# «leccion-parte-N» desde la 2. Luego van los reels de salida y los shorts.
PATRON_ID_PIEZA = re.compile(
    r"^(leccion(-parte-([2-9]|[1-9][0-9]+))?|reel-salida(-[1-9][0-9]*)?|short-[1-9][0-9]*)$"
)
# Solo distingue lección de reel o short: los ids ya llegan validados con
# PATRON_ID_PIEZA, que es quien rechaza «leccion-parte-1».
_PATRON_PARTE_LECCION = re.compile(r"leccion(?:-parte-([1-9][0-9]*))?")


def numero_de_parte(identificador: str) -> int | None:
    """Número de parte de una pieza de lección (1 para «leccion»); None si no lo es."""
    coincidencia = _PATRON_PARTE_LECCION.fullmatch(identificador)
    if coincidencia is None:
        return None
    return int(coincidencia.group(1) or 1)


def es_pieza_leccion(identificador: str) -> bool:
    return numero_de_parte(identificador) is not None


class EstadoRed(BaseModel):
    estado: Literal["pendiente", "programado", "publicado"]
    fecha: datetime | None = None
    url: str | None = None

    @model_validator(mode="after")
    def validar_estado(self) -> Self:
        if self.url is not None:
            if any(
                caracter.isspace() or ord(caracter) < 32 or ord(caracter) == 127
                for caracter in self.url
            ):
                raise ValueError("La URL de publicación no es válida")
            try:
                url = urlsplit(self.url)
                puerto = url.port
            except ValueError as error:
                raise ValueError("La URL de publicación no es válida") from error
            if (
                url.scheme != "https"
                or url.hostname not in HOSTS_PUBLICACION
                or url.username is not None
                or url.password is not None
                or puerto is not None
                or url.netloc.endswith(":")
            ):
                raise ValueError("La URL de publicación no está permitida")

        if self.estado == "pendiente":
            if self.fecha is not None or self.url is not None:
                raise ValueError("Un estado pendiente no lleva fecha ni URL")
            return self

        if self.estado == "programado" and self.fecha is None:
            raise ValueError("Un estado programado exige fecha")

        if self.estado == "publicado" and self.fecha is None:
            self.fecha = datetime.now().astimezone()

        if self.fecha is not None and self.fecha.tzinfo is None:
            self.fecha = self.fecha.astimezone()

        return self


class Avance(BaseModel):
    hechas: int = 0
    total: int = 0


class EstadoLeccion(BaseModel):
    guion: bool = False
    voz: Avance = Field(default_factory=Avance)
    camara: Avance = Field(default_factory=Avance)
    video_final: bool = False
    miniatura: str | None = None
    previa: str | None = None
    publicado: dict[str, bool] = Field(default_factory=dict)
    publicado_avance: dict[str, Avance] = Field(default_factory=dict)
    # «leccion» y «cortos» (reels y shorts), cada uno con su avance por red.
    publicado_por_grupo: dict[str, dict[str, Avance]] = Field(default_factory=dict)


class Escena(BaseModel):
    id: str
    modo: Literal["voz", "camara", "animacion"]
    tipo: str
    titulo: str
    textos: list[str] = Field(default_factory=list)
    inicio_s: float | None = None
    duracion_s: float | None = None


class Pieza(BaseModel):
    id: str
    tipo: Literal["leccion", "reel", "short"]
    titulo: str
    video: str | None = None
    portadas: list[str] = Field(default_factory=list)


class LeccionResumen(BaseModel):
    curso: str
    numero: int
    slug: str
    titulo: str
    estado: EstadoLeccion = Field(default_factory=EstadoLeccion)


class EstadoMontaje(BaseModel):
    estado: Literal[
        "sin_montaje",
        "voz_sin_alinear",
        "guion_cambiado",
        "al_dia",
    ]
    sin_alinear: list[str] = Field(default_factory=list)


class Leccion(LeccionResumen):
    subtitulo: str = ""
    escenas: list[Escena] = Field(default_factory=list)
    piezas: list[Pieza] = Field(default_factory=list)
    previas: list[str] = Field(default_factory=list)
    duracion_s: float | None = None
    montaje: EstadoMontaje | None = None


class Curso(BaseModel):
    id: str
    nombre: str
    carpeta: str | None
    lecciones: int
    en_disco: bool

"""Lecciones publicadas en varias partes y el id de YouTube de cada vídeo.

Una lección larga se publica como «leccion» (parte 1) y «leccion-parte-N». Cada
pieza de YouTube puede anotar su ``redes.youtube.id``, que usan otras herramientas.
"""

import json

import pytest
from pydantic import ValidationError

from estudio_api.estado import avance_por_grupo
from estudio_api.modelos import EstadoRed
from estudio_api.publicacion import Publicacion, clave_pieza
from estudio_api.tareas import EnlaceTarea
from tests.ayudas import TOKEN

RUTA_PUBLICACION = "/api/cursos/react/lecciones/4/publicacion"
CABECERAS = {"X-Estudio-Token": TOKEN}


def _publicar(cfg):
    return cfg.cursos_dir / "REACT" / "04-importar-y-exportar" / "publicar"


def _escribir(cfg, piezas):
    ruta = _publicar(cfg) / "publicacion.json"
    ruta.write_text(
        json.dumps({"version": 1, "piezas": piezas}, ensure_ascii=False),
        encoding="utf-8",
    )
    return ruta


def _pieza(vista, identificador):
    return next(pieza for pieza in vista["piezas"] if pieza["id"] == identificador)


def _dos_partes():
    return {
        "leccion": {
            "video": "1-youtube-leccion/curso-react-04-ejemplo.mp4",
            "redes": {"youtube": {"titulos": ["Parte uno"], "id": "abcDEF12345"}},
        },
        "leccion-parte-2": {
            "video": "1-youtube-leccion/curso-react-04-ejemplo-parte-2.mp4",
            "redes": {"youtube": {"titulos": ["Parte dos"], "id": "ZYX-wvu_987"}},
        },
    }


def test_la_vista_lee_las_dos_partes_y_el_id_de_youtube(cliente, cfg):
    youtube = _publicar(cfg) / "1-youtube-leccion"
    (youtube / "curso-react-04-ejemplo-parte-2.mp4").write_bytes(b"parte 2")
    _escribir(cfg, _dos_partes())

    vista = cliente.get(RUTA_PUBLICACION).json()

    assert vista["error"] is None
    assert [pieza["id"] for pieza in vista["piezas"]][:2] == [
        "leccion",
        "leccion-parte-2",
    ]
    parte_2 = _pieza(vista, "leccion-parte-2")
    assert parte_2["tipo"] == "leccion"
    assert parte_2["video"].endswith("/curso-react-04-ejemplo-parte-2.mp4")
    assert parte_2["redes"][0]["textos"]["id"] == "ZYX-wvu_987"
    # Las miniaturas del disco son de la parte 1 aunque el primer .mp4 por orden
    # alfabético sea el de la parte 2 («-» va antes que «.»).
    leccion = _pieza(vista, "leccion")
    assert leccion["video"].endswith("/curso-react-04-ejemplo.mp4")
    assert any(p.endswith("/miniatura-A-ejemplo.jpg") for p in leccion["portadas"])
    assert parte_2["portadas"] == []


@pytest.mark.parametrize(
    ("redes", "motivo"),
    [
        ({"youtube": {"id": "corto"}}, "should match pattern"),
        ({"youtube": {"id": "abcDEF12345/"}}, "should match pattern"),
        (
            {"instagram": {"texto": "Texto ficticio", "id": "abcDEF12345"}},
            "Solo YouTube lleva id de vídeo",
        ),
    ],
)
def test_un_id_mal_formado_o_fuera_de_youtube_no_se_admite(redes, motivo):
    with pytest.raises(ValidationError, match=motivo):
        Publicacion.model_validate(
            {"version": 1, "piezas": {"leccion": {"redes": redes}}}
        )


@pytest.mark.parametrize("pieza", ["leccion-parte-1", "leccion-parte-0", "leccion-2"])
def test_solo_se_admiten_partes_desde_la_2(pieza):
    with pytest.raises(ValidationError, match="El id de pieza no es válido"):
        Publicacion.model_validate({"version": 1, "piezas": {pieza: {}}})


def test_las_partes_se_ordenan_tras_la_leccion_y_antes_de_los_reels():
    identificadores = [
        "short-1",
        "reel-salida",
        "leccion-parte-10",
        "leccion-parte-2",
        "leccion",
    ]

    assert sorted(identificadores, key=clave_pieza) == [
        "leccion",
        "leccion-parte-2",
        "leccion-parte-10",
        "reel-salida",
        "short-1",
    ]


def test_guardar_textos_conserva_el_id_de_youtube(cliente_con_token, cfg):
    ruta = _escribir(cfg, _dos_partes())

    respuesta = cliente_con_token.put(
        f"{RUTA_PUBLICACION}/piezas/leccion-parte-2/redes/youtube/textos",
        headers=CABECERAS,
        json={"titulos": ["Parte dos corregida"]},
    )

    assert respuesta.status_code == 200
    guardado = json.loads(ruta.read_text(encoding="utf-8"))
    youtube = guardado["piezas"]["leccion-parte-2"]["redes"]["youtube"]
    assert youtube == {"titulos": ["Parte dos corregida"], "id": "ZYX-wvu_987"}


def test_el_id_de_youtube_no_se_edita_desde_la_app(cliente_con_token, cfg):
    _escribir(cfg, _dos_partes())

    respuesta = cliente_con_token.put(
        f"{RUTA_PUBLICACION}/piezas/leccion/redes/youtube/textos",
        headers=CABECERAS,
        json={"titulos": ["Otro"], "id": "otroID12345"},
    )

    assert respuesta.status_code == 422


def test_se_puede_marcar_publicada_la_parte_2(cliente_con_token, cfg):
    _escribir(cfg, _dos_partes())

    respuesta = cliente_con_token.put(
        f"{RUTA_PUBLICACION}/piezas/leccion-parte-2/redes/youtube/estado",
        headers=CABECERAS,
        json={"estado": "publicado"},
    )

    assert respuesta.status_code == 200
    parte_2 = _pieza(respuesta.json(), "leccion-parte-2")
    assert parte_2["redes"][0]["estado"]["estado"] == "publicado"


def test_el_avance_cuenta_las_partes_como_leccion():
    publicacion = Publicacion.model_validate({"version": 1, "piezas": _dos_partes()})

    grupos = avance_por_grupo(
        publicacion, {("leccion", "youtube"): EstadoRed(estado="publicado")}
    )

    youtube_leccion = grupos["leccion"]["youtube"]
    assert (youtube_leccion.hechas, youtube_leccion.total) == (1, 2)
    assert grupos["cortos"]["youtube"].total == 0


def test_una_tarea_se_puede_enlazar_a_la_parte_2():
    enlace = EnlaceTarea(
        curso="react", numero=4, pieza="leccion-parte-2", red="youtube"
    )

    assert enlace.pieza == "leccion-parte-2"


def test_los_reels_del_disco_se_emparejan_con_el_json_por_su_video(cliente, cfg):
    verticales = _publicar(cfg) / "2-shorts-y-reels"
    (verticales / "reel-salida.mp4").unlink()
    (verticales / "reel-a-segunda-parte.mp4").write_bytes(b"reel parte 2")
    (verticales / "reel-b-primera-parte.mp4").write_bytes(b"reel parte 1")
    _escribir(
        cfg,
        {
            "reel-salida": {
                "video": "2-shorts-y-reels/reel-b-primera-parte.mp4",
                "redes": {"instagram": {"texto": "Texto del primero"}},
            },
            "reel-salida-2": {
                "video": "2-shorts-y-reels/reel-a-segunda-parte.mp4",
                "redes": {"instagram": {"texto": "Texto del segundo"}},
            },
        },
    )

    vista = cliente.get(RUTA_PUBLICACION).json()

    reels = [pieza for pieza in vista["piezas"] if pieza["tipo"] == "reel"]
    assert [reel["id"] for reel in reels] == ["reel-salida", "reel-salida-2"]
    assert reels[0]["video"].endswith("/reel-b-primera-parte.mp4")
    assert reels[0]["redes"][1]["textos"]["texto"] == "Texto del primero"
    assert reels[1]["video"].endswith("/reel-a-segunda-parte.mp4")
    assert reels[1]["redes"][1]["textos"]["texto"] == "Texto del segundo"

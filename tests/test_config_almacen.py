"""Almacen del motor de config contra Postgres real (contrato: docs/contrato-panel-config.md).

Requiere TEST_POSTGRES_URL; cada escenario usa su propio schema temporal y lo borra.
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import ClassVar

import psycopg
from pydantic import model_validator

from core.configuracion import almacen
from core.configuracion.almacen import Autor, ConfigRechazada, VersionImportada
from core.configuracion.secciones import (
    RegistroSecciones,
    SeccionBase,
    TextoComportamiento,
    es_publicacion,
    huella,
)
from tests._pg_temporal import conectar, schema_temporal, url_o_skip

URL = url_o_skip("el almacen del motor de config")
ANA = Autor(id="7", nombre="Ana")


class Identidad(SeccionBase):
    nombre_asistente: str
    saludo: TextoComportamiento


class Politicas(SeccionBase):
    anticipo: TextoComportamiento


class PoliticasV2(SeccionBase):
    ESQUEMA: ClassVar[int] = 2
    anticipo: TextoComportamiento
    cancelacion: TextoComportamiento


DEFAULT_IDENTIDAD = {"esquema": 1, "nombre_asistente": "Asistente", "saludo": "Hola."}
DEFAULT_POLITICAS = {"esquema": 1, "anticipo": "Sin anticipo."}


def _registro() -> RegistroSecciones:
    r = RegistroSecciones()
    r.registrar("identidad", Identidad, titulo="Identidad", default=DEFAULT_IDENTIDAD)
    r.registrar("politicas", Politicas, titulo="Politicas", default=DEFAULT_POLITICAS)
    return r


def _registro_v2() -> RegistroSecciones:
    # El mismo fork despues de subir politicas a esquema 2 sin migrar lo viejo.
    r = RegistroSecciones()
    r.registrar("identidad", Identidad, titulo="Identidad", default=DEFAULT_IDENTIDAD)
    r.registrar(
        "politicas",
        PoliticasV2,
        titulo="Politicas",
        default={"esquema": 2, "anticipo": "Sin anticipo.", "cancelacion": "Avisa."},
    )
    return r


def _identidad(nombre: str) -> dict:
    return {"esquema": 1, "nombre_asistente": nombre, "saludo": f"Hola, soy {nombre}."}


def _politicas(texto: str) -> dict:
    return {"esquema": 1, "anticipo": texto}


@contextmanager
def _almacen() -> Iterator[psycopg.Connection]:
    with schema_temporal(URL) as schema, conectar(URL, schema) as conn:
        yield conn


def _rechazo(codigo: str, accion) -> ConfigRechazada:
    try:
        accion()
    except ConfigRechazada as exc:
        assert exc.codigo == codigo, f"se esperaba {codigo}, llego {exc.codigo}: {exc}"
        return exc
    raise AssertionError(f"debio rechazar con {codigo}")


def _guardar_y_publicar(conn, registro, nombre, contenido, nota=None) -> almacen.Version:
    rev = almacen.ver_seccion(conn, registro, nombre).revision
    s = almacen.guardar_borrador(conn, registro, nombre, contenido, rev)
    return almacen.publicar(conn, registro, nombre, s.revision, nota=nota)


R = _registro()

# Caso 1: almacen vacio: cada seccion usa su default y se marca sin publicar
with _almacen() as conn:
    estado = almacen.ver_borrador(conn, R)
    assert estado.ultima_version is None
    assert list(estado.secciones) == ["identidad", "politicas"]
    s = estado.secciones["identidad"]
    assert s.contenido == DEFAULT_IDENTIDAD
    assert s.revision == 0
    assert s.sin_publicar and not s.cambios_sin_publicar and not s.base_desactualizada
    cargada = almacen.cargar(conn, R)
    assert cargada.version is None
    assert cargada.sin_publicar == frozenset({"identidad", "politicas"})
    assert isinstance(cargada.secciones["identidad"], Identidad)
    assert cargada.secciones["politicas"].anticipo == "Sin anticipo."
print("OK: sin versiones, el bot usa los defaults y se marcan sin publicar")

# Caso 2: guardar un borrador sube SU revision y no toca las otras secciones
with _almacen() as conn:
    s = almacen.guardar_borrador(conn, R, "identidad", _identidad("Ana"), 0, autor=ANA)
    assert s.revision == 1
    assert s.contenido == _identidad("Ana")
    assert s.cambios_sin_publicar
    assert s.guardado_por == ANA and s.guardado_en is not None
    assert almacen.ver_seccion(conn, R, "politicas").revision == 0

    exc = _rechazo(
        almacen.CONTENIDO_INVALIDO,
        lambda: almacen.guardar_borrador(conn, R, "politicas", _politicas("Son $350"), 0),
    )
    assert exc.seccion == "politicas"
    _rechazo(
        almacen.SECCION_DESCONOCIDA,
        lambda: almacen.guardar_borrador(conn, R, "faq", {"esquema": 1}, 0),
    )
    assert almacen.ver_seccion(conn, R, "politicas").revision == 0, "un rechazo no sube revision"
print("OK: borrador por seccion con revision propia; invalido y desconocido se rechazan")

# Caso 3: guardar con una revision vieja no pisa lo que guardo otra persona
with _almacen() as conn:
    almacen.guardar_borrador(conn, R, "identidad", _identidad("Ana"), 0)
    _rechazo(
        almacen.BORRADOR_DESACTUALIZADO,
        lambda: almacen.guardar_borrador(conn, R, "identidad", _identidad("Beto"), 0),
    )
    assert almacen.ver_seccion(conn, R, "identidad").contenido == _identidad("Ana")
print("OK: revision vieja -> BORRADOR_DESACTUALIZADO")

# Caso 4: publicar crea la version 1 con el snapshot y consume el borrador
with _almacen() as conn:
    s = almacen.guardar_borrador(conn, R, "identidad", _identidad("Ana"), 0)
    v = almacen.publicar(conn, R, "identidad", s.revision, nota="Primera", autor=ANA)
    assert v.numero == 1
    assert v.secciones == {"identidad": _identidad("Ana")}
    assert v.secciones_cambiadas == ["identidad"]
    assert v.nota == "Primera" and v.publicada_por == ANA and v.revierte_a is None
    assert v.huella == huella(v.secciones)

    s = almacen.ver_seccion(conn, R, "identidad")
    assert s.revision == 2, "publicar consume el borrador y sube la revision"
    assert not s.cambios_sin_publicar and not s.sin_publicar
    assert s.contenido == _identidad("Ana")
    assert almacen.ver_seccion(conn, R, "politicas").sin_publicar

    _rechazo(almacen.SIN_CAMBIOS, lambda: almacen.publicar(conn, R, "identidad", 2))
    _rechazo(almacen.BORRADOR_DESACTUALIZADO, lambda: almacen.publicar(conn, R, "identidad", 1))
    assert len(almacen.historial(conn)) == 1
print("OK: publicar crea snapshot, consume el borrador; sin cambios y revision vieja se rechazan")

# Caso 5: publicar OTRA seccion mientras tanto no estorba ni se pierde
with _almacen() as conn:
    _guardar_y_publicar(conn, R, "identidad", _identidad("Ana"))  # v1
    s = almacen.guardar_borrador(conn, R, "identidad", _identidad("Beto"), 2)
    _guardar_y_publicar(conn, R, "politicas", _politicas("Se pide anticipo."))  # v2
    v3 = almacen.publicar(conn, R, "identidad", s.revision)
    assert v3.numero == 3
    assert v3.secciones == {
        "identidad": _identidad("Beto"),
        "politicas": _politicas("Se pide anticipo."),
    }
    assert v3.secciones_cambiadas == ["identidad"]
print("OK: la version nueva conserva las secciones que publico otra persona")

# Caso 6: revertir; los borradores se conservan con base desactualizada y se sale con rebase
with _almacen() as conn:
    _guardar_y_publicar(conn, R, "identidad", _identidad("Ana"))  # v1
    _guardar_y_publicar(conn, R, "politicas", _politicas("Se pide anticipo."))  # v2
    _guardar_y_publicar(conn, R, "politicas", _politicas("Sin anticipo nunca."))  # v3
    rev = almacen.ver_seccion(conn, R, "politicas").revision
    s = almacen.guardar_borrador(conn, R, "politicas", _politicas("Anticipo opcional."), rev)

    _rechazo(almacen.VERSION_DESACTUALIZADA, lambda: almacen.revertir(conn, R, 2, version_base=2))
    _rechazo(almacen.NO_ENCONTRADA, lambda: almacen.revertir(conn, R, 9, version_base=3))
    v4 = almacen.revertir(conn, R, 2, version_base=3, autor=ANA)
    assert v4.numero == 4 and v4.revierte_a == 2
    assert v4.secciones == almacen.ver_version(conn, 2).secciones
    assert v4.secciones_cambiadas == ["politicas"]
    assert v4.nota and "2" in v4.nota, "sin nota, se explica sola"
    assert v4.publicada_por == ANA

    s = almacen.ver_seccion(conn, R, "politicas")
    assert s.contenido == _politicas("Anticipo opcional."), "revertir no tira el borrador"
    assert s.base_desactualizada and s.cambios_sin_publicar
    _rechazo(
        almacen.VERSION_DESACTUALIZADA,
        lambda: almacen.publicar(conn, R, "politicas", s.revision),
    )
    _rechazo(
        almacen.BORRADOR_DESACTUALIZADO,
        lambda: almacen.rebase(conn, R, "politicas", s.revision - 1),
    )
    s = almacen.rebase(conn, R, "politicas", s.revision, autor=ANA)
    assert not s.base_desactualizada
    assert s.contenido == _politicas("Anticipo opcional."), "rebase conserva lo editado"
    v5 = almacen.publicar(conn, R, "politicas", s.revision)
    assert v5.secciones["politicas"] == _politicas("Anticipo opcional.")

    sin_cambios = almacen.ver_seccion(conn, R, "identidad")
    assert almacen.rebase(conn, R, "identidad", sin_cambios.revision) == sin_cambios
    _rechazo(almacen.SIN_CAMBIOS, lambda: almacen.revertir(conn, R, 5, version_base=5))
print("OK: revertir crea version nueva, conserva borradores y rebase los destraba")

# Caso 7: revertir a una version que ya no pasa los esquemas actuales -> 422, nunca 500
with _almacen() as conn:
    _guardar_y_publicar(conn, R, "politicas", _politicas("Se pide anticipo."))  # v1, esquema 1
    _guardar_y_publicar(conn, R, "identidad", _identidad("Ana"))  # v2
    exc = _rechazo(
        almacen.VERSION_INCOMPATIBLE,
        lambda: almacen.revertir(conn, _registro_v2(), 1, version_base=2),
    )
    assert exc.seccion == "politicas"
    assert len(almacen.historial(conn)) == 2, "el rechazo no crea version"
    _rechazo(almacen.VERSION_INCOMPATIBLE, lambda: almacen.cargar(conn, _registro_v2()))
print("OK: version con esquema viejo -> VERSION_INCOMPATIBLE con la seccion")

# Caso 8: descartar regresa a lo publicado y sigue subiendo la revision
with _almacen() as conn:
    _guardar_y_publicar(conn, R, "identidad", _identidad("Ana"))
    s = almacen.guardar_borrador(conn, R, "identidad", _identidad("Beto"), 2)
    _rechazo(
        almacen.BORRADOR_DESACTUALIZADO,
        lambda: almacen.descartar(conn, R, "identidad", s.revision - 1),
    )
    s = almacen.descartar(conn, R, "identidad", s.revision)
    assert s.contenido == _identidad("Ana")
    assert not s.cambios_sin_publicar
    assert s.revision == 4
    _rechazo(
        almacen.BORRADOR_DESACTUALIZADO,
        lambda: almacen.guardar_borrador(conn, R, "identidad", _identidad("Carla"), 3),
    )
print("OK: descartar vuelve a lo publicado; una revision vieja sigue rechazada")

# Caso 9: historial de la mas nueva a la mas vieja; ver_version y NO_ENCONTRADA
with _almacen() as conn:
    _guardar_y_publicar(conn, R, "identidad", _identidad("Ana"), nota="uno")
    _guardar_y_publicar(conn, R, "politicas", _politicas("Se pide anticipo."), nota="dos")
    assert [v.numero for v in almacen.historial(conn)] == [2, 1]
    assert [v.nota for v in almacen.historial(conn)] == ["dos", "uno"]
    assert almacen.ver_version(conn, 1).secciones == {"identidad": _identidad("Ana")}
    _rechazo(almacen.NO_ENCONTRADA, lambda: almacen.ver_version(conn, 7))
print("OK: historial ordenado y versiones por numero")

# Caso 10: el bot lee solo lo publicado; el chat de prueba aplica los borradores que pida
with _almacen() as conn:
    _guardar_y_publicar(conn, R, "identidad", _identidad("Ana"))  # v1
    almacen.guardar_borrador(conn, R, "identidad", _identidad("Beto"), 2)
    almacen.guardar_borrador(conn, R, "politicas", _politicas("Se pide anticipo."), 0)

    bot = almacen.cargar(conn, R)
    assert bot.version == 1
    assert bot.secciones["identidad"].nombre_asistente == "Ana"
    assert bot.revisiones == {}
    assert bot.sin_publicar == frozenset({"politicas"})

    prueba = almacen.cargar(conn, R, borradores=["identidad"])
    assert prueba.secciones["identidad"].nombre_asistente == "Beto"
    assert prueba.secciones["politicas"].anticipo == "Sin anticipo.", "sin pedirlo, va el default"
    assert prueba.revisiones == {"identidad": 3}

    todas = almacen.cargar(conn, R, borradores=R.nombres())
    assert todas.secciones["politicas"].anticipo == "Se pide anticipo."
    assert todas.revisiones == {"identidad": 3, "politicas": 1}
    _rechazo(almacen.SECCION_DESCONOCIDA, lambda: almacen.cargar(conn, R, borradores=["faq"]))
print("OK: el bot lee lo publicado y el chat de prueba solo los borradores pedidos")

# Caso 11: publicar en paralelo se serializa: versiones contiguas y nadie se pierde
SECCIONES = [f"s{i}" for i in range(8)]
RP = RegistroSecciones()
for nombre in SECCIONES:
    RP.registrar(nombre, Politicas, titulo=nombre, default=DEFAULT_POLITICAS)

with schema_temporal(URL) as schema:
    with conectar(URL, schema) as conn:
        for nombre in SECCIONES:
            almacen.guardar_borrador(conn, RP, nombre, _politicas(f"Regla de {nombre}."), 0)

    salida = threading.Barrier(len(SECCIONES))
    errores: list[BaseException] = []

    def _publicar(nombre: str) -> None:
        try:
            with conectar(URL, schema) as c:
                salida.wait()
                almacen.publicar(c, RP, nombre, 1)
        except BaseException as exc:  # noqa: BLE001 - se reporta abajo
            errores.append(exc)

    hilos = [threading.Thread(target=_publicar, args=(n,)) for n in SECCIONES]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(timeout=30)
    assert not errores, f"publicar en paralelo fallo: {errores!r}"

    with conectar(URL, schema) as conn:
        numeros = sorted(v.numero for v in almacen.historial(conn))
        assert numeros == list(range(1, len(SECCIONES) + 1)), numeros
        ultima = almacen.ver_version(conn, len(SECCIONES))
        assert sorted(ultima.secciones) == SECCIONES, "la ultima version incluye todas"
print("OK: publicaciones simultaneas se serializan sin perder secciones")

# Caso 12: importar historial conserva numero, contenido, autor, fecha y nota
VIEJAS = [
    VersionImportada(
        numero=5,
        secciones={"politicas": {"esquema": 1, "anticipo": "Viejo."}},
        nota="Importada 5",
        publicada_por=Autor(id="1", nombre="Luis"),
        publicada_en=datetime(2026, 10, 1, 12, 0, tzinfo=UTC),
    ),
    VersionImportada(
        numero=6,
        secciones={"politicas": {"esquema": 0, "anticipo": "Formato de antes"}},
        nota=None,
        publicada_por=None,
        publicada_en=datetime(2026, 10, 2, 12, 0, tzinfo=UTC),
        revierte_a=None,
    ),
]
with _almacen() as conn:
    almacen.importar_historial(conn, VIEJAS)
    v5, v6 = almacen.ver_version(conn, 5), almacen.ver_version(conn, 6)
    assert v5.secciones == VIEJAS[0].secciones and v5.nota == "Importada 5"
    assert v5.publicada_por == Autor(id="1", nombre="Luis")
    assert v5.publicada_en == datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    assert v5.huella == huella(VIEJAS[0].secciones)
    assert v5.secciones_cambiadas == ["politicas"]
    assert v6.secciones["politicas"]["esquema"] == 0, "lo historico no se valida al importar"
    assert v6.secciones_cambiadas == ["politicas"]

    v7 = _guardar_y_publicar(conn, R, "identidad", _identidad("Ana"))
    assert v7.numero == 7, "la siguiente version sigue a la ultima importada"
    _rechazo(almacen.ALMACEN_NO_VACIO, lambda: almacen.importar_historial(conn, VIEJAS))

with _almacen() as conn:
    desordenadas = [VIEJAS[1], VIEJAS[0]]
    try:
        almacen.importar_historial(conn, desordenadas)
    except ValueError:
        pass
    else:
        raise AssertionError("numeros que no suben deben fallar")
    assert almacen.historial(conn) == []
print("OK: importar historial conserva los campos y la secuencia sigue")

# Caso 13: cargar_version arma una version vieja como la veria el bot (para la vista previa)
with _almacen() as conn:
    _guardar_y_publicar(conn, R, "identidad", _identidad("Ana"))  # v1
    _guardar_y_publicar(conn, R, "identidad", _identidad("Beto"))  # v2
    v1 = almacen.cargar_version(conn, R, 1)
    assert v1.version == 1
    assert v1.secciones["identidad"].nombre_asistente == "Ana"
    assert v1.secciones["politicas"].anticipo == "Sin anticipo.", "lo no publicado usa el default"
    assert v1.sin_publicar == frozenset({"politicas"})
    assert v1.revisiones == {}
    _rechazo(almacen.NO_ENCONTRADA, lambda: almacen.cargar_version(conn, R, 9))

    _guardar_y_publicar(conn, R, "politicas", _politicas("Se pide anticipo."))  # v3
    _rechazo(almacen.VERSION_INCOMPATIBLE, lambda: almacen.cargar_version(conn, _registro_v2(), 3))
print("OK: cargar_version arma una version vieja con defaults y la valida")

# Caso 14 (regresion del verificador): ids uuid en listas, como pide el contrato, no truenan
import uuid  # noqa: E402

from pydantic import BaseModel  # noqa: E402


class Item(BaseModel):
    id: uuid.UUID
    texto: TextoComportamiento


class Faq(SeccionBase):
    preguntas: list[Item]


RF = RegistroSecciones()
RF.registrar("faq", Faq, titulo="FAQ", default={"esquema": 1, "preguntas": []})
ID = uuid.UUID("0b0c0d0e-0000-4000-8000-000000000001")
with _almacen() as conn:
    faq = {"esquema": 1, "preguntas": [{"id": str(ID), "texto": "Abrimos a las 10."}]}
    s = almacen.guardar_borrador(conn, RF, "faq", faq, 0)
    assert s.contenido == faq, "se guarda en forma JSON (uuid como texto)"
    v = almacen.publicar(conn, RF, "faq", s.revision)
    assert v.secciones["faq"] == faq
    assert almacen.cargar(conn, RF).secciones["faq"].preguntas[0].id == ID
print("OK: tipos no JSON (uuid) se guardan en forma JSON")

# Caso 15: revertir sin ninguna version -> NO_ENCONTRADA (no hay a donde revertir)
with _almacen() as conn:
    _rechazo(almacen.NO_ENCONTRADA, lambda: almacen.revertir(conn, R, 1, version_base=0))
print("OK: revertir en un almacen vacio -> NO_ENCONTRADA")

# Caso 16: el contexto de publicacion exige al publicar lo que el borrador acepta vacio
class Ficha(SeccionBase):
    quienes_somos: str = ""

    @model_validator(mode="after")
    def _exigir_al_publicar(self, info):
        if es_publicacion(info) and not self.quienes_somos:
            raise ValueError("quienes_somos es obligatorio para publicar")
        return self


RP = RegistroSecciones()
RP.registrar("ficha", Ficha, titulo="Ficha", default={"esquema": 1})
CON = {"esquema": 1, "quienes_somos": "Somos un salon."}
SIN = {"esquema": 1, "quienes_somos": ""}
with _almacen() as conn:
    # lo viejo: una version publicada sin el campo (v1), como lo migrado
    almacen.importar_historial(
        conn,
        [
            VersionImportada(
                numero=1,
                secciones={"ficha": SIN},
                publicada_en=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ],
    )
    s = almacen.guardar_borrador(conn, RP, "ficha", {"esquema": 1, "quienes_somos": " "}, 0)  # (a)
    assert s.contenido["quienes_somos"] == ""
    historial = almacen.historial(conn)
    # (b) publicar sin el campo: rechaza y no toca versiones ni borrador
    exc = _rechazo(
        almacen.CONTENIDO_INVALIDO, lambda: almacen.publicar(conn, RP, "ficha", s.revision)
    )
    assert exc.seccion == "ficha" and "quienes_somos" in str(exc)
    assert almacen.historial(conn) == historial
    despues = almacen.ver_seccion(conn, RP, "ficha")
    assert (despues.contenido, despues.revision) == (s.contenido, s.revision)
    # (c) con el campo se publica
    s = almacen.guardar_borrador(conn, RP, "ficha", CON, s.revision)
    v2 = almacen.publicar(conn, RP, "ficha", s.revision)
    assert v2.numero == 2 and v2.secciones["ficha"] == CON
    # (d) revertir a la version sin el campo sigue funcionando
    v3 = almacen.revertir(conn, RP, 1, version_base=2)
    assert v3.numero == 3 and v3.secciones["ficha"] == SIN
    # (e) leer una version sin el campo no es publicar
    assert almacen.cargar_version(conn, RP, 1).secciones["ficha"].quienes_somos == ""
    assert almacen.cargar(conn, RP).secciones["ficha"].quienes_somos == ""
print("OK: el contexto de publicacion exige campos solo al publicar")


# Caso: el panel lee el contenido como lo lee el bot (migrado al leer), sin tocar lo guardado
class PoliticasMigra(SeccionBase):
    ESQUEMA: ClassVar[int] = 2
    anticipo: TextoComportamiento
    cancelacion: TextoComportamiento

    @model_validator(mode="before")
    @classmethod
    def _migrar(cls, datos):
        # Como el fork: el esquema 1 no traia cancelacion.
        if isinstance(datos, dict) and datos.get("esquema") == 1:
            return {**datos, "esquema": 2, "cancelacion": "Avisa."}
        return datos


RM = RegistroSecciones()
RM.registrar("identidad", Identidad, titulo="Identidad", default=DEFAULT_IDENTIDAD)
RM.registrar(
    "politicas",
    PoliticasMigra,
    titulo="Politicas",
    default={"esquema": 2, "anticipo": "Sin anticipo.", "cancelacion": "Avisa."},
)


def _migrado(texto: str) -> dict:
    return {"esquema": 2, "anticipo": texto, "cancelacion": "Avisa."}


def _crudo(conn) -> tuple:
    return (
        conn.execute(
            "SELECT numero, secciones, huella FROM agent_motor_config_versiones ORDER BY numero"
        ).fetchall(),
        conn.execute(
            "SELECT seccion, contenido, revision, huella_base FROM agent_motor_config_borradores"
            " ORDER BY seccion"
        ).fetchall(),
    )


with _almacen() as conn:
    INVALIDA = {"esquema": 1, "nombre_asistente": "Sin saludo"}
    almacen.importar_historial(
        conn,
        [
            VersionImportada(
                numero=1,
                secciones={"identidad": INVALIDA, "politicas": _politicas("A")},
                publicada_en=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ],
    )
    # Borrador viejo escrito con el esquema 1 (camino publico), igual a lo publicado
    rev = almacen.ver_seccion(conn, R, "politicas").revision
    almacen.guardar_borrador(conn, R, "politicas", _politicas("A"), rev)
    antes = _crudo(conn)

    s = almacen.ver_seccion(conn, RM, "politicas")
    assert s.contenido == _migrado("A")  # 1: migrado
    assert almacen.ver_borrador(conn, RM).secciones["politicas"].contenido == _migrado("A")
    assert not s.cambios_sin_publicar  # 2: migrado contra migrado
    assert not s.base_desactualizada  # 3: huellas crudas
    # 4: lo que no valida sale crudo
    assert almacen.ver_seccion(conn, RM, "identidad").contenido == INVALIDA
    assert _crudo(conn) == antes  # 1: leer no escribe

    # 2: un borrador que si difiere
    s = almacen.guardar_borrador(conn, R, "politicas", _politicas("B"), s.revision)
    s = almacen.ver_seccion(conn, RM, "politicas")
    assert s.contenido == _migrado("B") and s.cambios_sin_publicar and not s.base_desactualizada

    # 3: borrador nuevo con el esquema actual sobre lo publicado, y publicar sin falso rechazo
    s = almacen.descartar(conn, RM, "politicas", s.revision)
    s = almacen.guardar_borrador(conn, RM, "politicas", _migrado("C"), s.revision)
    assert s.contenido == _migrado("C") and s.cambios_sin_publicar and not s.base_desactualizada
    v = almacen.publicar(conn, RM, "politicas", s.revision)
    assert v.numero == 2 and v.secciones["politicas"] == _migrado("C")
    # 5: seccion ya en el esquema actual: sin cambios en lo que devuelve
    assert almacen.ver_seccion(conn, RM, "politicas").contenido == _migrado("C")
    assert almacen.ver_seccion(conn, RM, "politicas").cambios_sin_publicar is False
print("OK: el panel lee el contenido migrado como el bot y lo guardado no se toca")

"""Almacen del motor de config: borradores por seccion y versiones snapshot en Postgres.

Contrato: docs/contrato-panel-config.md. Reglas que este modulo garantiza:
- Cada seccion tiene UN borrador con `revision` (concurrencia optimista) y `huella_base`
  (la huella de la seccion publicada de la que partio).
- Cada version guarda el documento COMPLETO. Publicar la seccion X crea N+1 = la ultima
  con X reemplazada; revertir crea N+1 con el snapshot de otra version.
- Publicar, revertir e importar se serializan con un lock de la tabla de versiones, tomado
  ANTES de leer la ultima: nunca dos N+1 iguales, nunca un snapshot que pierda otra seccion.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from core.configuracion.secciones import (
    CONTEXTO_PUBLICAR,
    DefinicionSeccion,
    RegistroSecciones,
    SeccionBase,
    SeccionDesconocida,
    huella,
)

# Codigos estables del contrato (el panel decide con ellos; el mensaje es para la persona).
BORRADOR_DESACTUALIZADO = "BORRADOR_DESACTUALIZADO"
VERSION_DESACTUALIZADA = "VERSION_DESACTUALIZADA"
CONTENIDO_INVALIDO = "CONTENIDO_INVALIDO"
SIN_CAMBIOS = "SIN_CAMBIOS"
NO_ENCONTRADA = "NO_ENCONTRADA"
VERSION_INCOMPATIBLE = "VERSION_INCOMPATIBLE"
SECCION_DESCONOCIDA = "SECCION_DESCONOCIDA"
ALMACEN_NO_VACIO = "ALMACEN_NO_VACIO"

_VERSIONES = "agent_motor_config_versiones"
_BORRADORES = "agent_motor_config_borradores"
_COLUMNAS_VERSION = (
    "numero, secciones, huella, secciones_cambiadas, nota, revierte_a, publicada_por, publicada_en"
)


class ConfigRechazada(Exception):
    """Rechazo del motor con un codigo estable del contrato.

    Attributes:
        codigo: Codigo del contrato (por ejemplo BORRADOR_DESACTUALIZADO).
        seccion: Seccion involucrada, si aplica.
    """

    def __init__(self, mensaje: str, codigo: str, seccion: str | None = None) -> None:
        super().__init__(mensaje)
        self.codigo = codigo
        self.seccion = seccion


@dataclass(frozen=True)
class Autor:
    """Quien hizo el cambio, segun el panel (confianza delegada: ver el contrato)."""

    id: str
    nombre: str | None = None


@dataclass(frozen=True)
class EstadoSeccion:
    """Estado de una seccion para el panel: lo que se edita y contra que se compara."""

    nombre: str
    contenido: dict[str, Any]
    revision: int
    huella_base: str | None
    cambios_sin_publicar: bool
    base_desactualizada: bool
    sin_publicar: bool
    guardado_por: Autor | None
    guardado_en: datetime | None


@dataclass(frozen=True)
class EstadoConfig:
    """Estado de todas las secciones y la ultima version publicada."""

    ultima_version: int | None
    secciones: dict[str, EstadoSeccion]


@dataclass(frozen=True)
class Version:
    """Una version publicada: el documento completo (todas las secciones)."""

    numero: int
    secciones: dict[str, dict[str, Any]]
    huella: str
    secciones_cambiadas: list[str]
    nota: str | None
    revierte_a: int | None
    publicada_por: Autor | None
    publicada_en: datetime


@dataclass(frozen=True)
class ConfigCargada:
    """Lo que el agente usa en un turno: secciones ya validadas y de donde salieron."""

    version: int | None
    secciones: dict[str, SeccionBase]
    revisiones: dict[str, int]  # solo las secciones que entraron con su borrador
    sin_publicar: frozenset[str]


@dataclass(frozen=True, kw_only=True)
class VersionImportada:
    """Version que ya existia en otro almacen, para `importar_historial`."""

    numero: int
    secciones: dict[str, dict[str, Any]]
    publicada_en: datetime
    nota: str | None = None
    publicada_por: Autor | None = None
    revierte_a: int | None = None


@dataclass(frozen=True)
class _FilaBorrador:
    contenido: dict[str, Any] | None  # None = sin borrador
    revision: int
    huella_base: str | None
    guardado_por: Autor | None
    guardado_en: datetime | None


_SIN_FILA = _FilaBorrador(None, 0, None, None, None)


# ---------------------------------------------------------------- lectura


def ver_borrador(conn: Connection, registro: RegistroSecciones) -> EstadoConfig:
    """Estado de todas las secciones registradas, en orden de registro.

    Args:
        conn: Conexion a la BD del agente.
        registro: Secciones del fork.

    Returns:
        La ultima version y el estado de cada seccion (borrador, o lo publicado, o el
        default si nunca se publico).
    """
    ultima = _ultima(conn)
    filas = {
        f[0]: _fila(f[1:])
        for f in conn.execute(
            f"SELECT seccion, contenido, revision, huella_base, guardado_por, guardado_en "
            f"FROM {_BORRADORES}"
        ).fetchall()
    }
    secciones = {
        nombre: _estado(registro.obtener(nombre), filas.get(nombre, _SIN_FILA), ultima)
        for nombre in registro.nombres()
    }
    return EstadoConfig(ultima.numero if ultima else None, secciones)


def ver_seccion(conn: Connection, registro: RegistroSecciones, nombre: str) -> EstadoSeccion:
    """Estado de una sola seccion.

    Raises:
        ConfigRechazada: SECCION_DESCONOCIDA si no esta registrada.
    """
    definicion = _definicion(registro, nombre)
    return _estado(definicion, _leer_borrador(conn, nombre), _ultima(conn))


def historial(conn: Connection) -> list[Version]:
    """Todas las versiones, de la mas nueva a la mas vieja."""
    filas = conn.execute(
        f"SELECT {_COLUMNAS_VERSION} FROM {_VERSIONES} ORDER BY numero DESC"
    ).fetchall()
    return [_version(f) for f in filas]


def ver_version(conn: Connection, numero: int) -> Version:
    """Una version por numero.

    Raises:
        ConfigRechazada: NO_ENCONTRADA si no existe.
    """
    fila = conn.execute(
        f"SELECT {_COLUMNAS_VERSION} FROM {_VERSIONES} WHERE numero = %s", (numero,)
    ).fetchone()
    if fila is None:
        raise ConfigRechazada(f"No existe la version {numero}.", NO_ENCONTRADA)
    return _version(fila)


def cargar(
    conn: Connection, registro: RegistroSecciones, borradores: Collection[str] = ()
) -> ConfigCargada:
    """Lo publicado, con encima el borrador de las secciones en `borradores`.

    El bot llama sin `borradores`; el chat de prueba pasa las que quiere probar.
    """
    for nombre in borradores:
        _definicion(registro, nombre)
    ultima = _ultima(conn)
    publicadas = ultima.secciones if ultima else {}
    pendientes = {
        f[0]: (f[1], f[2])
        for f in conn.execute(
            f"SELECT seccion, contenido, revision FROM {_BORRADORES} WHERE contenido IS NOT NULL"
        ).fetchall()
    }

    secciones: dict[str, SeccionBase] = {}
    revisiones: dict[str, int] = {}
    sin_publicar: set[str] = set()
    for nombre in registro.nombres():
        definicion = registro.obtener(nombre)
        if nombre not in publicadas:
            sin_publicar.add(nombre)
        if nombre in borradores and nombre in pendientes:
            contenido, revisiones[nombre] = pendientes[nombre]
        else:
            contenido = publicadas.get(nombre, definicion.default)
        secciones[nombre] = _validar(definicion, contenido, VERSION_INCOMPATIBLE)
    return ConfigCargada(
        ultima.numero if ultima else None, secciones, revisiones, frozenset(sin_publicar)
    )


def cargar_version(conn: Connection, registro: RegistroSecciones, numero: int) -> ConfigCargada:
    """Una version vieja tal como la veria el bot (vista previa de `?version=N`)."""
    version = ver_version(conn, numero)
    secciones: dict[str, SeccionBase] = {}
    sin_publicar: set[str] = set()
    for nombre in registro.nombres():
        definicion = registro.obtener(nombre)
        if nombre not in version.secciones:
            sin_publicar.add(nombre)
        contenido = version.secciones.get(nombre, definicion.default)
        secciones[nombre] = _validar(definicion, contenido, VERSION_INCOMPATIBLE)
    return ConfigCargada(numero, secciones, {}, frozenset(sin_publicar))


# ---------------------------------------------------------------- borradores


def guardar_borrador(
    conn: Connection,
    registro: RegistroSecciones,
    nombre: str,
    contenido: dict[str, Any],
    revision_base: int,
    autor: Autor | None = None,
) -> EstadoSeccion:
    """Guarda el borrador de una seccion con concurrencia optimista.

    Args:
        conn: Conexion a la BD del agente.
        registro: Secciones del fork.
        nombre: Seccion a guardar.
        contenido: Contenido nuevo; se valida con el modelo de la seccion.
        revision_base: Revision que el panel tenia; debe ser la actual.
        autor: Quien guarda, segun el panel.

    Returns:
        El estado de la seccion con la revision nueva.

    Raises:
        ConfigRechazada: SECCION_DESCONOCIDA, CONTENIDO_INVALIDO o BORRADOR_DESACTUALIZADO.
    """
    definicion = _definicion(registro, nombre)
    limpio = _validar(definicion, contenido, CONTENIDO_INVALIDO).model_dump(mode="json")
    with conn.transaction():
        fila = _leer_borrador(conn, nombre, bloquear=True)
        _exigir_revision(fila, revision_base)
        # La base se fija al EMPEZAR el borrador: lo publicado en ese momento.
        base = fila.huella_base if fila.contenido is not None else _huella_publicada(conn, nombre)
        _escribir_borrador(conn, nombre, Jsonb(limpio), base, autor)
    return ver_seccion(conn, registro, nombre)


def descartar(
    conn: Connection,
    registro: RegistroSecciones,
    nombre: str,
    revision_base: int,
    autor: Autor | None = None,
) -> EstadoSeccion:
    """Tira el borrador de una seccion; vuelve a lo publicado y sube la revision.

    Raises:
        ConfigRechazada: SECCION_DESCONOCIDA o BORRADOR_DESACTUALIZADO.
    """
    _definicion(registro, nombre)
    with conn.transaction():
        _exigir_revision(_leer_borrador(conn, nombre, bloquear=True), revision_base)
        _escribir_borrador(conn, nombre, None, None, autor)
    return ver_seccion(conn, registro, nombre)


def rebase(
    conn: Connection,
    registro: RegistroSecciones,
    nombre: str,
    revision_base: int,
    autor: Autor | None = None,
) -> EstadoSeccion:
    """Mueve la base del borrador a lo publicado HOY, conservando lo editado."""
    _definicion(registro, nombre)
    with conn.transaction():
        fila = _leer_borrador(conn, nombre, bloquear=True)
        _exigir_revision(fila, revision_base)
        actual = _huella_publicada(conn, nombre)
        if fila.contenido is not None and fila.huella_base != actual:
            _escribir_borrador(conn, nombre, Jsonb(fila.contenido), actual, autor)
    return ver_seccion(conn, registro, nombre)


# ---------------------------------------------------------------- versiones


def publicar(
    conn: Connection,
    registro: RegistroSecciones,
    nombre: str,
    revision: int,
    nota: str | None = None,
    autor: Autor | None = None,
) -> Version:
    """Publica una seccion: crea la version N+1 = la ultima con esta seccion reemplazada.

    Se serializa con las demas publicaciones (lock de la tabla de versiones) y consume el
    borrador. No es idempotente: quien llama no la reintenta.

    Args:
        conn: Conexion a la BD del agente.
        registro: Secciones del fork.
        nombre: Seccion a publicar.
        revision: Revision actual del borrador.
        nota: Nota visible en el historial.
        autor: Quien publica, segun el panel.

    Returns:
        La version creada.

    Raises:
        ConfigRechazada: SECCION_DESCONOCIDA, BORRADOR_DESACTUALIZADO,
            VERSION_DESACTUALIZADA (la seccion cambio desde que empezo el borrador),
            CONTENIDO_INVALIDO o SIN_CAMBIOS.
    """
    definicion = _definicion(registro, nombre)
    with conn.transaction():
        _bloquear_versiones(conn)
        fila = _leer_borrador(conn, nombre, bloquear=True)
        _exigir_revision(fila, revision)
        ultima = _ultima(conn)
        publicadas = ultima.secciones if ultima else {}
        publicado = publicadas.get(nombre)

        if fila.contenido is not None:
            if fila.huella_base != _huella_o_none(publicado):
                raise ConfigRechazada(
                    "Esta seccion cambio desde que empezaste a editarla. Revisa la diferencia "
                    "y actualiza tu borrador antes de publicar.",
                    VERSION_DESACTUALIZADA,
                    nombre,
                )
            contenido = fila.contenido
        else:
            contenido = publicado if publicado is not None else definicion.default

        # Se vuelve a validar: el esquema pudo cambiar desde que se guardo el borrador.
        # Con el contexto, una seccion puede exigir al publicar lo que acepta vacio en borrador.
        limpio = _validar(
            definicion, contenido, CONTENIDO_INVALIDO, contexto=CONTEXTO_PUBLICAR
        ).model_dump(mode="json")
        if publicado is not None and huella(limpio) == huella(publicado):
            raise ConfigRechazada("No hay cambios para publicar.", SIN_CAMBIOS, nombre)

        version = _insertar_version(
            conn,
            numero=(ultima.numero if ultima else 0) + 1,
            secciones={**publicadas, nombre: limpio},
            cambiadas=[nombre],
            nota=nota,
            revierte_a=None,
            autor=autor,
        )
        # Publicar consume el borrador; la revision sube para que nadie publique dos veces.
        conn.execute(
            f"UPDATE {_BORRADORES} SET contenido = NULL, huella_base = NULL, "
            f"revision = revision + 1 WHERE seccion = %s",
            (nombre,),
        )
    return version


def revertir(
    conn: Connection,
    registro: RegistroSecciones,
    numero: int,
    version_base: int,
    nota: str | None = None,
    autor: Autor | None = None,
) -> Version:
    """Publica una version NUEVA con el snapshot de `numero`. Los borradores se conservan."""
    with conn.transaction():
        _bloquear_versiones(conn)
        ultima = _ultima(conn)
        if ultima is None:
            raise ConfigRechazada("No hay versiones a las cuales revertir.", NO_ENCONTRADA)
        if ultima.numero != version_base:
            raise ConfigRechazada(
                "Alguien publico otra version mientras revisabas. Recarga el historial.",
                VERSION_DESACTUALIZADA,
            )
        destino = ver_version(conn, numero)
        for nombre, contenido in destino.secciones.items():
            if nombre in registro.nombres():
                _validar(registro.obtener(nombre), contenido, VERSION_INCOMPATIBLE)
        if destino.huella == ultima.huella:
            raise ConfigRechazada("Esa version es igual a la actual.", SIN_CAMBIOS)
        return _insertar_version(
            conn,
            numero=ultima.numero + 1,
            secciones=destino.secciones,
            cambiadas=_cambiadas(ultima.secciones, destino.secciones),
            nota=nota or f"Revierte a la version {numero}",
            revierte_a=numero,
            autor=autor,
        )


def importar_historial(conn: Connection, versiones: Sequence[VersionImportada]) -> None:
    """Carga versiones que ya existian en otro lado, conservando numero, autor, fecha y nota.

    Solo sobre un almacen sin versiones. Lo historico no se valida: puede ser de un esquema
    viejo; revertir a eso respondera VERSION_INCOMPATIBLE.
    """
    numeros = [v.numero for v in versiones]
    if any(n <= 0 for n in numeros) or any(b <= a for a, b in pairwise(numeros)):
        raise ValueError("Los numeros a importar deben ser positivos y crecientes.")
    with conn.transaction():
        _bloquear_versiones(conn)
        if _ultima(conn) is not None:
            raise ConfigRechazada(
                "Ya hay versiones; solo se importa sobre un almacen vacio.", ALMACEN_NO_VACIO
            )
        previas: dict[str, dict[str, Any]] = {}
        for v in versiones:
            _insertar_version(
                conn,
                numero=v.numero,
                secciones=v.secciones,
                cambiadas=_cambiadas(previas, v.secciones),
                nota=v.nota,
                revierte_a=v.revierte_a,
                autor=v.publicada_por,
                publicada_en=v.publicada_en,
            )
            previas = v.secciones


# ---------------------------------------------------------------- internos


def _definicion(registro: RegistroSecciones, nombre: str) -> DefinicionSeccion:
    try:
        return registro.obtener(nombre)
    except SeccionDesconocida as exc:
        raise ConfigRechazada(str(exc), SECCION_DESCONOCIDA, nombre) from None


def _validar(
    definicion: DefinicionSeccion,
    contenido: Any,
    codigo: str,
    contexto: Mapping[str, Any] | None = None,
) -> SeccionBase:
    try:
        return definicion.modelo.model_validate(contenido, context=contexto)
    except ValidationError as exc:
        # Para la persona: campo y problema. Sin str(exc): trae el valor recibido, el nombre
        # de la clase interna y la version de Pydantic.
        detalles = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'contenido'}: {e['msg']}"
            for e in exc.errors()
        )
        raise ConfigRechazada(
            f"La seccion {definicion.titulo} no es valida: {detalles}", codigo, definicion.nombre
        ) from None


def _bloquear_versiones(conn: Connection) -> None:
    # EXCLUSIVE deja leer (SELECT) pero bloquea a cualquier otro que quiera escribir o
    # tomar este mismo lock, hasta que termine la transaccion. Es por schema: no estorba
    # a otro fork que comparta el servidor (un advisory lock seria global a la BD).
    conn.execute(f"LOCK TABLE {_VERSIONES} IN EXCLUSIVE MODE")


def _ultima(conn: Connection) -> Version | None:
    fila = conn.execute(
        f"SELECT {_COLUMNAS_VERSION} FROM {_VERSIONES} ORDER BY numero DESC LIMIT 1"
    ).fetchone()
    return _version(fila) if fila else None


def _huella_publicada(conn: Connection, nombre: str) -> str | None:
    ultima = _ultima(conn)
    return _huella_o_none(ultima.secciones.get(nombre) if ultima else None)


def _huella_o_none(contenido: dict[str, Any] | None) -> str | None:
    return huella(contenido) if contenido is not None else None


def _leer_borrador(conn: Connection, nombre: str, bloquear: bool = False) -> _FilaBorrador:
    if bloquear:
        # La fila siempre existe antes de bloquearla: FOR UPDATE no bloquea filas que no hay.
        conn.execute(
            f"INSERT INTO {_BORRADORES} (seccion) VALUES (%s) ON CONFLICT DO NOTHING", (nombre,)
        )
    fila = conn.execute(
        f"SELECT contenido, revision, huella_base, guardado_por, guardado_en "
        f"FROM {_BORRADORES} WHERE seccion = %s" + (" FOR UPDATE" if bloquear else ""),
        (nombre,),
    ).fetchone()
    return _fila(fila) if fila else _SIN_FILA


def _exigir_revision(fila: _FilaBorrador, revision_base: int) -> None:
    if fila.revision != revision_base:
        raise ConfigRechazada(
            "Alguien guardo cambios en esta seccion mientras editabas. Recarga para verlos.",
            BORRADOR_DESACTUALIZADO,
        )


def _escribir_borrador(
    conn: Connection,
    nombre: str,
    contenido: Jsonb | None,
    huella_base: str | None,
    autor: Autor | None,
) -> None:
    conn.execute(
        f"UPDATE {_BORRADORES} SET contenido = %s, huella_base = %s, revision = revision + 1, "
        f"guardado_por = %s, guardado_en = now() WHERE seccion = %s",
        (contenido, huella_base, _autor_json(autor), nombre),
    )


def _insertar_version(
    conn: Connection,
    *,
    numero: int,
    secciones: dict[str, dict[str, Any]],
    cambiadas: list[str],
    nota: str | None,
    revierte_a: int | None,
    autor: Autor | None,
    publicada_en: datetime | None = None,
) -> Version:
    fila = conn.execute(
        f"INSERT INTO {_VERSIONES} ({_COLUMNAS_VERSION}) "
        f"VALUES (%s, %s, %s, %s, %s, %s, %s, COALESCE(%s::timestamptz, now())) "
        f"RETURNING {_COLUMNAS_VERSION}",
        (
            numero,
            Jsonb(secciones),
            huella(secciones),
            cambiadas,
            nota,
            revierte_a,
            _autor_json(autor),
            publicada_en,
        ),
    ).fetchone()
    assert fila is not None
    return _version(fila)


def _cambiadas(antes: dict[str, Any], despues: dict[str, Any]) -> list[str]:
    nombres = set(antes) | set(despues)
    return sorted(
        n for n in nombres if _huella_o_none(antes.get(n)) != _huella_o_none(despues.get(n))
    )


def _para_mostrar(definicion: DefinicionSeccion, contenido: dict[str, Any]) -> dict[str, Any]:
    """El contenido como lo lee el bot: pasado por el modelo de la seccion.

    Un fork puede migrar al leer un esquema viejo (por ejemplo con un model_validator en
    modo "before"); asi el panel edita lo mismo que usa el bot. Si no valida, se devuelve
    crudo para que la persona vea y corrija lo que hay guardado.
    """
    try:
        return definicion.modelo.model_validate(contenido).model_dump(mode="json")
    except ValidationError:
        return contenido


def _estado(
    definicion: DefinicionSeccion, fila: _FilaBorrador, ultima: Version | None
) -> EstadoSeccion:
    publicado = ultima.secciones.get(definicion.nombre) if ultima else None
    vigente = publicado if publicado is not None else definicion.default
    borrador = fila.contenido
    contenido = _para_mostrar(definicion, borrador if borrador is not None else vigente)
    return EstadoSeccion(
        nombre=definicion.nombre,
        contenido=contenido,
        revision=fila.revision,
        huella_base=fila.huella_base,
        # Migrado contra migrado: un borrador viejo sin tocar no figura como "cambio".
        cambios_sin_publicar=borrador is not None
        and huella(contenido) != huella(_para_mostrar(definicion, vigente)),
        # Esto sigue sobre lo crudo: publicar compara huellas guardadas, no migradas.
        base_desactualizada=borrador is not None
        and fila.huella_base != _huella_o_none(publicado),
        sin_publicar=publicado is None,
        guardado_por=fila.guardado_por,
        guardado_en=fila.guardado_en,
    )


def _fila(f: Sequence[Any]) -> _FilaBorrador:
    contenido, revision, huella_base, guardado_por, guardado_en = f
    return _FilaBorrador(contenido, revision, huella_base, _autor(guardado_por), guardado_en)


def _version(f: Sequence[Any]) -> Version:
    numero, secciones, h, cambiadas, nota, revierte_a, publicada_por, publicada_en = f
    return Version(
        numero, secciones, h, list(cambiadas), nota, revierte_a, _autor(publicada_por), publicada_en
    )


def _autor(datos: dict[str, Any] | None) -> Autor | None:
    return Autor(id=datos["id"], nombre=datos.get("nombre")) if datos else None


def _autor_json(autor: Autor | None) -> Jsonb | None:
    return Jsonb({"id": autor.id, "nombre": autor.nombre}) if autor else None

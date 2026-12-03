"""Lo que el bot lee del motor de config en cada turno (contrato: docs/contrato-panel-config.md).

Puras con relojes y lectores falsos; el ultimo caso usa Postgres si hay TEST_POSTGRES_URL.
"""

import logging
import os

from core.configuracion.almacen import (
    VERSION_INCOMPATIBLE,
    ConfigCargada,
    ConfigRechazada,
)
from core.configuracion.cargador import con_cache, con_config, desde_postgres, por_defecto
from core.configuracion.secciones import RegistroSecciones, SeccionBase


class Identidad(SeccionBase):
    nombre_asistente: str


REGISTRO = RegistroSecciones()
REGISTRO.registrar(
    "identidad", Identidad, titulo="Identidad", default={"esquema": 1, "nombre_asistente": "Bot"}
)


def _cargada(nombre: str, version: int) -> ConfigCargada:
    return ConfigCargada(
        version=version,
        secciones={"identidad": Identidad(esquema=1, nombre_asistente=nombre)},
        revisiones={},
        sin_publicar=frozenset(),
    )


class Reloj:
    def __init__(self) -> None:
        self.ahora = 0.0

    def __call__(self) -> float:
        return self.ahora


class Lector:
    def __init__(self, *respuestas) -> None:
        self.respuestas = list(respuestas)
        self.llamadas = 0

    def __call__(self) -> ConfigCargada:
        self.llamadas += 1
        r = self.respuestas.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class Avisos(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.mensajes: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.mensajes.append(record.getMessage())


avisos = Avisos()
logging.getLogger("core.configuracion.cargador").addHandler(avisos)


# Caso 1: dentro del TTL no vuelve a leer; al vencer, si
reloj = Reloj()
lector = Lector(_cargada("Ana", 1), _cargada("Beto", 2))
cargar = con_cache(lector, por_defecto(REGISTRO), ttl_segundos=30, reloj=reloj)
assert cargar().version == 1
reloj.ahora = 29.9
assert cargar().version == 1 and lector.llamadas == 1
reloj.ahora = 30.0
assert cargar().version == 2 and lector.llamadas == 2
print("OK: la cache respeta el TTL")

# Caso 2: si la lectura falla, el bot sigue con la ultima config buena y queda un aviso
reloj = Reloj()
lector = Lector(_cargada("Ana", 1), ConnectionError("BD caida"), _cargada("Beto", 2))
cargar = con_cache(lector, por_defecto(REGISTRO), ttl_segundos=30, reloj=reloj)
cargar()
reloj.ahora = 31
avisos.mensajes.clear()
assert cargar().secciones["identidad"].nombre_asistente == "Ana"
assert any("ConnectionError" in m for m in avisos.mensajes), avisos.mensajes
reloj.ahora = 40
assert cargar().version == 1
assert lector.llamadas == 2, "tras una falla espera el TTL: no martilla una BD caida"
reloj.ahora = 62
assert cargar().version == 2, "cuando la BD vuelve, lee lo nuevo"
print("OK: BD caida -> ultima config buena, con aviso")

# Caso 3: sin ninguna lectura buena, el bot arranca con los defaults del registro
cargar = con_cache(Lector(ConnectionError("BD caida")), por_defecto(REGISTRO), reloj=Reloj())
config = cargar()
assert config.version is None
assert config.secciones["identidad"].nombre_asistente == "Bot"
assert config.sin_publicar == frozenset({"identidad"})
assert config.revisiones == {}
print("OK: sin lectura buena se usan los defaults")

# Caso 4: una version incompatible (fork subio el esquema sin migrar) no tumba al bot
reloj = Reloj()
lector = Lector(
    _cargada("Ana", 1),
    ConfigRechazada("esquema viejo", VERSION_INCOMPATIBLE, "identidad"),
)
cargar = con_cache(lector, por_defecto(REGISTRO), ttl_segundos=30, reloj=reloj)
cargar()
reloj.ahora = 31
avisos.mensajes.clear()
assert cargar().version == 1
assert any(VERSION_INCOMPATIBLE in m for m in avisos.mensajes), avisos.mensajes
print("OK: version incompatible -> ultima buena, el aviso dice el codigo")

# Caso 5: con_config arma el contexto: la config del fork y luego el contexto del lead
def _como_prompt(secciones) -> str:
    return f"Te llamas {secciones['identidad'].nombre_asistente}."


def _negocio(session_id: str) -> str | None:
    return f"Lead {session_id}" if session_id != "nuevo" else None


proveedor = con_config(lambda: _cargada("Ana", 1), _como_prompt, _negocio)
assert proveedor("42") == "Te llamas Ana.\n\nLead 42"
assert proveedor("nuevo") == "Te llamas Ana."
solo_config = con_config(lambda: _cargada("Ana", 1), _como_prompt)
assert solo_config("42") == "Te llamas Ana."
vacio = con_config(lambda: _cargada("Ana", 1), lambda s: "", lambda s: None)
assert vacio("42") is None, "sin nada que decir, no se inyecta un mensaje vacio"
print("OK: con_config junta config y contexto del lead")

# Caso 6 (Postgres): desde_postgres lee lo publicado, o lo publicado + borradores pedidos
url = os.environ.get("TEST_POSTGRES_URL")
if not url:
    print("SKIP: define TEST_POSTGRES_URL para probar desde_postgres")
else:
    from core.configuracion import almacen
    from tests._pg_temporal import conectar, schema_temporal

    with schema_temporal(url) as schema:
        url_schema = f"{url}?options=-csearch_path%3D{schema}"
        with conectar(url, schema) as conn:
            s = almacen.guardar_borrador(
                conn, REGISTRO, "identidad", {"esquema": 1, "nombre_asistente": "Ana"}, 0
            )
            almacen.publicar(conn, REGISTRO, "identidad", s.revision)
            almacen.guardar_borrador(
                conn, REGISTRO, "identidad", {"esquema": 1, "nombre_asistente": "Beto"}, 2
            )
        publicada = desde_postgres(url_schema, REGISTRO)()
        assert publicada.secciones["identidad"].nombre_asistente == "Ana"
        con_borrador = desde_postgres(url_schema, REGISTRO, borradores=["identidad"])()
        assert con_borrador.secciones["identidad"].nombre_asistente == "Beto"
    print("OK: desde_postgres lee lo publicado y, si se pide, los borradores")

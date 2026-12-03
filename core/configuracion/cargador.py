"""Lo que el bot lee del motor de config en cada turno.

Cache corta para no consultar la BD en cada mensaje; con la BD caida (o una version que
ya no valida) el bot sigue con la ultima config buena, y si nunca leyo nada, con los
defaults del registro. El texto entra al prompt por `context_provider`
(ContextInjectionMiddleware): nunca al historial.
"""

import logging
import time
from collections.abc import Callable, Collection

import psycopg

from core.agent import ContextProvider
from core.configuracion import almacen
from core.configuracion.almacen import ConfigCargada, ConfigRechazada
from core.configuracion.secciones import RegistroSecciones, SeccionBase

logger = logging.getLogger(__name__)

TTL_SEGUNDOS = 30.0

LeerConfig = Callable[[], ConfigCargada]
# El fork decide como se vuelven texto sus secciones (mismo patron que context_provider).
ComoPrompt = Callable[[dict[str, SeccionBase]], str | None]


def por_defecto(registro: RegistroSecciones) -> ConfigCargada:
    """Todas las secciones con su default: lo que usa el bot si nunca pudo leer la BD."""
    secciones = {
        nombre: registro.validar(nombre, registro.obtener(nombre).default)
        for nombre in registro.nombres()
    }
    return ConfigCargada(None, secciones, {}, frozenset(registro.nombres()))


def desde_postgres(
    url: str, registro: RegistroSecciones, borradores: Collection[str] = ()
) -> LeerConfig:
    """Lector de la config: lo publicado mas los borradores de `borradores`.

    Args:
        url: URL de Postgres del agente.
        registro: Secciones del fork.
        borradores: Secciones que entran con su borrador (vacio para el bot).

    Returns:
        Funcion sin argumentos que abre una conexion y carga la config.
    """
    def leer() -> ConfigCargada:
        with psycopg.connect(url, connect_timeout=3) as conn:
            return almacen.cargar(conn, registro, borradores)

    return leer


def con_cache(
    leer: LeerConfig,
    respaldo: ConfigCargada,
    ttl_segundos: float = TTL_SEGUNDOS,
    reloj: Callable[[], float] = time.monotonic,
) -> LeerConfig:
    """Envuelve un lector con cache, ultima config buena y respaldo.

    Args:
        leer: Lector real (por ejemplo `desde_postgres`).
        respaldo: Config que se usa si nunca hubo una lectura buena.
        ttl_segundos: Cuanto dura una lectura (tambien una fallida).
        reloj: Reloj monotono; inyectable para pruebas.

    Returns:
        Lector que nunca truena: ante una falla regresa la ultima buena.
    """
    ultima = respaldo
    leida_en: float | None = None

    def cargar() -> ConfigCargada:
        nonlocal ultima, leida_en
        ahora = reloj()
        if leida_en is not None and ahora - leida_en < ttl_segundos:
            return ultima
        try:
            ultima = leer()
        except ConfigRechazada as exc:
            # El fork subio un esquema sin migrar lo publicado: es un bug de despliegue,
            # pero el bot no se queda mudo por eso.
            logger.error(
                "CONFIG: %s en %s; se usa la ultima buena", exc.codigo, exc.seccion or "?"
            )
        except Exception as exc:
            logger.warning(
                "CONFIG: no se pudo leer (%s); se usa la ultima buena", type(exc).__name__
            )
        # Tambien tras una falla: con la BD caida no se le pega en cada mensaje.
        leida_en = ahora
        return ultima

    return cargar


def con_config(
    cargar: LeerConfig,
    como_prompt: ComoPrompt,
    contexto_negocio: ContextProvider | None = None,
) -> ContextProvider:
    """Junta el texto de la config con el contexto del lead para inyectarlos por turno."""

    def proveedor(session_id: str) -> str | None:
        partes = [como_prompt(cargar().secciones)]
        if contexto_negocio is not None:
            partes.append(contexto_negocio(session_id))
        return "\n\n".join(p for p in partes if p) or None

    return proveedor

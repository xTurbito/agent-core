"""API /panel/config: lo que el panel (proxy server-side) le pide al motor de config.

Contrato: docs/contrato-panel-config.md. Todo rechazo responde {"codigo", "mensaje"}:
el codigo es estable para el panel, el mensaje es para la persona. Como un APIRouter no
puede registrar manejadores de errores (eso es de la app), las rutas usan `_RutaPanel`,
que convierte los rechazos dentro del propio router: el fork solo hace include_router.
"""

import logging
import secrets
from collections.abc import Callable, Coroutine, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from typing import Annotated, Any, Literal
from urllib.parse import unquote

import psycopg
from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from psycopg import Connection
from pydantic import BaseModel, Field, field_validator

from core.configuracion import almacen
from core.configuracion.almacen import Autor, ConfigCargada, ConfigRechazada
from core.configuracion.cargador import ComoPrompt
from core.configuracion.chat import LIMITE_SESIONES, ChatPrueba
from core.configuracion.secciones import RegistroSecciones
from core.settings import settings

Conectar = Callable[[], AbstractContextManager[Connection]]

logger = logging.getLogger(__name__)

NO_AUTORIZADO = "NO_AUTORIZADO"
PANEL_NO_CONFIGURADO = "PANEL_NO_CONFIGURADO"
PETICION_INVALIDA = "PETICION_INVALIDA"
CUERPO_DEMASIADO_GRANDE = "CUERPO_DEMASIADO_GRANDE"
BD_NO_DISPONIBLE = "BD_NO_DISPONIBLE"
ERROR_INTERNO = "ERROR_INTERNO"
CHAT_DESACTIVADO = "CHAT_DESACTIVADO"
AGENTE_FALLO = "AGENTE_FALLO"

MAX_NOTA = 500
# Una seccion de config es texto de comportamiento: 64 KB sobra (mismo tope que tenia Volt).
MAX_CUERPO_BYTES = 64 * 1024

_ESTADO_HTTP = {
    almacen.BORRADOR_DESACTUALIZADO: 409,
    almacen.VERSION_DESACTUALIZADA: 409,
    almacen.SIN_CAMBIOS: 409,
    almacen.ALMACEN_NO_VACIO: 409,
    almacen.NO_ENCONTRADA: 404,
    almacen.SECCION_DESCONOCIDA: 404,
    almacen.CONTENIDO_INVALIDO: 422,
    almacen.VERSION_INCOMPATIBLE: 422,
    LIMITE_SESIONES: 429,
}


class RechazoPanel(Exception):
    """Rechazo que no viene del almacen (autenticacion, configuracion del agente)."""

    def __init__(self, status: int, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.status = status
        self.codigo = codigo
        self.mensaje = mensaje


def _rechazo(status: int, codigo: str, mensaje: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"codigo": codigo, "mensaje": mensaje})


class _RutaPanel(APIRoute):
    # La autenticacion y la validacion del cuerpo corren DENTRO del manejador de la ruta,
    # asi que sus excepciones tambien pasan por aqui.
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def manejador(request: Request) -> Response:
            if await _cuerpo_excede(request):
                return _rechazo(
                    413, CUERPO_DEMASIADO_GRANDE, "La peticion pasa del tamano permitido (64 KB)."
                )
            try:
                return await original(request)
            except ConfigRechazada as exc:
                return _rechazo(_ESTADO_HTTP.get(exc.codigo, 400), exc.codigo, str(exc))
            except RechazoPanel as exc:
                return _rechazo(exc.status, exc.codigo, exc.mensaje)
            except RequestValidationError as exc:
                return _rechazo(422, PETICION_INVALIDA, _resumen_validacion(exc))
            except psycopg.DataError:
                # Texto que Postgres no guarda (por ejemplo el caracter NUL): es del cliente.
                return _rechazo(
                    422, PETICION_INVALIDA, "La peticion lleva caracteres que no se pueden guardar."
                )
            except psycopg.Error as exc:
                # Sin el detalle: el mensaje de psycopg puede traer host o usuario de la BD.
                logger.error("PANEL: la BD no respondio (%s)", type(exc).__name__)
                return _rechazo(
                    503, BD_NO_DISPONIBLE, "La base de datos del agente no responde. Reintenta."
                )
            except Exception:
                logger.exception("PANEL: error inesperado en %s", request.url.path)
                return _rechazo(500, ERROR_INTERNO, "Error inesperado. Revisa el log del agente.")

        return manejador


async def _cuerpo_excede(request: Request) -> bool:
    declarado = request.headers.get("content-length")
    if declarado is not None and declarado.isdigit() and int(declarado) > MAX_CUERPO_BYTES:
        return True
    # Sin Content-Length (chunked) se lee por partes y se corta en cuanto pasa el tope:
    # body() leeria TODO antes de medir, y aqui aun no se valida la clave.
    recibido = bytearray()
    async for parte in request.stream():
        recibido.extend(parte)
        if len(recibido) > MAX_CUERPO_BYTES:
            return True
    # Lo mismo que hace Request.body() de Starlette al leer: la ruta lo reusa de aqui.
    request._body = bytes(recibido)
    return False


def _resumen_validacion(exc: RequestValidationError) -> str:
    detalles = "; ".join(
        f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
    )
    return f"La peticion no es valida: {detalles}"


def exigir_clave_panel(authorization: str | None = Header(default=None)) -> None:
    """Exige 'Authorization: Bearer <PANEL_API_KEY>'. Sin la clave configurada rechaza todo."""
    if not settings.panel_api_key:
        raise RechazoPanel(503, PANEL_NO_CONFIGURADO, "El panel no esta configurado aqui.")
    esperado = f"Bearer {settings.panel_api_key}"
    # Se comparan bytes: compare_digest con un str no ASCII lanza TypeError (500 en vez de 401).
    if not authorization or not secrets.compare_digest(
        authorization.encode("utf-8", "surrogateescape"), esperado.encode("utf-8")
    ):
        raise RechazoPanel(401, NO_AUTORIZADO, "No autorizado.")


def _autor(
    x_panel_user: str | None = Header(default=None),
    x_panel_user_name: str | None = Header(default=None),
) -> Autor | None:
    # Confianza delegada: el agente guarda lo que dice el panel (ver el contrato).
    # El nombre llega percent-encoded porque los headers no aceptan acentos crudos.
    if not x_panel_user:
        return None
    return Autor(id=x_panel_user, nombre=unquote(x_panel_user_name) if x_panel_user_name else None)


AutorPanel = Annotated[Autor | None, Depends(_autor)]


@contextmanager
def conectar_postgres() -> Iterator[Connection]:
    """Una conexion por peticion a POSTGRES_URL; sin la URL el panel responde 503."""
    if not settings.postgres_url:
        raise RechazoPanel(503, PANEL_NO_CONFIGURADO, "El agente no tiene base de datos.")
    with psycopg.connect(settings.postgres_url, autocommit=True, connect_timeout=3) as conn:
        yield conn


class GuardarBorrador(BaseModel):
    """Cuerpo de PUT /borrador/{seccion}."""

    # El contenido llega como dict y lo valida el almacen con el modelo de la seccion, para
    # que lo invalido responda CONTENIDO_INVALIDO con la seccion, no un 422 generico.
    contenido: dict[str, Any]
    revision_base: int


class ConRevision(BaseModel):
    """Cuerpo de descartar y rebase: la revision que el panel tenia."""

    revision_base: int


class Publicar(BaseModel):
    """Cuerpo de POST /secciones/{seccion}/publicar."""

    revision: int
    nota: str | None = Field(default=None, max_length=MAX_NOTA)


class Revertir(BaseModel):
    """Cuerpo de POST /versiones/{numero}/revertir."""

    version_base: int
    nota: str | None = Field(default=None, max_length=MAX_NOTA)


class ChatPeticion(BaseModel):
    """Cuerpo de POST /chat."""

    session_id: str = Field(max_length=100)
    mensaje: str = Field(min_length=1, max_length=settings.max_message_length)
    borradores: list[str] | None = None

    @field_validator("session_id")
    @classmethod
    def _session_id_no_vacio(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("session_id no puede ir vacio")
        return v.strip()


def create_config_router(
    conectar: Conectar,
    registro: RegistroSecciones,
    como_prompt: ComoPrompt,
    chat: ChatPrueba | None = None,
) -> APIRouter:
    """`conectar` abre una conexion por peticion; `como_prompt` es el mismo que usa el bot.

    `chat` es el chat de prueba (opcional); ademas se enciende con PANEL_CHAT_ENABLED.
    """
    router = APIRouter(
        prefix="/panel/config",
        dependencies=[Depends(exigir_clave_panel)],
        route_class=_RutaPanel,
    )

    @router.get("/secciones")
    def secciones() -> list[dict[str, Any]]:
        return registro.describir()

    @router.get("/borrador")
    def ver_borrador() -> dict[str, Any]:
        with conectar() as conn:
            estado = almacen.ver_borrador(conn, registro)
        return {
            "ultima_version": estado.ultima_version,
            "secciones": {n: _estado(s) for n, s in estado.secciones.items()},
        }

    @router.get("/borrador/{seccion}")
    def ver_seccion(seccion: str) -> dict[str, Any]:
        with conectar() as conn:
            return _estado(almacen.ver_seccion(conn, registro, seccion))

    @router.put("/borrador/{seccion}")
    def guardar_borrador(
        seccion: str, req: GuardarBorrador, autor: AutorPanel
    ) -> dict[str, Any]:
        with conectar() as conn:
            return _estado(
                almacen.guardar_borrador(
                    conn, registro, seccion, req.contenido, req.revision_base, autor
                )
            )

    @router.post("/borrador/{seccion}/descartar")
    def descartar(
        seccion: str, req: ConRevision, autor: AutorPanel
    ) -> dict[str, Any]:
        with conectar() as conn:
            return _estado(almacen.descartar(conn, registro, seccion, req.revision_base, autor))

    @router.post("/borrador/{seccion}/rebase")
    def rebase(
        seccion: str, req: ConRevision, autor: AutorPanel
    ) -> dict[str, Any]:
        with conectar() as conn:
            return _estado(almacen.rebase(conn, registro, seccion, req.revision_base, autor))

    @router.post("/secciones/{seccion}/publicar")
    def publicar(
        seccion: str, req: Publicar, autor: AutorPanel
    ) -> dict[str, Any]:
        # No es idempotente: el panel NUNCA reintenta esta llamada (ver el contrato).
        with conectar() as conn:
            return _version(
                almacen.publicar(conn, registro, seccion, req.revision, req.nota, autor)
            )

    @router.get("/versiones")
    def historial() -> list[dict[str, Any]]:
        # Sin los snapshots: el panel lista; para ver uno usa /versiones/{numero}.
        with conectar() as conn:
            return [_resumen(v) for v in almacen.historial(conn)]

    @router.get("/versiones/{numero}")
    def ver_version(numero: int) -> dict[str, Any]:
        with conectar() as conn:
            return _version(almacen.ver_version(conn, numero))

    @router.post("/versiones/{numero}/revertir")
    def revertir(
        numero: int, req: Revertir, autor: AutorPanel
    ) -> dict[str, Any]:
        with conectar() as conn:
            return _version(
                almacen.revertir(conn, registro, numero, req.version_base, req.nota, autor)
            )

    @router.get("/vista-previa")
    def vista_previa(
        fuente: Literal["borrador", "publicada"] = "borrador",
        version: int | None = None,
        borradores: str | None = Query(default=None, description="secciones separadas por coma"),
    ) -> dict[str, Any]:
        # El mismo como_prompt() que usa el bot en cada turno, nunca una reconstruccion.
        with conectar() as conn:
            if version is not None:
                fuente_real = "version"
                config = almacen.cargar_version(conn, registro, version)
            elif fuente == "publicada":
                fuente_real = "publicada"
                config = almacen.cargar(conn, registro)
            else:
                fuente_real = "borrador"
                pedidos = (
                    [b.strip() for b in borradores.split(",") if b.strip()]
                    if borradores is not None
                    else list(registro.nombres())
                )
                config = almacen.cargar(conn, registro, pedidos)
        return _vista(fuente_real, config, como_prompt)

    @router.post("/chat")
    def chat_prueba(req: ChatPeticion) -> dict[str, Any]:
        # No se reintenta: gasta tokens y duplica el turno (ver el contrato).
        activo = _chat_activo(chat)
        try:
            r = activo.responder(req.session_id, req.mensaje, req.borradores)
        except (ConfigRechazada, psycopg.Error):
            raise  # _RutaPanel: 4xx del contrato, o 503 BD_NO_DISPONIBLE como el resto
        except Exception:
            # Sin el texto del mensaje en el log: solo la sesion de prueba.
            logger.exception("PANEL: el chat de prueba fallo (sesion %s)", req.session_id)
            raise RechazoPanel(
                502, AGENTE_FALLO, "El agente no pudo responder. Revisa el log del agente."
            ) from None
        return {
            "respuesta": r.respuesta,
            "version": r.version,
            "revisiones": r.revisiones,
            "herramientas_simuladas": r.herramientas_simuladas,
        }

    @router.post("/chat/{session_id}/reiniciar")
    def reiniciar_chat(session_id: Annotated[str, Path(max_length=100)]) -> dict[str, Any]:
        activo = _chat_activo(chat)
        # Misma normalizacion que POST /chat: si no, " a " responderia ok sin borrar "a".
        limpio = session_id.strip()
        if not limpio:
            raise RechazoPanel(422, PETICION_INVALIDA, "session_id no puede ir vacio.")
        activo.reiniciar(limpio)
        return {"ok": True}

    return router


def _chat_activo(chat: ChatPrueba | None) -> ChatPrueba:
    # Se revisa por peticion: apagar PANEL_CHAT_ENABLED no exige reconstruir el router.
    if chat is None or not settings.panel_chat_enabled:
        raise RechazoPanel(503, CHAT_DESACTIVADO, "El chat de prueba esta apagado en este agente.")
    return chat


def _vista(fuente: str, config: ConfigCargada, como_prompt: ComoPrompt) -> dict[str, Any]:
    return {
        "fuente": fuente,
        "version": config.version,
        "revisiones": config.revisiones,
        "sin_publicar": sorted(config.sin_publicar),
        "texto": como_prompt(config.secciones),
    }


def _estado(s: almacen.EstadoSeccion) -> dict[str, Any]:
    return {
        "nombre": s.nombre,
        "contenido": s.contenido,
        "revision": s.revision,
        "huella_base": s.huella_base,
        "cambios_sin_publicar": s.cambios_sin_publicar,
        "base_desactualizada": s.base_desactualizada,
        "sin_publicar": s.sin_publicar,
        "guardado_por": _autor_dict(s.guardado_por),
        "guardado_en": _fecha(s.guardado_en),
    }


def _resumen(v: almacen.Version) -> dict[str, Any]:
    return {
        "numero": v.numero,
        "huella": v.huella,
        "nota": v.nota,
        "revierte_a": v.revierte_a,
        "secciones_cambiadas": v.secciones_cambiadas,
        "publicada_por": _autor_dict(v.publicada_por),
        "publicada_en": _fecha(v.publicada_en),
    }


def _version(v: almacen.Version) -> dict[str, Any]:
    secciones = {
        nombre: {"esquema": contenido.get("esquema"), "contenido": contenido}
        for nombre, contenido in v.secciones.items()
    }
    return {**_resumen(v), "secciones": secciones}


def _autor_dict(a: Autor | None) -> dict[str, Any] | None:
    return {"id": a.id, "nombre": a.nombre} if a else None


def _fecha(f: datetime | None) -> str | None:
    return f.isoformat() if f else None

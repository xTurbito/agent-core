"""Chat de prueba del panel (contrato: docs/contrato-panel-config.md, POST /chat).

Sin LLM ni BD: un modelo falso que llama tools a traves del agente REAL de core
(build_agent + AgentRunner + InMemorySaver), y un lector de config falso.
"""

from collections.abc import Collection

from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from core.agent import build_agent
from core.configuracion.almacen import ConfigCargada, ConfigRechazada
from core.configuracion.api import create_config_router
from core.configuracion.chat import (
    LIMITE_SESIONES,
    PREFIJO_SESION,
    ChatPrueba,
    con_efecto,
    simular_efectos,
)
from core.configuracion.secciones import RegistroSecciones, SeccionBase
from core.runner import AgentRunner
from core.settings import settings


class Identidad(SeccionBase):
    nombre_asistente: str


REGISTRO = RegistroSecciones()
REGISTRO.registrar(
    "identidad", Identidad, titulo="Identidad", default={"esquema": 1, "nombre_asistente": "Bot"}
)
REGISTRO.registrar(
    "saludo", Identidad, titulo="Saludo", default={"esquema": 1, "nombre_asistente": "Hola"}
)

EFECTOS_REALES: list[str] = []
LECTURAS: list[str] = []


@tool
def agendar_cita(dia: str) -> str:
    """Agenda una cita real en la agenda del negocio."""
    EFECTOS_REALES.append(dia)
    return "Cita agendada."


@tool
def consultar_horario(dia: str) -> str:
    """Consulta el horario (solo lectura)."""
    LECTURAS.append(dia)
    return "Abrimos de 10 a 19."


con_efecto(agendar_cita)
HERRAMIENTAS = [agendar_cita, consultar_horario]


class ModeloFalso(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):  # create_agent liga tools; el falso las ignora
        return self


def _llamada(nombre: str, dia: str, id_: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": nombre, "args": {"dia": dia}, "id": id_}])


class Lector:
    def __init__(self) -> None:
        self.pedidos: list[tuple[str, ...]] = []

    def __call__(self, borradores: Collection[str]) -> ConfigCargada:
        self.pedidos.append(tuple(borradores))
        return ConfigCargada(
            version=4,
            secciones={
                n: Identidad(esquema=1, nombre_asistente="Ana") for n in REGISTRO.nombres()
            },
            revisiones=dict.fromkeys(borradores, 2),
            sin_publicar=frozenset(),
        )


class Reloj:
    def __init__(self) -> None:
        self.ahora = 0.0

    def __call__(self) -> float:
        return self.ahora


def _chat(respuestas, *, max_sesiones=20, ttl_segundos=3600.0, reloj=None) -> tuple:
    lector = Lector()
    chat = ChatPrueba(
        REGISTRO,
        lector,
        lambda secciones: f"Te llamas {secciones['identidad'].nombre_asistente}.",
        max_sesiones=max_sesiones,
        ttl_segundos=ttl_segundos,
        reloj=reloj or Reloj(),
    )
    modelo = ModeloFalso(messages=iter(respuestas))
    agente = build_agent(
        modelo,
        simular_efectos(HERRAMIENTAS),
        "Prueba.",
        checkpointer=InMemorySaver(),
        context_provider=chat.proveedor,
    )
    chat.runner = AgentRunner(agente)
    return chat, lector


def _rechazo(codigo: str, accion) -> None:
    try:
        accion()
    except ConfigRechazada as exc:
        assert exc.codigo == codigo, (exc.codigo, str(exc))
        return
    raise AssertionError(f"debio rechazar con {codigo}")


# Caso 1: simular_efectos cambia SOLO las tools que declaran efecto
simuladas = simular_efectos(HERRAMIENTAS)
assert simuladas[1] is consultar_horario, "las de solo lectura pasan tal cual"
falsa = simuladas[0]
assert falsa.name == "agendar_cita"
assert falsa.description == agendar_cita.description
assert falsa.args == agendar_cita.args, "el modelo ve el mismo esquema de argumentos"
texto = falsa.invoke({"dia": "lunes"})
assert EFECTOS_REALES == [], "la tool con efecto NO corre en el chat de prueba"
assert "simul" in texto.lower()
print("OK: solo las tools con efecto se simulan, con el mismo nombre y esquema")

# Caso 2: punta a punta: el agente llama la tool con efecto y la de lectura en un turno
chat, lector = _chat(
    [
        _llamada("consultar_horario", "lunes", "1"),
        _llamada("agendar_cita", "lunes", "2"),
        AIMessage(content="Listo, quedo agendada."),
    ]
)
r = chat.responder("ana-1", "Quiero cita el lunes", borradores=["identidad"])
assert r.respuesta == "Listo, quedo agendada."
assert r.herramientas_simuladas == ["agendar_cita"]
assert EFECTOS_REALES == [], "el efecto real nunca se ejecuto"
assert LECTURAS == ["lunes"], "las de solo lectura si corren"
assert r.version == 4 and r.revisiones == {"identidad": 2}
# El context_provider corre en cada llamada al modelo (aqui 3): todas con lo pedido.
assert lector.pedidos and set(lector.pedidos) == {("identidad",)}, lector.pedidos
print("OK: dry-run de punta a punta y la respuesta dice que se aplico")

# Caso 3: sin `borradores`, se aplican todos; seccion desconocida no llega al agente
chat, lector = _chat([AIMessage(content="Hola")])
r = chat.responder("ana-1", "Hola", borradores=None)
assert lector.pedidos == [("identidad", "saludo")]
assert r.herramientas_simuladas == []
_rechazo("SECCION_DESCONOCIDA", lambda: chat.responder("ana-1", "Hola", borradores=["faq"]))
assert len(lector.pedidos) == 1, "el rechazo no invoco al agente"
print("OK: borradores por default todos; desconocidos se rechazan antes del agente")

# Caso 4: la sesion de prueba vive en su propio hilo con prefijo, nunca el del lead
chat, _ = _chat([AIMessage(content="Hola")])
chat.responder("42", "Hola", borradores=None)
assert chat.runner.get_conversation_messages(f"{PREFIJO_SESION}42"), "hilo panel:42"
assert chat.runner.get_conversation_messages("42") == [], "el hilo del lead 42 no se toca"
print("OK: sesiones con prefijo panel:")

# Caso 5: limite de sesiones vivas; una sesion existente sigue hablando
chat, _ = _chat([AIMessage(content=f"r{i}") for i in range(4)], max_sesiones=2)
chat.responder("a", "hola", borradores=None)
chat.responder("b", "hola", borradores=None)
_rechazo(LIMITE_SESIONES, lambda: chat.responder("c", "hola", borradores=None))
assert chat.responder("a", "sigo", borradores=None).respuesta == "r2"
print("OK: limite de sesiones vivas")

# Caso 6: TTL: la sesion vencida se borra y libera su lugar
reloj = Reloj()
chat, _ = _chat(
    [AIMessage(content=f"r{i}") for i in range(3)], max_sesiones=1, ttl_segundos=60, reloj=reloj
)
chat.responder("a", "hola", borradores=None)
reloj.ahora = 60
chat.responder("b", "hola", borradores=None)
assert chat.runner.get_conversation_messages(f"{PREFIJO_SESION}a") == [], "vencida se borra"
print("OK: TTL borra las sesiones vencidas")

# Caso 7: reiniciar borra la conversacion
chat, _ = _chat([AIMessage(content="Hola")])
chat.responder("a", "hola", borradores=None)
chat.reiniciar("a")
assert chat.runner.get_conversation_messages(f"{PREFIJO_SESION}a") == []
print("OK: reiniciar borra la conversacion de prueba")

# Caso 8: por HTTP: desactivado, forma de la respuesta, 502, 429, reiniciar
CLAVE = "clave"
AUTH = {"Authorization": f"Bearer {CLAVE}"}
settings.panel_api_key = CLAVE


def _cliente(chat_prueba) -> TestClient:
    app = FastAPI()
    app.include_router(
        create_config_router(
            lambda: (_ for _ in ()).throw(AssertionError("el chat no abre la BD del panel")),
            REGISTRO,
            lambda s: "",
            chat=chat_prueba,
        )
    )
    return TestClient(app, raise_server_exceptions=False)


def _cuerpo(r, status: int, codigo: str) -> None:
    assert r.status_code == status, (r.status_code, r.text)
    assert r.json()["codigo"] == codigo and set(r.json()) == {"codigo", "mensaje"}, r.json()


chat, _ = _chat([AIMessage(content="Hola"), AIMessage(content="Otra")], max_sesiones=1)
MINIMO = {"session_id": "a", "mensaje": "x"}
settings.panel_chat_enabled = False
_cuerpo(
    _cliente(chat).post("/panel/config/chat", json=MINIMO, headers=AUTH),
    503,
    "CHAT_DESACTIVADO",
)
settings.panel_chat_enabled = True
_cuerpo(
    _cliente(None).post("/panel/config/chat", json=MINIMO, headers=AUTH),
    503,
    "CHAT_DESACTIVADO",
)
c = _cliente(chat)
_cuerpo(c.post("/panel/config/chat", json=MINIMO), 401, "NO_AUTORIZADO")
r = c.post(
    "/panel/config/chat",
    json={"session_id": "a", "mensaje": "Hola", "borradores": ["identidad"]},
    headers=AUTH,
)
assert r.status_code == 200, r.text
assert r.json() == {
    "respuesta": "Hola",
    "version": 4,
    "revisiones": {"identidad": 2},
    "herramientas_simuladas": [],
}
_cuerpo(
    c.post("/panel/config/chat", json={"session_id": "b", "mensaje": "x"}, headers=AUTH),
    429,
    LIMITE_SESIONES,
)
_cuerpo(
    c.post("/panel/config/chat", json={"session_id": "  ", "mensaje": "x"}, headers=AUTH),
    422,
    "PETICION_INVALIDA",
)
r = c.post("/panel/config/chat/a/reiniciar", headers=AUTH)
assert r.status_code == 200 and r.json() == {"ok": True}, r.text


class RunnerQueFalla:
    def responder(self, session_id: str, mensaje: str) -> str:
        raise RuntimeError("el LLM no respondio")

    def get_conversation_messages(self, session_id: str) -> list:
        return []

    def reset_thread(self, session_id: str) -> None:
        pass


chat_falla, _ = _chat([])
chat_falla.runner = RunnerQueFalla()
_cuerpo(
    _cliente(chat_falla).post(
        "/panel/config/chat", json={"session_id": "a", "mensaje": "x"}, headers=AUTH
    ),
    502,
    "AGENTE_FALLO",
)
print("OK: /chat por HTTP: desactivado, forma, 401, 429, 422, 502 y reiniciar")


# Caso 9 (verificador, fail-open): armar() aplica la simulacion; el fork no puede olvidarla
EFECTOS_REALES.clear()
chat_armado = ChatPrueba(REGISTRO, Lector(), lambda s: "Prueba.")
chat_armado.armar(
    ModeloFalso(messages=iter([_llamada("agendar_cita", "martes", "9"), AIMessage(content="Ok")])),
    HERRAMIENTAS,
    "Prueba.",
)
r = chat_armado.responder("z", "agenda", borradores=None)
assert EFECTOS_REALES == [], "armar() simula las tools con efecto"
assert r.herramientas_simuladas == ["agendar_cita"]
print("OK: armar() arma el agente de prueba con las tools simuladas")

# Caso 10 (verificador m2): limpiar una sesion vencida no bloquea a las demas
import threading  # noqa: E402


class RunnerLento:
    def __init__(self) -> None:
        self.soltar = threading.Event()

    def responder(self, session_id: str, mensaje: str) -> str:
        return "ok"

    def get_conversation_messages(self, session_id: str) -> list:
        return []

    def reset_thread(self, session_id: str) -> None:
        self.soltar.wait(timeout=5)  # como si esa sesion vencida estuviera a medio turno


reloj = Reloj()
lento_chat = ChatPrueba(REGISTRO, Lector(), lambda s: "", ttl_segundos=60, reloj=reloj)
lento_chat.runner = RunnerLento()
lento_chat.responder("a", "hola", borradores=None)
reloj.ahora = 61
limpiando = threading.Thread(target=lambda: lento_chat.responder("b", "hola", borradores=None))
limpiando.start()
otra = threading.Thread(target=lambda: lento_chat.responder("c", "hola", borradores=None))
otra.start()
otra.join(timeout=1)
bloqueada = otra.is_alive()
lento_chat.runner.soltar.set()
limpiando.join(timeout=5)
otra.join(timeout=5)
assert not bloqueada, "la sesion c no debe esperar a que se borre la vencida"
print("OK: borrar sesiones vencidas no bloquea a las demas")

# Caso 11 (verificador m5 y m6): BD caida en el chat -> 503; reiniciar limpia y valida el id
import psycopg  # noqa: E402


def _bd_caida(borradores):
    raise psycopg.OperationalError("connection refused")


chat_bd, _ = _chat([AIMessage(content="no llega")])
chat_bd._leer = _bd_caida
_cuerpo(
    _cliente(chat_bd).post("/panel/config/chat", json=MINIMO, headers=AUTH),
    503,
    "BD_NO_DISPONIBLE",
)
chat, _ = _chat([AIMessage(content="Hola")])
c = _cliente(chat)
c.post("/panel/config/chat", json={"session_id": "a", "mensaje": "Hola"}, headers=AUTH)
assert c.post("/panel/config/chat/%20a%20/reiniciar", headers=AUTH).json() == {"ok": True}
assert chat.runner.get_conversation_messages(f"{PREFIJO_SESION}a") == [], "' a ' es 'a'"
_cuerpo(c.post("/panel/config/chat/%20%20/reiniciar", headers=AUTH), 422, "PETICION_INVALIDA")
_cuerpo(c.post(f"/panel/config/chat/{'x' * 101}/reiniciar", headers=AUTH), 422, "PETICION_INVALIDA")
print("OK: BD caida en el chat -> 503; reiniciar normaliza y valida el session_id")

# Caso 12 (judgment-day S1): borrar una sesion vencida no se lleva la conversacion de quien
# la reusa en ese instante: quien la reusa espera a que termine el borrado.


class RunnerConMemoria:
    def __init__(self) -> None:
        self.conversaciones: dict[str, list[str]] = {}
        self.entro_a_borrar = threading.Event()
        self.soltar = threading.Event()

    def responder(self, session_id: str, mensaje: str) -> str:
        self.conversaciones.setdefault(session_id, []).append(mensaje)
        return "ok"

    def get_conversation_messages(self, session_id: str) -> list:
        return list(self.conversaciones.get(session_id, []))

    def reset_thread(self, session_id: str) -> None:
        self.entro_a_borrar.set()
        self.soltar.wait(timeout=5)
        self.conversaciones.pop(session_id, None)


reloj = Reloj()
reuso = ChatPrueba(REGISTRO, Lector(), lambda s: "", ttl_segundos=60, reloj=reloj)
reuso.runner = RunnerConMemoria()
reuso.responder("a", "vieja", borradores=None)
reloj.ahora = 61
borrador_hilo = threading.Thread(target=lambda: reuso.responder("b", "x", borradores=None))
borrador_hilo.start()
assert reuso.runner.entro_a_borrar.wait(timeout=5), "b empieza a borrar la sesion vencida a"
vuelve_a = threading.Thread(target=lambda: reuso.responder("a", "nueva", borradores=None))
vuelve_a.start()
vuelve_a.join(timeout=0.3)
reuso.runner.soltar.set()
borrador_hilo.join(timeout=5)
vuelve_a.join(timeout=5)
assert reuso.runner.conversaciones.get(f"{PREFIJO_SESION}a") == ["nueva"], (
    reuso.runner.conversaciones
)
print("OK: reusar una sesion mientras se borra no pierde la conversacion nueva")

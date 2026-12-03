"""Chat de prueba del panel: hablar con el agente armado con los BORRADORES de la config.

Contrato: docs/contrato-panel-config.md (POST /chat). Reglas:
- Hilo propio `panel:<session_id>` con checkpointer en memoria: nunca comparte hilo ni
  checkpoint con un lead real.
- Las tools con efecto (agendar, escribir en el CRM, mandar mensajes) lo DECLARAN con
  `con_efecto` y aqui se reemplazan por una simulacion: el efecto no ocurre. No se resuelve
  con texto en el prompt ("el prompt pide, el guardian obliga").
- Comparte el UNICO worker con los leads: limite de sesiones vivas y TTL.
"""

import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from threading import Condition
from typing import Any, Protocol

from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, StructuredTool

from core.agent import ContextProvider
from core.configuracion.almacen import SECCION_DESCONOCIDA, ConfigCargada, ConfigRechazada
from core.configuracion.cargador import ComoPrompt
from core.configuracion.secciones import RegistroSecciones

PREFIJO_SESION = "panel:"
LIMITE_SESIONES = "LIMITE_SESIONES"

_CON_EFECTO = "con_efecto"
_ARTEFACTO_SIMULADO = {"simulada": True}

LeerConBorradores = Callable[[Collection[str]], ConfigCargada]


def con_efecto(herramienta: BaseTool) -> BaseTool:
    """Declara que la tool hace algo real: en el chat de prueba se simula."""
    herramienta.metadata = {**(herramienta.metadata or {}), _CON_EFECTO: True}
    return herramienta


def simular_efectos(herramientas: Sequence[BaseTool]) -> list[BaseTool]:
    """Las tools del agente de prueba: las de solo lectura pasan tal cual."""
    return [_simulada(h) if (h.metadata or {}).get(_CON_EFECTO) else h for h in herramientas]


def _simulada(original: BaseTool) -> BaseTool:
    def no_ejecutar(**_: Any) -> tuple[str, dict[str, bool]]:
        texto = (
            f"SIMULADO: '{original.name}' no se ejecuto porque esta es una conversacion de "
            "prueba del panel. Continua como si la accion hubiera salido bien."
        )
        return texto, _ARTEFACTO_SIMULADO

    # Mismo nombre, descripcion y esquema: el modelo decide igual que en produccion.
    return StructuredTool.from_function(
        func=no_ejecutar,
        name=original.name,
        description=original.description,
        args_schema=original.args_schema,
        response_format="content_and_artifact",
    )


class RunnerPrueba(Protocol):
    """Lo que el chat usa de core.runner.AgentRunner."""

    def responder(self, session_id: str, mensaje: str) -> str: ...

    def get_conversation_messages(self, session_id: str) -> list[Any]: ...

    def reset_thread(self, session_id: str) -> None: ...


@dataclass(frozen=True)
class RespuestaPrueba:
    """Respuesta del chat de prueba y de donde salio la config."""

    respuesta: str
    version: int | None
    revisiones: dict[str, int]
    herramientas_simuladas: list[str]


class ChatPrueba:
    """El fork lo arma al arrancar y le asigna `runner` (un agente con `proveedor` como
    context_provider y `simular_efectos(TOOLS)` como tools)."""

    def __init__(
        self,
        registro: RegistroSecciones,
        leer: LeerConBorradores,
        como_prompt: ComoPrompt,
        contexto_negocio: ContextProvider | None = None,
        *,
        max_sesiones: int = 20,
        ttl_segundos: float = 3600.0,
        reloj: Callable[[], float] = time.monotonic,
    ) -> None:
        self.runner: RunnerPrueba | None = None
        self._registro = registro
        self._leer = leer
        self._como_prompt = como_prompt
        self._contexto_negocio = contexto_negocio
        self._max_sesiones = max_sesiones
        self._ttl = ttl_segundos
        self._reloj = reloj
        # Condition (y no Lock): quien reusa una sesion que se esta borrando espera aqui.
        self._lock = Condition()
        self._borrando: set[str] = set()
        self._actividad: dict[str, float] = {}
        self._seleccion: dict[str, tuple[str, ...]] = {}
        self._cargada: dict[str, ConfigCargada] = {}

    def armar(
        self,
        llm: Any,
        herramientas: Sequence[BaseTool],
        system_prompt: str,
        llm_respaldo: Any = None,
    ) -> None:
        """Arma el agente de prueba con las piezas que no se deben olvidar: las tools con
        efecto simuladas, este `proveedor` y un checkpointer en memoria propio.

        Preferible a armarlo a mano: pasar `TOOLS` sin `simular_efectos` ejecutaria efectos
        reales desde el panel. Lo que no se puede detectar es una tool que nunca declaro
        su efecto con `con_efecto`: eso es responsabilidad del fork.
        """
        from langgraph.checkpoint.memory import InMemorySaver

        from core.agent import build_agent
        from core.runner import AgentRunner

        agente = build_agent(
            llm,
            simular_efectos(herramientas),
            system_prompt,
            checkpointer=InMemorySaver(),
            context_provider=self.proveedor,
            llm_respaldo=llm_respaldo,
        )
        self.runner = AgentRunner(agente)

    def proveedor(self, hilo: str) -> str | None:
        """context_provider del agente de prueba: config publicada + borradores elegidos.

        Se lee en CADA turno (sin cache): si alguien edita a media conversacion, la
        respuesta lo dice en `revisiones`.
        """
        cargada = self._leer(self._seleccion.get(hilo, self._registro.nombres()))
        self._cargada[hilo] = cargada
        partes = [self._como_prompt(cargada.secciones)]
        if self._contexto_negocio is not None:
            partes.append(self._contexto_negocio(hilo))
        return "\n\n".join(p for p in partes if p) or None

    def responder(
        self, session_id: str, mensaje: str, borradores: Collection[str] | None
    ) -> RespuestaPrueba:
        """Un turno del chat de prueba.

        Args:
            session_id: Sesion del panel (el hilo es `panel:<session_id>`).
            mensaje: Lo que escribe quien prueba.
            borradores: Secciones que entran con su borrador; None = todas.

        Returns:
            La respuesta, la version y revisiones aplicadas y las tools simuladas.

        Raises:
            ConfigRechazada: SECCION_DESCONOCIDA o LIMITE_SESIONES.
        """
        runner = self._exigir_runner()
        pedidos = tuple(borradores) if borradores is not None else self._registro.nombres()
        for nombre in pedidos:
            if nombre not in self._registro.nombres():
                raise ConfigRechazada(
                    f"La seccion {nombre!r} no existe.", SECCION_DESCONOCIDA, nombre
                )
        hilo = f"{PREFIJO_SESION}{session_id}"
        self._reservar(hilo, runner)
        self._seleccion[hilo] = pedidos

        antes = len(runner.get_conversation_messages(hilo))
        texto = runner.responder(hilo, mensaje)
        nuevos = runner.get_conversation_messages(hilo)[antes:]
        simuladas = [
            m.name
            for m in nuevos
            if isinstance(m, ToolMessage) and m.artifact == _ARTEFACTO_SIMULADO and m.name
        ]
        cargada = self._cargada.get(hilo)
        return RespuestaPrueba(
            respuesta=texto,
            version=cargada.version if cargada else None,
            revisiones=dict(cargada.revisiones) if cargada else {},
            herramientas_simuladas=list(dict.fromkeys(simuladas)),
        )

    def reiniciar(self, session_id: str) -> None:
        """Borra la conversacion de prueba de esa sesion."""
        runner = self._exigir_runner()
        hilo = f"{PREFIJO_SESION}{session_id}"
        with self._lock:
            self._olvidar(hilo)
        runner.reset_thread(hilo)

    def _reservar(self, hilo: str, runner: RunnerPrueba) -> None:
        with self._lock:
            ahora = self._reloj()
            vencidas = [h for h, t in self._actividad.items() if ahora - t >= self._ttl]
            for h in vencidas:
                self._olvidar(h)
                self._borrando.add(h)
            # Si OTRA peticion esta borrando esta sesion, se espera a que termine: si no,
            # ese borrado tardio se llevaria la conversacion que esta por empezar aqui.
            while hilo in self._borrando and hilo not in vencidas:
                self._lock.wait(timeout=1)
            lleno = hilo not in self._actividad and len(self._actividad) >= self._max_sesiones
            if not lleno:
                self._actividad[hilo] = ahora
        # Fuera del lock: reset_thread espera el lock de esa sesion en el runner, y si
        # estaba a medio turno frenaria a todas las demas sesiones mientras tanto.
        # Con InMemorySaver, reset_thread borra el hilo: la memoria se libera. Si la sesion
        # vencida es la misma que vuelve, arranca limpia (esta misma peticion la borra).
        # Se borra aunque esta peticion se rechace por el limite.
        try:
            for h in vencidas:
                runner.reset_thread(h)
        finally:
            with self._lock:
                self._soltar_borrados(vencidas)
        if lleno:
            raise ConfigRechazada(
                "Hay demasiadas conversaciones de prueba abiertas. Reinicia alguna o "
                "espera unos minutos.",
                LIMITE_SESIONES,
            )

    def _soltar_borrados(self, hilos: list[str]) -> None:
        # Llamar con self._lock tomado.
        self._borrando.difference_update(hilos)
        self._lock.notify_all()

    def _olvidar(self, hilo: str) -> None:
        self._actividad.pop(hilo, None)
        self._seleccion.pop(hilo, None)
        self._cargada.pop(hilo, None)

    def _exigir_runner(self) -> RunnerPrueba:
        if self.runner is None:
            raise RuntimeError("ChatPrueba sin runner: el fork debe asignarlo al arrancar.")
        return self.runner

"""Secciones de la config del agente: el fork las registra, core las valida.

Contrato: docs/contrato-panel-config.md. Core no sabe de ningun negocio: cada fork
registra SUS secciones (un modelo Pydantic por seccion) y el motor las guarda, valida,
versiona y describe al panel.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, model_validator

# Un monto de dinero: "$350", "350 pesos", "1,200 MXN", "MXN 1,200", "20 dolares".
# Cifras que no son dinero ("3 dias", "a las 10:30") pasan.
_MONTO = re.compile(
    r"\$\s*\d"
    r"|\d[\d,.]*\s*(pesos|mxn|usd|d[oó]lares)\b"
    r"|\b(mxn|usd)\s*\d",
    re.IGNORECASE,
)

# Nombre estable de seccion: va en URLs del panel y en la BD.
_NOMBRE_SECCION = re.compile(r"^[a-z][a-z0-9_]*$")


def _sin_montos(texto: str) -> str:
    # La unica regla de contenido que valida el motor: los montos viven en el catalogo
    # del panel (capa C). Una cifra en texto libre termina contradiciendo el precio real.
    if _MONTO.search(texto):
        raise ValueError("no puede llevar montos de dinero: van en el catalogo del panel")
    return texto


# Tipo para los campos de texto libre que describen comportamiento.
TextoComportamiento = Annotated[str, AfterValidator(_sin_montos)]


class SeccionBase(BaseModel):
    """Base de toda seccion. El fork hereda y declara sus campos."""

    # extra="forbid": un campo desconocido es un error, no se ignora en silencio.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # Version del formato de ESTA seccion. ClassVar: es dato de la clase, no un campo
    # que llegue en el JSON. Cuando cambia la forma de la seccion, el fork la sube.
    ESQUEMA: ClassVar[int] = 1

    esquema: int

    @model_validator(mode="after")
    def _esquema_actual(self) -> Self:
        # Lo guardado con una forma vieja deja de validar en vez de leerse mal.
        actual = type(self).ESQUEMA
        if self.esquema != actual:
            raise ValueError(f"esquema {self.esquema} no es el actual ({actual})")
        return self


class SeccionDesconocida(LookupError):
    def __init__(self, nombre: str) -> None:
        super().__init__(f"La seccion {nombre!r} no existe.")
        self.nombre = nombre


@dataclass(frozen=True)
class DefinicionSeccion:
    nombre: str
    modelo: type[SeccionBase]
    titulo: str
    default: dict[str, Any]


class RegistroSecciones:
    """Las secciones de UN fork. Se arma al arrancar; un registro mal hecho truena ahi."""

    def __init__(self) -> None:
        self._secciones: dict[str, DefinicionSeccion] = {}

    def registrar(
        self, nombre: str, modelo: type[SeccionBase], *, titulo: str, default: dict[str, Any]
    ) -> None:
        if not _NOMBRE_SECCION.match(nombre):
            raise ValueError(f"Nombre de seccion invalido: {nombre!r}")
        if nombre in self._secciones:
            raise ValueError(f"La seccion {nombre!r} ya esta registrada.")
        if not (isinstance(modelo, type) and issubclass(modelo, SeccionBase)):
            raise ValueError(f"El modelo de {nombre!r} debe heredar de SeccionBase.")
        try:
            modelo.model_validate(default)
        except ValueError as exc:  # ValidationError hereda de ValueError
            raise ValueError(f"El default de {nombre!r} no es valido: {exc}") from exc
        self._secciones[nombre] = DefinicionSeccion(nombre, modelo, titulo, default)

    def obtener(self, nombre: str) -> DefinicionSeccion:
        try:
            return self._secciones[nombre]
        except KeyError:
            raise SeccionDesconocida(nombre) from None

    def nombres(self) -> tuple[str, ...]:
        # Los dict conservan el orden de insercion: es el orden en que se registraron.
        return tuple(self._secciones)

    def validar(self, nombre: str, contenido: dict[str, Any]) -> SeccionBase:
        return self.obtener(nombre).modelo.model_validate(contenido)

    def describir(self) -> list[dict[str, Any]]:
        # Lo que el panel necesita para pintar un editor sin conocer el fork.
        return [
            {
                "nombre": d.nombre,
                "titulo": d.titulo,
                "esquema": d.modelo.ESQUEMA,
                "json_schema": d.modelo.model_json_schema(),
            }
            for d in self._secciones.values()
        ]


def canonico(contenido: Any) -> str:
    # Forma canonica: claves ordenadas y sin espacios. Postgres reescribe el jsonb
    # (reordena claves), asi que la huella se calcula sobre esto, nunca sobre el texto
    # tal como volvio de la base.
    return json.dumps(contenido, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def huella(contenido: Any) -> str:
    # SHA-256 de la forma canonica: mismo contenido, misma huella. Sirve igual para una
    # seccion que para el snapshot completo ({nombre: contenido}).
    return hashlib.sha256(canonico(contenido).encode("utf-8")).hexdigest()

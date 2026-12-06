"""Secciones de la config del agente: el fork las registra, core las valida.

Contrato: docs/contrato-panel-config.md. Core no sabe de ningun negocio: cada fork
registra SUS secciones (un modelo Pydantic por seccion) y el motor las guarda, valida,
versiona y describe al panel.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Any, ClassVar, Final, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationInfo, model_validator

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


# Contexto que el motor pasa al validar una publicacion. Una seccion lo lee en un
# model_validator(mode="after") con info.context para exigir campos solo al publicar.
# Solo lectura: nadie puede mutar el diccionario compartido.
CONTEXTO_PUBLICAR: Final = MappingProxyType({"publicar": True})


def es_publicacion(info: ValidationInfo) -> bool:
    """True si esta validacion es la de publicar (no la de guardar borrador ni leer)."""
    return bool(info.context and info.context.get("publicar"))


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
    """La seccion pedida no esta registrada en este fork."""

    def __init__(self, nombre: str) -> None:
        super().__init__(f"La seccion {nombre!r} no existe.")
        self.nombre = nombre


@dataclass(frozen=True)
class DefinicionSeccion:
    """Lo que el fork registro de una seccion."""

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
        """Registra una seccion del fork.

        Args:
            nombre: Nombre estable (`^[a-z][a-z0-9_]*$`); va en URLs y en la BD.
            modelo: Modelo Pydantic que hereda de SeccionBase.
            titulo: Nombre para la persona en el panel.
            default: Contenido que usa el bot mientras la seccion no se publique.

        Raises:
            ValueError: Nombre invalido o repetido, modelo que no hereda de SeccionBase o
                default que no valida.
        """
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
        """La definicion de una seccion.

        Raises:
            SeccionDesconocida: Si no esta registrada.
        """
        try:
            return self._secciones[nombre]
        except KeyError:
            raise SeccionDesconocida(nombre) from None

    def nombres(self) -> tuple[str, ...]:
        """Los nombres en el orden en que se registraron."""
        # Los dict conservan el orden de insercion: es el orden en que se registraron.
        return tuple(self._secciones)

    def validar(self, nombre: str, contenido: dict[str, Any]) -> SeccionBase:
        """Valida contenido con el modelo de la seccion.

        Raises:
            SeccionDesconocida: Si no esta registrada.
            pydantic.ValidationError: Si el contenido no es valido.
        """
        return self.obtener(nombre).modelo.model_validate(contenido)

    def describir(self) -> list[dict[str, Any]]:
        """Lo que el panel necesita para pintar un editor sin conocer el fork."""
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
    """Forma canonica de un contenido: claves ordenadas, sin espacios, sin escapar acentos."""
    # Postgres reescribe el jsonb (reordena claves), asi que la huella se calcula sobre
    # esto, nunca sobre el texto tal como volvio de la base.
    return json.dumps(contenido, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def huella(contenido: Any) -> str:
    """SHA-256 de la forma canonica: mismo contenido, misma huella."""
    # Sirve igual para una seccion que para el snapshot completo ({nombre: contenido}).
    return hashlib.sha256(canonico(contenido).encode("utf-8")).hexdigest()

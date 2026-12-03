"""Registro de secciones del motor de config (contrato: docs/contrato-panel-config.md).

Puras: sin BD ni LLM. El fork registra sus secciones; core valida, describe y calcula
huellas sin saber de que negocio es.
"""

from typing import ClassVar

from pydantic import ValidationError

from core.configuracion.secciones import (
    RegistroSecciones,
    SeccionBase,
    SeccionDesconocida,
    TextoComportamiento,
    canonico,
    huella,
)


class Identidad(SeccionBase):
    nombre_asistente: str
    saludo: TextoComportamiento


class Politicas(SeccionBase):
    ESQUEMA: ClassVar[int] = 2
    anticipo: TextoComportamiento


def _identidad(**campos) -> dict:
    return {"esquema": 1, "nombre_asistente": "Ana", "saludo": "Hola, soy Ana.", **campos}


def _registro() -> RegistroSecciones:
    r = RegistroSecciones()
    r.registrar("identidad", Identidad, titulo="Identidad", default=_identidad())
    r.registrar(
        "politicas", Politicas, titulo="Politicas", default={"esquema": 2, "anticipo": "No."}
    )
    return r


def _rechaza(registro: RegistroSecciones, nombre: str, contenido: dict, motivo: str) -> str:
    try:
        registro.validar(nombre, contenido)
    except ValidationError as exc:
        return str(exc)
    raise AssertionError(f"debio rechazar: {motivo}")


def _registrar_falla(motivo: str, **kwargs) -> None:
    r = _registro()
    datos = {"nombre": "faq", "modelo": Identidad, "titulo": "FAQ", "default": _identidad()}
    datos.update(kwargs)
    try:
        r.registrar(
            datos["nombre"], datos["modelo"], titulo=datos["titulo"], default=datos["default"]
        )
    except ValueError:
        return
    raise AssertionError(f"registrar debio fallar: {motivo}")


# Caso 1: una seccion valida se acepta y se limpian los espacios de las orillas
registro = _registro()
seccion = registro.validar("identidad", _identidad(nombre_asistente="  Ana  "))
assert isinstance(seccion, Identidad)
assert seccion.nombre_asistente == "Ana"
print("OK: seccion valida se acepta limpia")

# Caso 2: cada seccion exige SU numero de esquema
_rechaza(registro, "identidad", {"nombre_asistente": "Ana", "saludo": "Hola"}, "sin esquema")
_rechaza(registro, "identidad", _identidad(esquema=2), "esquema de otra version")
assert registro.validar("politicas", {"esquema": 2, "anticipo": "Se pide anticipo."})
_rechaza(registro, "politicas", {"esquema": 1, "anticipo": "Se pide anticipo."}, "esquema viejo")
print("OK: cada seccion valida su propio esquema")

# Caso 3: un campo desconocido es un error, no se ignora en silencio
_rechaza(registro, "identidad", _identidad(color="rojo"), "campo desconocido")
print("OK: campos desconocidos se rechazan")

# Caso 4: una seccion no registrada responde SeccionDesconocida con su nombre
for intento in (lambda: registro.obtener("faq"), lambda: registro.validar("faq", {})):
    try:
        intento()
    except SeccionDesconocida as exc:
        assert exc.nombre == "faq"
    else:
        raise AssertionError("debio responder SeccionDesconocida")
print("OK: seccion desconocida se rechaza con su nombre")

# Caso 5: registrar mal falla al arrancar, no en el primer guardado
_registrar_falla("nombre repetido", nombre="identidad")
_registrar_falla("nombre con mayusculas", nombre="Faq")
_registrar_falla("nombre con espacios", nombre="preguntas frecuentes")
_registrar_falla("nombre vacio", nombre="")
_registrar_falla("modelo que no hereda de SeccionBase", modelo=dict)
_registrar_falla("default invalido", default={"esquema": 1})
print("OK: registros invalidos fallan al registrar")

# Caso 6: obtener regresa la definicion completa; nombres respeta el orden de registro
definicion = registro.obtener("politicas")
assert definicion.nombre == "politicas"
assert definicion.modelo is Politicas
assert definicion.titulo == "Politicas"
assert definicion.default == {"esquema": 2, "anticipo": "No."}
assert registro.nombres() == ("identidad", "politicas")
print("OK: definicion y orden de registro")

# Caso 7: describir le da al panel lo necesario para pintar el editor sin conocer el fork
descripcion = registro.describir()
assert [d["nombre"] for d in descripcion] == ["identidad", "politicas"]
assert descripcion[1]["titulo"] == "Politicas"
assert descripcion[1]["esquema"] == 2
assert "anticipo" in descripcion[1]["json_schema"]["properties"]
print("OK: describir trae titulo, esquema y json_schema")

# Caso 8: TextoComportamiento rechaza montos de dinero (la unica regla de contenido validada)
montos = [
    "Cuesta $350",
    "El anticipo es de $ 350",
    "Total $1,200.50",
    "Son 350 pesos",
    "Son 350 Pesos",
    "MXN 1,200 por sesion",
    "1,200 MXN por sesion",
    "350 mxn",
    "USD 20",
    "20 dolares",
    "20 dólares",
]
for texto in montos:
    error = _rechaza(registro, "politicas", {"esquema": 2, "anticipo": texto}, texto)
    assert "monto" in error.lower(), f"el error debe decir que son montos: {error}"

sin_montos = [
    "Se pide anticipo para apartar la cita.",
    "Confirma 3 dias antes.",
    "Abrimos a las 10:30.",
    "Son 2 sesiones.",
    "Solo mayores de 18.",
    "Los precios estan en pesos mexicanos.",
]
for texto in sin_montos:
    registro.validar("politicas", {"esquema": 2, "anticipo": texto})
print("OK: TextoComportamiento rechaza montos y deja pasar cifras que no son dinero")

# Caso 9: la huella no depende del orden de las claves y cambia con el contenido
a = {"identidad": _identidad(), "politicas": {"esquema": 2, "anticipo": "Sí, con anticipo."}}
b = {"politicas": {"anticipo": "Sí, con anticipo.", "esquema": 2}, "identidad": _identidad()}
assert canonico(a) == canonico(b)
assert "Sí" in canonico(a), "la forma canonica conserva acentos (sin escapar a \\u)"
assert " " not in canonico({"a": 1, "b": [1, 2]})
assert huella(a) == huella(b)
assert len(huella(a)) == 64
assert huella(a) != huella({**a, "politicas": {"esquema": 2, "anticipo": "No."}})
print("OK: huella canonica por seccion y por snapshot")

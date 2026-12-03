"""API /panel/config del motor de config (contrato: docs/contrato-panel-config.md).

La autenticacion se prueba sin BD; el flujo completo, con Postgres (TEST_POSTGRES_URL).
"""

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.configuracion.api import create_config_router
from core.configuracion.secciones import RegistroSecciones, SeccionBase, TextoComportamiento
from core.settings import settings
from tests._pg_temporal import conectar, schema_temporal, url_o_skip

CLAVE = "clave-del-panel"
AUTH = {"Authorization": f"Bearer {CLAVE}"}
ANA = {**AUTH, "X-Panel-User": "7", "X-Panel-User-Name": "Ana%20Mar%C3%ADa"}


class Identidad(SeccionBase):
    nombre_asistente: str


class Politicas(SeccionBase):
    anticipo: TextoComportamiento


REGISTRO = RegistroSecciones()
REGISTRO.registrar(
    "identidad", Identidad, titulo="Identidad", default={"esquema": 1, "nombre_asistente": "Bot"}
)
REGISTRO.registrar(
    "politicas", Politicas, titulo="Politicas", default={"esquema": 1, "anticipo": "No."}
)


def _como_prompt(secciones) -> str:
    return f"Te llamas {secciones['identidad'].nombre_asistente}. {secciones['politicas'].anticipo}"


def _cliente(conectar_fn) -> TestClient:
    app = FastAPI()
    app.include_router(create_config_router(conectar_fn, REGISTRO, _como_prompt))
    return TestClient(app)


@contextmanager
def _sin_bd() -> Iterator[None]:
    raise AssertionError("la autenticacion se resuelve antes de abrir la BD")
    yield


def _rechazo(r, status: int, codigo: str) -> None:
    assert r.status_code == status, (r.status_code, r.text)
    cuerpo = r.json()
    assert set(cuerpo) == {"codigo", "mensaje"}, cuerpo
    assert cuerpo["codigo"] == codigo, cuerpo
    assert cuerpo["mensaje"], "el mensaje es para la persona: no va vacio"


def _identidad(nombre: str) -> dict:
    return {"esquema": 1, "nombre_asistente": nombre}


# Caso 1: fail-closed: sin PANEL_API_KEY configurada rechaza todo con 503
settings.panel_api_key = None
cliente = _cliente(_sin_bd)
_rechazo(cliente.get("/panel/config/borrador", headers=AUTH), 503, "PANEL_NO_CONFIGURADO")
print("OK: sin PANEL_API_KEY responde 503 PANEL_NO_CONFIGURADO")

# Caso 2: token ausente, incorrecto o no ASCII -> 401, nunca 500
settings.panel_api_key = CLAVE
for headers in ({}, {"Authorization": "Bearer otra"}, {"Authorization": f"{CLAVE}"}):
    _rechazo(cliente.get("/panel/config/secciones", headers=headers), 401, "NO_AUTORIZADO")
# raise_server_exceptions=False: si algo truena, se ve como 500 en vez de explotar el test.
probe = TestClient(cliente.app, raise_server_exceptions=False)
no_ascii = {"Authorization": "Bearer clave-é".encode("latin-1")}
_rechazo(probe.get("/panel/config/secciones", headers=no_ascii), 401, "NO_AUTORIZADO")
print("OK: token ausente, incorrecto o no ASCII -> 401 NO_AUTORIZADO")

# Caso 3: la autenticacion va antes que validar el cuerpo (sin token no se filtra el esquema)
_rechazo(probe.put("/panel/config/borrador/identidad", json={"basura": True}), 401, "NO_AUTORIZADO")
_rechazo(probe.get("/panel/config/versiones/abc"), 401, "NO_AUTORIZADO")
print("OK: 401 antes que 422")

URL = url_o_skip("el flujo de /panel/config")

with schema_temporal(URL) as schema:

    @contextmanager
    def _conectar():
        with conectar(URL, schema) as conn:
            yield conn

    c = _cliente(_conectar)

    # Caso 4: GET /secciones describe lo que el fork registro
    r = c.get("/panel/config/secciones", headers=AUTH)
    assert r.status_code == 200, r.text
    assert [s["nombre"] for s in r.json()] == ["identidad", "politicas"]
    assert r.json()[0]["esquema"] == 1
    assert "nombre_asistente" in r.json()[0]["json_schema"]["properties"]
    print("OK: GET /secciones")

    # Caso 5: GET /borrador sin versiones: defaults marcados sin publicar
    r = c.get("/panel/config/borrador", headers=AUTH)
    assert r.status_code == 200, r.text
    estado = r.json()
    assert estado["ultima_version"] is None
    identidad = estado["secciones"]["identidad"]
    assert identidad["contenido"] == _identidad("Bot")
    assert identidad["sin_publicar"] is True and identidad["revision"] == 0
    assert identidad["cambios_sin_publicar"] is False
    assert identidad["base_desactualizada"] is False
    print("OK: GET /borrador con defaults")

    # Caso 6: PUT /borrador/{seccion} guarda con autoria; los rechazos usan {codigo, mensaje}
    r = c.put(
        "/panel/config/borrador/identidad",
        json={"contenido": _identidad("Ana"), "revision_base": 0},
        headers=ANA,
    )
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == 1
    assert r.json()["guardado_por"] == {"id": "7", "nombre": "Ana María"}
    assert r.json()["guardado_en"]
    assert c.get("/panel/config/borrador/identidad", headers=AUTH).json()["revision"] == 1

    viejo = {"contenido": _identidad("Beto"), "revision_base": 0}
    _rechazo(
        c.put("/panel/config/borrador/identidad", json=viejo, headers=AUTH),
        409,
        "BORRADOR_DESACTUALIZADO",
    )
    con_monto = {"contenido": {"esquema": 1, "anticipo": "Son $350"}, "revision_base": 0}
    _rechazo(
        c.put("/panel/config/borrador/politicas", json=con_monto, headers=AUTH),
        422,
        "CONTENIDO_INVALIDO",
    )
    sin_seccion = {"contenido": {}, "revision_base": 0}
    _rechazo(
        c.put("/panel/config/borrador/faq", json=sin_seccion, headers=AUTH),
        404,
        "SECCION_DESCONOCIDA",
    )
    _rechazo(c.get("/panel/config/borrador/faq", headers=AUTH), 404, "SECCION_DESCONOCIDA")
    _rechazo(
        c.put("/panel/config/borrador/identidad", json={"contenido": {}}, headers=AUTH),
        422,
        "PETICION_INVALIDA",
    )
    print("OK: PUT /borrador con autoria y rechazos en {codigo, mensaje}")

    # Caso 7: publicar crea la version 1 con autoria; publicar sin cambios -> 409
    r = c.post(
        "/panel/config/secciones/identidad/publicar",
        json={"revision": 1, "nota": "Primera"},
        headers=ANA,
    )
    assert r.status_code == 200, r.text
    v1 = r.json()
    assert v1["numero"] == 1 and v1["nota"] == "Primera"
    assert v1["secciones_cambiadas"] == ["identidad"]
    assert v1["publicada_por"] == {"id": "7", "nombre": "Ana María"}
    assert v1["secciones"] == {"identidad": {"esquema": 1, "contenido": _identidad("Ana")}}
    _rechazo(
        c.post("/panel/config/secciones/identidad/publicar", json={"revision": 2}, headers=AUTH),
        409,
        "SIN_CAMBIOS",
    )
    print("OK: publicar seccion")

    # Caso 8: historial sin contenido; ver una version; 404 si no existe
    c.put(
        "/panel/config/borrador/politicas",
        json={"contenido": {"esquema": 1, "anticipo": "Se pide anticipo."}, "revision_base": 0},
        headers=AUTH,
    )
    c.post("/panel/config/secciones/politicas/publicar", json={"revision": 1}, headers=AUTH)
    historial = c.get("/panel/config/versiones", headers=AUTH).json()
    assert [v["numero"] for v in historial] == [2, 1]
    assert "secciones" not in historial[0], "el historial no baja los snapshots"
    assert historial[0]["secciones_cambiadas"] == ["politicas"]
    assert c.get("/panel/config/versiones/1", headers=AUTH).json()["numero"] == 1
    _rechazo(c.get("/panel/config/versiones/9", headers=AUTH), 404, "NO_ENCONTRADA")
    print("OK: historial y versiones")

    # Caso 9: vista previa: borrador (todos o los pedidos), publicada o una version
    c.put(
        "/panel/config/borrador/identidad",
        json={"contenido": _identidad("Beto"), "revision_base": 2},
        headers=AUTH,
    )
    r = c.get("/panel/config/vista-previa", headers=AUTH)
    assert r.json() == {
        "fuente": "borrador",
        "version": 2,
        "revisiones": {"identidad": 3},
        "sin_publicar": [],
        "texto": "Te llamas Beto. Se pide anticipo.",
    }, r.json()
    r = c.get("/panel/config/vista-previa?fuente=publicada", headers=AUTH)
    assert r.json()["texto"] == "Te llamas Ana. Se pide anticipo."
    assert r.json()["fuente"] == "publicada" and r.json()["revisiones"] == {}
    r = c.get("/panel/config/vista-previa?version=1", headers=AUTH)
    assert r.json()["fuente"] == "version" and r.json()["version"] == 1
    assert r.json()["sin_publicar"] == ["politicas"]
    assert r.json()["texto"] == "Te llamas Ana. No."
    r = c.get("/panel/config/vista-previa?borradores=politicas", headers=AUTH)
    assert r.json()["texto"] == "Te llamas Ana. Se pide anticipo.", "solo los borradores pedidos"
    assert r.json()["revisiones"] == {}
    _rechazo(
        c.get("/panel/config/vista-previa?borradores=faq", headers=AUTH), 404, "SECCION_DESCONOCIDA"
    )
    _rechazo(c.get("/panel/config/vista-previa?version=9", headers=AUTH), 404, "NO_ENCONTRADA")
    _rechazo(
        c.get("/panel/config/vista-previa?fuente=otra", headers=AUTH), 422, "PETICION_INVALIDA"
    )
    print("OK: vista previa por fuente, con etiqueta de lo que se ve")

    # Caso 10: revertir exige ver la ultima version; descartar y rebase por HTTP
    _rechazo(
        c.post("/panel/config/versiones/1/revertir", json={"version_base": 1}, headers=AUTH),
        409,
        "VERSION_DESACTUALIZADA",
    )
    r = c.post(
        "/panel/config/versiones/1/revertir",
        json={"version_base": 2, "nota": "Sin anticipo"},
        headers=ANA,
    )
    assert r.status_code == 200, r.text
    assert r.json()["numero"] == 3 and r.json()["revierte_a"] == 1
    assert r.json()["publicada_por"]["nombre"] == "Ana María"

    r = c.get("/panel/config/borrador/identidad", headers=AUTH).json()
    assert r["cambios_sin_publicar"] and r["base_desactualizada"] is False
    base = {"revision_base": r["revision"]}
    r = c.post("/panel/config/borrador/identidad/rebase", json=base, headers=AUTH)
    assert r.status_code == 200, r.text
    r = c.post(
        "/panel/config/borrador/identidad/descartar",
        json={"revision_base": r.json()["revision"]},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    assert r.json()["contenido"] == _identidad("Ana") and not r.json()["cambios_sin_publicar"]
    vieja = {"revision_base": 0}
    _rechazo(
        c.post("/panel/config/borrador/identidad/descartar", json=vieja, headers=AUTH),
        409,
        "BORRADOR_DESACTUALIZADO",
    )
    print("OK: revertir, rebase y descartar por HTTP")

    # Caso 11 (regresion del verificador): NUL y textos que Postgres no guarda -> 422, nunca 500
    p = TestClient(c.app, raise_server_exceptions=False)
    rev_identidad = p.get("/panel/config/borrador/identidad", headers=AUTH).json()["revision"]
    con_nul = {
        "contenido": {"esquema": 1, "nombre_asistente": "a\u0000b"},
        "revision_base": rev_identidad,
    }
    _rechazo(p.put("/panel/config/borrador/identidad", json=con_nul, headers=AUTH), 422,
             "PETICION_INVALIDA")
    actual = p.get("/panel/config/borrador/politicas", headers=AUTH).json()["revision"]
    p.put(
        "/panel/config/borrador/politicas",
        json={"contenido": {"esquema": 1, "anticipo": "Nuevo."}, "revision_base": actual},
        headers=AUTH,
    )
    _rechazo(
        p.post(
            "/panel/config/secciones/politicas/publicar",
            json={"revision": actual + 1, "nota": "a\u0000b"},
            headers=AUTH,
        ),
        422,
        "PETICION_INVALIDA",
    )
    nul_en_autor = {**AUTH, "X-Panel-User": "7", "X-Panel-User-Name": "%00%C3%28"}
    _rechazo(
        p.post(
            "/panel/config/borrador/politicas/descartar",
            json={"revision_base": actual + 1},
            headers=nul_en_autor,
        ),
        422,
        "PETICION_INVALIDA",
    )
    print("OK: NUL en contenido, nota o autor -> 422 PETICION_INVALIDA")

    # Caso 12: el mensaje de CONTENIDO_INVALIDO es para la persona, sin internos de Pydantic
    r = p.put(
        "/panel/config/borrador/identidad",
        json={"contenido": {"esquema": 1}, "revision_base": 99},
        headers=AUTH,
    )
    _rechazo(r, 422, "CONTENIDO_INVALIDO")
    mensaje = r.json()["mensaje"]
    assert "nombre_asistente" in mensaje, mensaje
    for interno in ("input_value", "pydantic", "errors.pydantic.dev", "validation error for"):
        assert interno not in mensaje, f"{interno!r} no va en el mensaje: {mensaje}"
    print("OK: CONTENIDO_INVALIDO dice el campo, sin internos")

    # Caso 13: cuerpo demasiado grande -> 413 antes de tocar la BD
    enorme = {"contenido": {"esquema": 1, "nombre_asistente": "x" * 70_000}, "revision_base": 0}
    _rechazo(p.put("/panel/config/borrador/identidad", json=enorme, headers=AUTH), 413,
             "CUERPO_DEMASIADO_GRANDE")
    print("OK: cuerpo de mas de 64 KB -> 413")


# Caso 14 (regresion del verificador): BD caida -> 503 BD_NO_DISPONIBLE, nunca 500
@contextmanager
def _bd_caida():
    raise psycopg.OperationalError("connection refused (host=secreto password=no-sale)")
    yield


r = TestClient(_cliente(_bd_caida).app, raise_server_exceptions=False).get(
    "/panel/config/borrador", headers=AUTH
)
_rechazo(r, 503, "BD_NO_DISPONIBLE")
assert "secreto" not in r.text and "password" not in r.text, "no se filtra la conexion"
print("OK: BD caida -> 503 BD_NO_DISPONIBLE sin filtrar la conexion")


# Caso 15 (judgment-day J1): sin Content-Length (chunked) se deja de leer al pasar 64 KB.
# Directo por ASGI: el TestClient leeria todo del lado del cliente y no mediria al servidor.
import asyncio  # noqa: E402
import json  # noqa: E402


async def _put_chunked(app, partes: list[bytes]) -> tuple[int, dict, int]:
    pedidos = {"n": 0}
    respuesta: dict = {"status": 0, "cuerpo": b""}

    async def receive():
        pedidos["n"] += 1
        return {
            "type": "http.request",
            "body": partes[pedidos["n"] - 1],
            "more_body": pedidos["n"] < len(partes),
        }

    async def send(mensaje):
        if mensaje["type"] == "http.response.start":
            respuesta["status"] = mensaje["status"]
        elif mensaje["type"] == "http.response.body":
            respuesta["cuerpo"] += mensaje.get("body", b"")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "PUT",
        "scheme": "http",
        "path": "/panel/config/borrador/identidad",
        "raw_path": b"/panel/config/borrador/identidad",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"authorization", f"Bearer {CLAVE}".encode()),
            (b"content-type", b"application/json"),
            (b"transfer-encoding", b"chunked"),
        ],
        "client": ("test", 1),
        "server": ("test", 80),
    }
    await app(scope, receive, send)
    return respuesta["status"], json.loads(respuesta["cuerpo"]), pedidos["n"]


status, cuerpo, pedidos = asyncio.run(_put_chunked(_cliente(_sin_bd).app, [b"x" * 8192] * 100))
assert status == 413 and cuerpo["codigo"] == "CUERPO_DEMASIADO_GRANDE", (status, cuerpo)
assert pedidos <= 10, f"el servidor pidio {pedidos} chunks de 100: debe cortar al pasar 64 KB"
print("OK: un cuerpo chunked grande se corta sin leerlo completo")

# Un cuerpo chunked chico si llega a la ruta: se valida (aqui falta revision_base -> 422).
chico = [b'{"contenido": ', b'{"esquema": 1}}']
status, cuerpo, _ = asyncio.run(_put_chunked(_cliente(_sin_bd).app, chico))
assert status == 422 and cuerpo["codigo"] == "PETICION_INVALIDA", (status, cuerpo)
assert "revision_base" in cuerpo["mensaje"], cuerpo
print("OK: un cuerpo chunked chico llega completo a la ruta")

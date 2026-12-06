# Contrato HTTP de `/panel/config` (motor de config por seccion)

Estado: propuesta v2 (2026-12-02), acordada entre dos forks; pendiente de revision
antes de implementar.

Este documento fija lo que el panel (modulo `Agente` de LayoutSystem, proxy .NET)
le pide al agente. El motor vive en `core/` y es igual para todos los forks; cada
fork solo registra SUS secciones. Si el contrato cambia, cambia aqui primero.

## Las 3 capas y su dueno

| Capa | Donde vive | Que guarda |
|---|---|---|
| A. Motor de config | `core/` de agent-core | Comportamiento del agente: identidad, politicas, frases, umbrales, secuencias, FAQ |
| B. Modulo `Agente` | LayoutSystem (`api-layout` + `front-layout`) | Nada propio: proxy server-side + UI. Login, permisos y auditoria fuerte |
| C. Datos de dominio | Tablas del panel de cada negocio | Lo que tambien usa la operacion o se amarra por llave: servicios, promos que se cobran, anuncio -> servicio |

Regla: el documento del agente describe COMPORTAMIENTO. Precios, montos y fechas
van en la capa C y el agente los lee por la API de dominio (`/agent/*` en la Agenda).

Llegada del modulo B: a un panel derivado de LayoutSystem que conserva los namespaces
`apilayout.*`, por `git merge upstream/main`; a los forks que renombraron sus namespaces,
como port explicito (un merge no resuelve los `using`).

## Modelo

- **Seccion**: una parte del documento con nombre estable (`identidad`, `politicas`,
  `faq`...), un modelo Pydantic y un numero de `esquema` propio. El fork las registra:

  ```python
  registrar_seccion("politicas", Politicas, titulo="Politicas")  # Politicas.esquema = 1
  ```

  y le pasa al motor `como_prompt(secciones: dict[str, BaseModel]) -> str` (mismo patron
  que `context_provider` en `core/agent.py`).
- **Borrador por seccion**: cada seccion tiene su propio borrador con `revision`
  (concurrencia optimista) y `huella_base` (la huella de la seccion publicada de la que
  partio). Editar `politicas` no toca el borrador de `faq`.
- **Version global (snapshot)**: cada version, numerada 1, 2, 3..., guarda el documento
  COMPLETO (todas las secciones). Publicar la seccion X crea la version N+1 = la ultima
  publicada con X reemplazada por su borrador. Asi "que config corria el bot a las
  15:00" es una sola fila y revertir es atomico.
- **Huella**: SHA-256 de la forma canonica (claves ordenadas, sin espacios). Se calcula
  por seccion y sobre el snapshot completo; "sin cambios" compara la huella de la
  seccion del borrador contra la de la ultima version.
- **Lo que lee el bot**: la ultima version publicada (cache de 30 s y ultima buena si la
  BD falla). El chat de prueba lee la ultima version con los borradores encima (todos, o
  los que pida; ver `POST /chat`).
- **Default por seccion**: cada seccion declara un default al registrarse. Si nunca se ha
  publicado nada, o la seccion es nueva y no existe en el ultimo snapshot, el bot usa ese
  default y la API la marca `"sin_publicar": true` (la vista previa lo muestra).
- **El snapshot solo cubre la capa A.** "Que config corria el bot a las 15:00" responde
  por el COMPORTAMIENTO; los datos de la capa C (precios, promos, catalogo) se leen en vivo
  y no tienen version aqui. El historial no sirve como auditoria de precios.
- **Ids estables en listas**: los items de una lista dentro de una seccion (instrucciones,
  preguntas de FAQ) llevan `id` estable (uuid generado al crearlos). Sin id, la posicion
  es la identidad, y mover o borrar filas mientras otra se edita corrompe la edicion.

## Concurrencia

- **Publicar y revertir se serializan.** Dentro de la transaccion se toma
  `LOCK TABLE <versiones> IN EXCLUSIVE MODE` ANTES de leer la ultima version; N+1 se
  calcula con el lock tomado. Deja leer, bloquea a cualquier otro que publique, y es por
  schema (un advisory lock seria global a la BD y frenaria a otros forks del servidor).
  Dos publicaciones simultaneas de secciones distintas producen N+1 y N+2, y la segunda
  incluye la primera. Nunca un 500 por violar el unique de `numero`, nunca un snapshot
  que pierda la otra seccion.
- **Guardar borrador** se serializa por seccion (`FOR UPDATE` de su fila) y compara
  `revision_base`.

## Autenticacion y autoria

- `Authorization: Bearer <PANEL_API_KEY>` en todas las rutas. Fail-closed: sin
  `PANEL_API_KEY` configurada responde 503; token ausente, incorrecto o con caracteres
  no ASCII responde 401 (nunca 500). La clave solo vive en el backend del panel.
- `X-Panel-User`: id del usuario del panel. `X-Panel-User-Name`: su nombre,
  percent-encoded en UTF-8 (los headers HTTP no aceptan acentos crudos). Opcionales; el
  agente los guarda en `publicada_por` de las versiones y en `guardado_por` del borrador.
- **Confianza delegada**: cualquiera con `PANEL_API_KEY` puede poner esos headers. La
  auditoria fuerte es la del panel .NET (`IAuditLogService` + `ICurrentUserContext`); la
  del agente es informativa.

## Formato de errores

Todo rechazo responde `{"codigo": "...", "mensaje": "..."}`. `codigo` es estable para el
front; `mensaje` es para la persona y no lleva datos internos.

| codigo | HTTP | Cuando |
|---|---|---|
| `NO_AUTORIZADO` | 401 | Token ausente o incorrecto |
| `PANEL_NO_CONFIGURADO` | 503 | Falta `PANEL_API_KEY` o la BD |
| `SECCION_DESCONOCIDA` | 404 | La seccion no esta registrada en este fork |
| `NO_ENCONTRADA` | 404 | No existe esa version |
| `CONTENIDO_INVALIDO` | 422 | El contenido no pasa el modelo de la seccion (incluye la regla de cifras) |
| `BORRADOR_DESACTUALIZADO` | 409 | `revision_base`/`revision` no es la actual del borrador |
| `VERSION_DESACTUALIZADA` | 409 | La seccion publicada cambio desde que se empezo el borrador, o `version_base` no es la ultima |
| `SIN_CAMBIOS` | 409 | Publicar una seccion igual a la publicada |
| `VERSION_INCOMPATIBLE` | 422 | Revertir a (o ver) una version cuyo contenido no pasa los esquemas actuales |
| `PETICION_INVALIDA` | 422 | El cuerpo o los parametros no tienen la forma de la ruta (falta `revision_base`, `fuente` desconocida, caracteres que no se pueden guardar como NUL...) |
| `CUERPO_DEMASIADO_GRANDE` | 413 | El cuerpo pasa de 64 KB |
| `BD_NO_DISPONIBLE` | 503 | La BD del agente no responde (reintentable) |
| `ERROR_INTERNO` | 500 | Error inesperado; el detalle queda en el log del agente, nunca en el mensaje |

Excepcion: una ruta que no existe (404) o un metodo no permitido (405) los responde la
app de FastAPI fuera del router, con su formato `{"detail": ...}`. El panel solo llama
rutas de este contrato.
| `CHAT_DESACTIVADO` | 503 | El chat de prueba esta apagado por env |
| `LIMITE_SESIONES` | 429 | Se alcanzo el maximo de sesiones de prueba vivas |
| `AGENTE_FALLO` | 502 | El agente no pudo responder en el chat de prueba |

## Rutas

Todas bajo `/panel/config`. Cuerpos y respuestas en JSON, claves en snake_case.

### `GET /secciones`

Las secciones registradas, para que el panel pinte el editor sin conocer el fork.

```json
[{"nombre": "politicas", "titulo": "Politicas", "esquema": 1, "json_schema": {...}}]
```

`json_schema` sale de `Modelo.model_json_schema()`. Es el editor generico de RESPALDO:
el modulo B puede registrar un editor propio por seccion (listas ordenadas, textos largos
con contador, vista previa en linea) y usar `json_schema` solo cuando no hay uno.

### `GET /borrador`

Estado de todas las secciones.

```json
{
  "ultima_version": 7,
  "secciones": {
    "politicas": {"contenido": {...}, "revision": 3, "huella_base": "ab12...",
                  "cambios_sin_publicar": true, "base_desactualizada": false,
                  "guardado_por": {"id": "42", "nombre": "Ana"}, "guardado_en": "..."}
  }
}
```

- `contenido` es el borrador si existe; si no, lo publicado de esa seccion (o `null` si
  nunca se ha publicado).
- `base_desactualizada`: la seccion publicada cambio despues de empezar este borrador
  (alguien revirtio, o publico esa misma seccion). Publicar da 409 hasta hacer
  `POST /borrador/{seccion}/rebase`; el panel muestra la diferencia antes.
- `sin_publicar`: la seccion nunca se ha publicado; `contenido` es su default.

### `GET /borrador/{seccion}`

Lo mismo para una sola seccion.

### `PUT /borrador/{seccion}`

```json
{"contenido": {...}, "revision_base": 3}
```

Valida `contenido` con el modelo de la seccion (422 si no pasa), exige
`revision_base == revision` actual (409 `BORRADOR_DESACTUALIZADO`) y sube `revision` en 1.
Responde el estado de la seccion como en `GET /borrador/{seccion}`.

### `POST /borrador/{seccion}/descartar`

```json
{"revision_base": 4}
```

Tira el borrador de esa seccion; vuelve a lo publicado. Responde el estado de la seccion.

### `POST /borrador/{seccion}/rebase`

```json
{"revision_base": 4}
```

Sale de `base_desactualizada` SIN perder lo editado: conserva `contenido`, mueve
`huella_base` a la seccion publicada actual, apaga la bandera y sube `revision`. Se usa
despues de que la persona vio la diferencia (`GET /versiones/{ultima}` contra su
borrador). Exige `revision_base` (409 `BORRADOR_DESACTUALIZADO`). Si la bandera ya
estaba apagada, no cambia nada y responde el estado actual.

### `POST /secciones/{seccion}/publicar`

```json
{"revision": 4, "nota": "Horario de diciembre"}
```

- Exige `revision` == la actual del borrador (409 `BORRADOR_DESACTUALIZADO`).
- Exige que la seccion publicada no haya cambiado desde `huella_base`
  (409 `VERSION_DESACTUALIZADA`; la salida es `rebase`, no descartar). Que OTRA seccion
  se publique mientras tanto no estorba.
- Corre con el lock de publicacion tomado (ver Concurrencia).
- Vuelve a validar el contenido con el modelo actual. 409 `SIN_CAMBIOS` si la seccion es
  igual a la publicada.
- Crea la version N+1 (snapshot completo) en la misma transaccion en que consume el
  borrador. Responde la version creada (formato de `GET /versiones/{numero}`).

**No es idempotente: el proxy NUNCA reintenta esta llamada.** Si la respuesta se pierde,
se consulta `GET /versiones` y se decide.

### `GET /versiones`

Historial, de la mas nueva a la mas vieja, sin contenido:

```json
[{"numero": 8, "huella": "...", "nota": "...", "revierte_a": null,
  "secciones_cambiadas": ["politicas"], "publicada_por": {"id": "42", "nombre": "Ana"},
  "publicada_en": "2026-12-02T18:00:00+00:00"}]
```

`secciones_cambiadas` permite el historial con diff sin bajar cada snapshot.

### `GET /versiones/{numero}`

Lo anterior mas `"secciones": {"politicas": {"esquema": 1, "contenido": {...}}, ...}`.

### `POST /versiones/{numero}/revertir`

```json
{"version_base": 8, "nota": "Regresa a antes de la promo"}
```

- Exige `version_base` == la ultima version (409 `VERSION_DESACTUALIZADA`): no se revierte
  encima de algo que no se ha visto.
- Valida cada seccion de la version `numero` contra los esquemas ACTUALES. Si alguna no
  pasa (por ejemplo, era `esquema: 1` y ya se va en el 2 sin migracion), responde 422
  `VERSION_INCOMPATIBLE` nombrando la seccion; nunca 500.
- Crea la version N+1 con ese snapshot completo y `revierte_a = numero`, con el lock de
  publicacion tomado. Los borradores con cambios se conservan y quedan con
  `base_desactualizada = true` (salida: `rebase`).
- No es idempotente: mismo trato que publicar.

### `GET /vista-previa`

`?fuente=borrador` (default), `?fuente=publicada` o `?version=N`. Con `fuente=borrador`
acepta `?borradores=politicas,faq` para aplicar solo esos (default: todos).

```json
{"fuente": "borrador", "version": 8, "revisiones": {"politicas": 4}, "sin_publicar": ["faq"],
 "texto": "..."}
```

`fuente` vale `borrador`, `publicada` o `version`. `sin_publicar` son las secciones que
entraron con su default.

`texto` sale del mismo `como_prompt()` que usa el agente en cada turno, nunca de una
reconstruccion en el front. `fuente` y `revisiones` dicen exactamente que se esta viendo:
el panel lo muestra como etiqueta.

### `POST /chat`

```json
{"session_id": "ana-1", "mensaje": "Hola, cuanto cuesta?", "borradores": ["politicas"]}
```

`borradores` es opcional: que secciones aplicar con su borrador (las demas van con lo
publicado). Default: todas. Asi quien prueba su seccion no ve el borrador a medias de
otra persona; `revisiones` en la respuesta dice exactamente que se aplico.

```json
{"respuesta": "...", "version": 8, "revisiones": {"politicas": 4},
 "herramientas_simuladas": ["agendar_cita"]}
```

- Habla con el agente armado con la ultima version + todos los borradores, leidos en
  cada turno. Cada respuesta dice con que `version` y `revisiones` se genero: si alguien
  edita a media conversacion, el panel lo marca en vez de parecer un bug.
- El agente usa la sesion `panel:<session_id>`, con checkpointer en memoria: nunca
  comparte hilo ni checkpoint con un lead real.
- Sin senales ni handoff (solo corren en el canal real).
- Si la BD no responde al leer la config del turno: 503 `BD_NO_DISPONIBLE`, igual que el
  resto de la API.
- **Tools con efecto en dry-run**: la tool lo DECLARA en su definicion (registro de core)
  y core la envuelve: en sesiones `panel:` no ejecuta el efecto, regresa un resultado
  simulado y aparece en `herramientas_simuladas`. No se resuelve con texto en el prompt.
  Las tools de solo lectura corren normal.
- Limites (comparten el UNICO worker con los leads): `PANEL_CHAT_ENABLED` (apagado ->
  503 `CHAT_DESACTIVADO`), maximo de sesiones vivas `PANEL_CHAT_MAX_SESIONES`
  (429 `LIMITE_SESIONES`) y TTL `PANEL_CHAT_TTL_MINUTOS` tras el que la sesion se borra.

### `POST /chat/{session_id}/reiniciar`

Borra esa conversacion de prueba. Responde `{"ok": true}`.

## Validacion del contenido

- Cada seccion lleva `"esquema": N`; sin el, o con otro numero, 422.
- **Regla de cifras (la unica regla de contenido que se valida)**: los campos de texto
  libre usan el tipo `TextoComportamiento` de core, que rechaza montos de dinero
  (`$350`, `350 pesos`, `MXN 1,200`). Los montos van en la capa C. Ejemplo de rechazo:
  `"mensaje": "El campo politicas.anticipo no puede llevar montos ($350): van en el catalogo."`
- **Contexto de publicacion**: al publicar, el motor valida con `CONTEXTO_PUBLICAR`
  (`{"publicar": True}`); guardar borrador, leer, cargar versiones y revertir validan sin el.
  Una seccion exige campos solo al publicar con `es_publicacion(info)` (de
  `core.configuracion.secciones`) en un `model_validator(mode="after")`; asi el borrador y
  el historial aceptan el campo vacio y publicar responde 422 `CONTENIDO_INVALIDO`.
- **Contenido como lo lee el bot**: GET borrador y GET seccion devuelven el contenido pasado
  por el modelo de la seccion, asi la migracion al leer de un fork (esquema viejo -> actual)
  aplica y el panel ve lo mismo que el bot. Si no valida, se devuelve crudo. `huella_base` y
  `base_desactualizada` siguen sobre las huellas guardadas (crudas); `cambios_sin_publicar`
  compara migrado contra migrado.
- La regla de "no nombrar cosas del catalogo" NO se valida: es guia en la vista previa.

## Reintentos del proxy

| Llamada | Reintento seguro |
|---|---|
| `GET *` | Si |
| `PUT /borrador/{seccion}` | No a ciegas: si la primera llego, el reintento da 409; recargar y decidir |
| `POST .../publicar`, `POST .../revertir` | Nunca |
| `POST /chat` | No (gasta tokens y duplica el turno) |

## Como lo conecta un fork

```python
from core.configuracion.api import conectar_postgres, create_config_router
from core.configuracion.cargador import con_cache, con_config, desde_postgres, por_defecto
from core.configuracion.chat import ChatPrueba, con_efecto
from core.configuracion.secciones import RegistroSecciones

REGISTRO = RegistroSecciones()
REGISTRO.registrar("politicas", Politicas, titulo="Politicas", default={...})
con_efecto(agendar_cita)  # la tool lo declara: en el chat de prueba se simula

# El bot: lo publicado, con cache y ultima buena.
leer = con_cache(desde_postgres(url, REGISTRO), por_defecto(REGISTRO))
agente = build_agent(llm, TOOLS, PROMPT, context_provider=con_config(leer, como_prompt))

# El chat de prueba: borradores elegidos, sin cache, tools con efecto simuladas.
chat = ChatPrueba(REGISTRO, lambda b: desde_postgres(url, REGISTRO, b)(), como_prompt,
                  max_sesiones=settings.panel_chat_max_sesiones,
                  ttl_segundos=settings.panel_chat_ttl_minutos * 60)
chat.armar(llm, TOOLS, PROMPT)  # aplica simular_efectos, proveedor y memoria propia

app.include_router(create_config_router(conectar_postgres, REGISTRO, como_prompt, chat=chat))
```

Tablas: migracion 101 de `scripts/setup_app_db.py` (los numeros 100+ son de core).

Limites del guard: `chat.armar` impide olvidar la simulacion, pero una tool que nunca
declaro `con_efecto` corre de verdad en el chat de prueba. Declararlo es parte de escribir
la tool. `con_efecto` va en la definicion: se lee al armar el agente.

## Fuera de este contrato

- Migrar los datos actuales de cada fork (documentos, tablas o constantes en codigo) a
  secciones: tarea de cada fork.
- **Importar historial (el motor DEBE permitirlo)**: una funcion de `core/` (no ruta HTTP)
  que inserta versiones existentes conservando `numero`, contenido, autor, fecha y nota,
  en vez de arrancar en la version 1. Solo corre sobre un almacen sin versiones y deja la
  secuencia de `numero` lista para que la siguiente publicacion sea la ultima importada + 1.
- Migraciones de `esquema` N -> N+1 de una seccion: el fork las escribe; el motor solo
  garantiza que lo viejo se rechaza con `VERSION_INCOMPATIBLE` y no con un 500.

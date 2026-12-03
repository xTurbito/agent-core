# motor-config

Objetivo: implementar en `core/configuracion/` el motor de config descrito en `docs/contrato-panel-config.md` (PR #12). Rama: `feat/motor-config-impl`, apilada sobre `feat/motor-config`. Delivery: ask-on-risk; push y PR los decide Miguel. Reparto: Claude escribe los tests (RED a la vista), Miguel implementa el codigo de produccion. Tests: scripts planos con assert (`.venv/bin/python -m tests.test_X`); los de BD usan Postgres temporal.

## Specs

- S1. El contrato es `docs/contrato-panel-config.md`; cualquier diferencia se corrige primero en el contrato.
- S2. Registro de secciones: el fork registra `{nombre: modelo Pydantic}` con titulo y default; cada modelo lleva su `esquema` propio; nombre desconocido -> `SECCION_DESCONOCIDA`. `core/` nunca importa de `app/`.
- S3. Huella: SHA-256 de la forma canonica (claves ordenadas, sin espacios), por seccion y por snapshot.
- S4. Regla de cifras: `TextoComportamiento` rechaza montos de dinero (`$350`, `350 pesos`, `MXN 1,200`); es la unica regla de contenido validada.
- S5. Almacen: borrador por seccion con `revision` y `huella_base`; version global snapshot; publicar/revertir serializados con lock; `descartar`, `rebase`; default + `sin_publicar`; `VERSION_INCOMPATIBLE` al revertir; autoria; importar historial.
- S6. El bot lee la ultima version (cache 30 s, ultima buena si la BD falla) via `context_provider`; el chat de prueba lee version + borradores elegidos.
- S7. API `/panel/config` segun el contrato, Bearer `PANEL_API_KEY` fail-closed, errores `{codigo, mensaje}`.
- S8. Chat de prueba: sesiones `panel:`, checkpointer en memoria, tools con efecto declaradas y simuladas, `PANEL_CHAT_ENABLED`, `PANEL_CHAT_MAX_SESIONES`, `PANEL_CHAT_TTL_MINUTOS`.

## Tasks

| ID | Specs | Ruta | Estado |
|---|---|---|---|
| T1 | S2, S3, S4 | inline: `core/configuracion/secciones.py` | hecho: 9/9, bateria 24/24, ruff y mypy limpios en lo nuevo |
| T2 | S5 | inline: migracion 101 + `core/configuracion/almacen.py` | hecho: 12/12 con Postgres, mutacion del lock detectada 3/3 |
| T3 | S6 | inline: `core/configuracion/cargador.py` | hecho: 6/6 (1 con Postgres) |
| T4 | S7 | inline: `core/configuracion/api.py` + `PANEL_API_KEY` | hecho: 10/10 (3 sin BD) |
| T5 | S8 | inline: chat de prueba + registro de tools con efecto | pendiente |

Rutas inline: Miguel teclea cada unidad; no hay razon para delegar escritores. Risk: item 3 (contrato que consumen los forks) -> verificador independiente antes de pedir merge.

## Log

- L1 (2026-12-02): Miguel: "si continuemos de nuestro lado como tal" (despues de abrir el PR #12 del contrato; el modulo B de LayoutSystem va despues de este motor, en serie). Sobre quien implementa: "Yo implemento".
- L2 (2026-12-02): T1 RED: `tests/test_config_secciones.py`.
- L3 (2026-12-02): Miguel: "siempreme pasa el codigo, se que escribes mas rapido que yo, pero me gusta leer lo que vas a implementar" y despues "na escribelo y ya despues lee el archivo de todo lo que escribiste, como revisor". T1 GREEN con codigo de Claude (validado antes en copia); Miguel revisa el archivo. 9/9, bateria 24/24, ruff limpio, mypy sin errores nuevos (8 previos en core). Risk: none (modulo nuevo, nadie lo importa aun).
- L4 (2026-12-02): Miguel: "si vas con eso". T2 RED (ImportError de `almacen`) -> GREEN con codigo de Claude: 12/12 contra Postgres local (schemas temporales), bateria 25/25, mypy sin errores nuevos; ruff solo marca E402/I001 de `setup_app_db.py`, patron previo de `sys.path`. Mutacion: sin el LOCK TABLE el caso 11 truena 3/3 con UniqueViolation. Decisiones: migracion 101 (100+ reservado a core: Jisa ya aplico su 6 y 7 y se saltaria una 6 de core); tablas `agent_motor_config_*` (no chocan con las `agent_config_*` de Jisa); `LOCK TABLE ... IN EXCLUSIVE MODE` en vez de advisory lock (por schema; contrato actualizado); la fila del borrador nunca se borra (contenido NULL = sin borrador) para que la revision siempre suba. Risk: item 4 (locks y orden de transacciones) -> verificador independiente.
- L5 (2026-12-02): T3 RED (ModuleNotFoundError) -> GREEN: `con_cache` (TTL, ultima buena con BD caida o VERSION_INCOMPATIBLE, espera el TTL tras una falla), `por_defecto` (defaults del registro si nunca leyo), `desde_postgres(url, registro, borradores)`, `con_config(cargar, como_prompt, contexto_negocio)`. 6/6, ruff limpio, mypy sin errores nuevos. Risk: none (modulo nuevo, nadie lo usa aun).
- L6 (2026-12-02): verificador independiente de T2: concurrencia PASA (stress de 12 hilos x 60 ops, 4 corridas: sin deadlock, versiones contiguas, sin secciones perdidas), huella_base/rebase/revision/importar PASAN. Bloqueador B1: `model_dump()` sin `mode="json"` daba TypeError (500) con uuid en listas (lo que recomienda el contrato). Corregido con regresion (caso 14, RED observado: "Object of type UUID is not JSON serializable"); recheck con la sonda del verificador: "uuid ok". Menor m3 corregido: revertir sin versiones -> NO_ENCONTRADA (caso 15). Menores aceptados: lecturas sin snapshot comun (instante mezclado), floats extremos cambian la huella, importar no revalida (documentado). Sondas: scratchpad/verify-t2/{stress,semantica}.py. Ademas `cargar_version` (caso 13) para la vista previa de T4. Almacen 15/15.
- L7 (2026-12-02): T4 RED (ModuleNotFoundError) -> GREEN: router `/panel/config` con todas las rutas del contrato salvo el chat (T5). Rechazos `{codigo, mensaje}` tambien para 401/503/422: un APIRouter no registra manejadores de errores, asi que `_RutaPanel` (APIRoute propia) los convierte dentro del router; el fork solo hace include_router. Nuevo codigo `PETICION_INVALIDA` (cuerpo mal formado) y `sin_publicar` en la vista previa: agregados al contrato. Autoria con `X-Panel-User` + `X-Panel-User-Name` percent-encoded. `PANEL_API_KEY` en core/settings.py y .env.example. 10/10, bateria 27/27, ruff limpio, mypy sin errores nuevos. Risk: item 2 (endpoints nuevos con guard propio: autenticacion fail-closed) -> verificador independiente.
- L8 (2026-12-02): verificador independiente de T4: auth PASA (12 rutas con clave, fail-closed con clave vacia o ausente, 401 antes que 422, Authorization de 1 MB o no ASCII -> 401, sin diferencia de tiempo medible). Bloqueadores: B1 NUL en contenido, nota o X-Panel-User-Name -> 500 (Postgres no guarda NUL); B2 BD caida -> 500. Menores: mensaje de CONTENIDO_INVALIDO con texto crudo de Pydantic (input_value, version), sin limite de cuerpo (20 MB aceptado), 404/405 con {"detail"}. Correccion en un lote, con regresiones RED primero (500 observado): `_RutaPanel` convierte psycopg.DataError -> 422 PETICION_INVALIDA, psycopg.Error -> 503 BD_NO_DISPONIBLE (sin detalle de conexion), cualquier otra -> 500 ERROR_INTERNO en {codigo, mensaje}; cuerpo > 64 KB -> 413 CUERPO_DEMASIADO_GRANDE; `_validar` arma el mensaje con campo y problema. 404/405 documentados como excepcion en el contrato. Recheck con las sondas del verificador: 0 respuestas 500, NUL -> 422, BD caida -> 503. API 14/14.

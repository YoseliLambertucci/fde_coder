# fde-caja-chica — Asistente de rendición de caja chica

> **PE2:** motor LLM con validación (`src/motor.py`). **PE3:** RAG con permisos y búsqueda híbrida (`src/rag.py`). **PE4:** agente con LangGraph, servidor MCP y aprobación humana (`src/agente.py`). **PE5:** integración con un sistema legacy, OAuth2 y webhook (`src/legacy_api.py`, `src/adaptador.py`, `src/webhook.py`). Ver las secciones *PE3*, *PE4* y *PE5* más abajo.

Motor LLM (PE2): recibe el texto de un ticket/factura y el área del empleado, consulta a un modelo de lenguaje y devuelve una
decisión (`aprobar` / `revision_humana` / `rechazar`) validada con Pydantic, junto con tokens, costo en USD y latencia en ms.

- **Proveedor y modelo usados en las mediciones de la PE2:** Groq, modelo `openai/gpt-oss-120b` (modelo de OpenAI servido por una API compatible con OpenAI, endpoint `https://api.groq.com/openai/v1`).
- **Normativa:** Decreto municipal 77/26 (cajas chicas 2026, General Juan Madariaga) y Decreto provincial 2980/00 (arts. 87–88).

## Estructura

```
fde-caja-chica/
├── README.md
├── requirements.txt
├── .env.example                 # nombres de variables (sin valores)
├── .gitignore                   # incluye .env
├── prompts/
│   ├── sistema.txt              # prompt de sistema (plantilla separada del código)
│   └── usuario.txt              # mensaje por consulta, con {huecos}
├── data/                        # consultas_prueba.json (PE2), preguntas_prueba.json y consultas_exactas.json (PE3)
├── docs/                        # documentos del caso + permisos.json (quién lee qué)
├── tests/test_permisos.py       # tests de permisos por rol (PE3)
├── logs/                        # registro crudo de cada corrida (JSON)
└── src/
    ├── motor.py                 # contrato Pydantic + llamada al modelo + medición + errores
    ├── correr_pruebas.py        # corre las 5 consultas, arma la tabla y guarda el log
    ├── probar_contrato.py       # prueba cada regla del contrato y la falla persistente (sin API)
    ├── rag.py                   # PE3: ingestar() + buscar() + responder()
    ├── ingestar.py              # PE3: UN comando que procesa los documentos
    ├── comparar_busquedas.py    # PE3: híbrida vs solo vectorial en consultas con términos exactos
    ├── medir_rag.py             # PE3: top-k con dos configuraciones de fragmentado
    └── correr_preguntas.py      # PE3: las 10 preguntas de prueba por el RAG completo
```

## Cómo correrlo desde un clon limpio

```bash
git clone https://github.com/YoseliLambertucci/fde_coder.git && cd fde_coder
python -m venv .venv
source .venv/bin/activate          # En Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # En Windows: copy .env.example .env
# Abrí .env y pegá tu clave en GROQ_API_KEY= (gratis en console.groq.com)
python src/probar_contrato.py      # no usa API: prueba cada regla del contrato y el fallback
python src/motor.py                # demo: una ejecución exitosa y una con error
python src/correr_pruebas.py       # las 5 consultas + tabla de medición + log en logs/
```

## Proveedores del modelo

| PROVEEDOR | Clave | Modelo por defecto | Precio USD por millón de tokens (entrada / salida) |
|---|---|---|---|
| `groq` (por defecto) | `GROQ_API_KEY` | `openai/gpt-oss-120b` | 0,15 / 0,60 |
| `anthropic` | `ANTHROPIC_API_KEY` | `claude-haiku-5-5` | 0,10 / 0,50 |
| `ollama` | ninguna | `llama3.1:8b` (local) | 0 / 0 |

Cambiar de proveedor no requiere tocar el código, solo `PROVEEDOR` en `.env`. Los precios se pueden sobrescribir con
`PRECIO_ENTRADA_USD_MTOK` y `PRECIO_SALIDA_USD_MTOK` (conviene verificarlos en la página oficial del proveedor).

## Contrato de datos

- `Entrada`: `id_empleado` (patrón `^EMP-\d{3}$`, ej. `EMP-101`), `area` (debe figurar en el Decreto 77/26), `texto_ticket` (10 a 3000 caracteres).
- `Salida`: `es_comprobante`, `comercio` (mín. 2), `fecha` (fecha real), `monto_total` (0 < x ≤ 10.000.000), `categoria` (Enum), `decision` (Enum), `confianza` (0 a 1), `justificacion` (10 a 500) y una regla entre campos: no se puede `aprobar` un comprobante al que le faltan comercio, fecha o monto.

## Qué hace cuando falla la validación

Si la respuesta del modelo no cumple el contrato `Salida`, registra **qué campo falló y por qué**, reintenta una vez
informándole al modelo el problema y, si vuelve a fallar, devuelve un error estructurado
(`{"ok": false, "error": {"codigo": "SALIDA_INVALIDA", "campos": [...], "respuesta_cruda": "..."}}`).
`python src/probar_contrato.py` muestra esta falla persistente con respuestas simuladas.
Los errores de la API (clave inválida, límite de uso, sin conexión, tiempo agotado, modelo inexistente) también se devuelven con código propio.

## Decisiones de diseño

- El modelo **extrae y clasifica**; la comparación contra el tope por pago y el umbral de confianza (90 %) las hace Python, porque son reglas exactas.
- El texto del ticket se trata como dato no confiable (defensa básica contra instrucciones escondidas en el ticket).
- Proveedor intercambiable desde `.env` (extra opcional de la PE2).
- Cada corrida de `correr_pruebas.py` guarda su registro crudo en `logs/` para poder auditar y reproducir.

---

# PE3 — RAG con permisos y búsqueda híbrida

## Documentos (`docs/`) y permisos (`docs/permisos.json`)

| Documento | Roles que pueden leerlo | Origen |
|---|---|---|
| `decreto_77-2026.txt` | empleado, tesoreria | Decreto 77/26 (la página 2 del PDF es una imagen y se transcribió a mano) |
| `decreto_2980-2000.pdf` | empleado, tesoreria | Decreto provincial 2980/00 (576 páginas) |
| `guia_rendicion_empleados.md` | empleado, tesoreria | Documento **ficticio** de apoyo |
| `restringido_saldos_globales_2026.md` | **solo tesoreria** | Documento **ficticio** restringido |
| `restringido_criterios_auditoria.md` | **solo tesoreria** | Documento **ficticio** restringido |

Un documento que no figura en `permisos.json` **no se ingesta** (denegado por defecto).

## Cómo correr la PE3

```bash
pip install -r requirements.txt
python tests/test_permisos.py      # tests de permisos (sin API, sin descargas)
python tests/test_fusion.py        # tests de la fusión de rankings (sin API, sin descargas)
python src/ingestar.py             # UN comando: lee, limpia, fragmenta y guarda en ChromaDB
python src/comparar_busquedas.py   # híbrida vs solo vectorial (términos exactos)
python src/medir_rag.py            # top-k con configuraciones A (500/50) y B (1000/150)
python src/correr_preguntas.py     # 10 preguntas por el RAG completo (usa el modelo del .env)
```

La primera vez, ChromaDB descarga un modelo de embeddings (~80 MB) y la ingesta puede tardar unos minutos.
Requiere Python 3.10 a 3.13 (versiones muy nuevas pueden no tener paquetes para `chromadb`).

## Piezas

- `ingestar(carpeta)` -> colección ChromaDB. Cada fragmento guarda `documento`, `seccion`, `pagina`, `roles`, `rol_empleado`, `rol_tesoreria`.
- `buscar(consulta, usuario, k)` -> fragmentos con `documento`, `fragmento_id`, `texto`, `puntaje`. Fusiona búsqueda vectorial y BM25 con RRF y una *garantía*: el mejor resultado de cada buscador siempre entra al top-k (así un nombre o código exacto hallado solo por BM25 no queda desplazado por fragmentos "de consenso").
  **El filtro por rol va en la consulta a la base** (`where`), tanto para la búsqueda vectorial como para armar el índice BM25.
- `responder(entrada)` -> `Salida` con `respuesta`, `fuentes`, `confianza` y `requiere_humano`. Si no hay evidencia suficiente: `requiere_humano = true`.

## Mejoras de la ingesta (iteración tras la primera corrida real)

La primera corrida de `correr_preguntas.py` dio 7/12: el sistema no inventó nada, pero pidió revisión humana en preguntas cuya respuesta sí estaba en los documentos.
Causas y correcciones: (1) las filas de tabla se ingestaban sueltas, sin los nombres de las columnas -> `expandir_tablas()` convierte cada fila en una oración autosuficiente;
(2) BM25 no relacionaba "rendir" con "rendición" -> stemming casero (`raiz()`: quita la "s" del plural y recorta a 5 letras);
(3) se envían 6 fragmentos al modelo en vez de 4; (4) el umbral de confianza del RAG sube a 0,90 (el de la PE1) y `correr_preguntas.py` verifica que la fuente citada contenga la evidencia (una respuesta equivocada con el documento correcto ya no pasa como buena). La colección guarda una marca de versión (`VERSION_INGESTA`): si la base es de una versión vieja, el sistema pide volver a ingestar.

## Tests de permisos

`tests/test_permisos.py` verifica, para el rol **empleado** y el rol **tesoreria**, que: (1) un empleado no recibe nada restringido en los resultados (vectorial, BM25 e híbrida),
(2) el prompt enviado al modelo no contiene texto restringido, (3) el filtro viaja dentro de la consulta a la base, (4) Tesorería sí lee lo restringido (control positivo),
(5) un rol desconocido falla cerrado y (6) un documento sin permisos declarados no se ingesta.

---

# PE4 — Agente con LangGraph, MCP y aprobación humana

## Piezas

| Archivo | Qué es |
|---|---|
| `src/sistema_cliente.py` | Sistema del cliente **simulado** (SQLite con datos ficticios: cajas, tickets, usuarios, auditoría). En la PE5 se reemplaza por el legacy. |
| `src/servidor_mcp.py` | Servidor MCP con 3 herramientas tipadas: `consultar_caja` y `consultar_tickets` (lectura) y `liberar_reintegro` (escritura). |
| `src/mcp_cliente.py` | Cliente MCP que usa el agente. |
| `src/probar_mcp.py` | Script cliente: lista las herramientas, llama a una y prueba la validación y el control de acceso. |
| `src/agente.py` | El grafo de LangGraph (`decidir`, `ejecutar`, `pedir_aprobacion`, `ejecutar_escritura`, `rechazada`, `limite`, `sin_evidencia`, `responder`) y la terminal. |
| `prompts/agente_sistema.txt`, `prompts/agente_usuario.txt` | Prompts del agente. |
| `docs/grafo_agente.mmd` | Diagrama del grafo en Mermaid (`python src/agente.py grafo`). |
| `tests/test_agente.py` | 25 tests: aprobación, rechazo, límite de pasos, persistencia, identidad, permisos, guardia de evidencia y consultas repetidas. |

## Cómo se garantiza el control

- **Aprobación humana:** la herramienta de escritura pausa el grafo con `interrupt`; mientras está pausado el sistema del cliente **no cambia** (lo verifica un test).
- **Identidad:** quién consulta y quién aprueba lo completa el sistema, nunca el modelo (los parámetros extra que proponga el modelo se descartan).
- **Permisos:** un empleado solo ve sus tickets; el saldo disponible es un dato de Tesorería; solo un usuario de Tesorería puede aprobar.
- **Guardia de evidencia:** si el modelo quiere responder con datos (normativa, montos, tickets) sin haber consultado ninguna fuente, el sistema descarta esa respuesta y fuerza una búsqueda.
- **Consultas repetidas:** una búsqueda idéntica se bloquea; a la segunda repetición el agente se detiene (`sin_evidencia`) y deriva a una persona en vez de gastar todos los pasos.
- **Expansión de consultas:** las preguntas de frecuencia («¿cada cuánto…?») se amplían con vocabulario del dominio, porque la pregunta y la respuesta («una vez al mes») no comparten palabras.
- **Bucle con límite:** `MAX_PASOS` (por defecto 6) o `--max-pasos N`. Al llegar al máximo el agente termina con un mensaje claro.
- **Estado persistente:** las conversaciones se guardan en `data/checkpoints.sqlite`; se retoman con el mismo `--thread`.

## Cómo correrlo

```bash
python tests/test_agente.py                 # tests (modelo simulado, sin gastar)
python src/probar_mcp.py                    # prueba del servidor MCP
python src/sistema_cliente.py               # (re)crea la base de ejemplo
python src/agente.py iniciar --thread c1 --id EMP-102 --pregunta "..."
python src/agente.py retomar --thread c1 --decision aprobar --aprobador EMP-900
python src/agente.py continuar --thread c1 --pregunta "..."
python src/agente.py estado --thread c1
python src/agente.py auditoria
python src/agente.py grafo
```

Usuarios de ejemplo: `EMP-101` y `EMP-102` (empleados), `EMP-900` y `EMP-901` (Tesorería, pueden aprobar).

## Las 5 conversaciones de ejemplo

```bash
python src/sistema_cliente.py
# 1) Consulta al sistema (MCP)
python src/agente.py iniciar --thread c1-consulta --id EMP-102 --pregunta "¿Cuál es el valor máximo por pago de la caja de mi área y quién es la responsable?"
# 2) Consulta a los documentos (RAG)
python src/agente.py iniciar --thread c2-normativa --id EMP-101 --pregunta "¿Cada cuánto tengo que rendir mi caja chica y qué rubro uso para artículos de limpieza?"
# 3) Acción aprobada (se retoma en OTRO comando con el mismo thread)
python src/agente.py iniciar --thread c3-aprobada --id EMP-102 --pregunta "Quiero que se libere el reintegro de mi ticket T-1004"
python src/agente.py estado --thread c3-aprobada
python src/agente.py retomar --thread c3-aprobada --decision aprobar --aprobador EMP-900 --comentario "Comprobante verificado"
python src/agente.py auditoria
# 4) Acción rechazada
python src/agente.py iniciar --thread c4-rechazada --id EMP-102 --pregunta "Liberá el reintegro de mi ticket T-1006"
python src/agente.py retomar --thread c4-rechazada --decision rechazar --aprobador EMP-900 --comentario "Comercio observado: falta el comprobante original"
# 5) Límite de pasos
python src/agente.py iniciar --thread c5-limite --id EMP-900 --max-pasos 2 --pregunta "Compará el valor máximo por pago de las cajas de Sec. de Deportes, Sec. de Seguridad, Dir. de Cultura y Sec. de Gobierno"
```

---

# PE5 — Integración con el sistema del cliente

```
WhatsApp --(firma HMAC)--> Webhook --> Cola --> Agente (PE4) --> Servidor MCP --> Adaptador --(OAuth2, scope mínimo)--> Legacy
```

| Archivo | Qué es |
|---|---|
| `src/legacy_api.py` | Sistema **legacy simulado** (FastAPI): datos sucios, `/token` OAuth2 con scopes `lectura`/`escritura`, límite de uso, idempotencia. El scope `administracion` existe pero **no se le concede** a la aplicación. |
| `src/adaptador.py` | Limpia los datos sucios con Pydantic, pide tokens con el scope mínimo, reintenta con tope y expone las mismas funciones que la PE4. El servidor MCP lo usa **sin cambiar su contrato**. |
| `src/webhook.py` | `POST /webhook`: verifica la firma HMAC, rechaza eventos de más de 5 minutos (401), ignora eventos repetidos, responde 200 rápido y procesa en una cola. |
| `src/canal_whatsapp.py` | Formato de WhatsApp Business, envío de respuestas y conexión con el agente. |
| `src/whatsapp_prueba.py` | Servidor de prueba que imita el envío de WhatsApp (no hace falta una cuenta real). |
| `src/demo_integracion.py` | Demostración de punta a punta (levanta los servidores y manda eventos firmados). |
| `src/ejemplo_dato_sucio.py` | Muestra un dato sucio antes y después del adaptador. |
| `tests/test_integracion.py` | 76 tests con pytest. |

## Cómo correrlo

```bash
pip install -r requirements.txt
pytest tests/test_integracion.py -v          # tests (no necesitan clave ni internet)
python src/ejemplo_dato_sucio.py             # dato sucio antes y después del adaptador
python src/demo_integracion.py               # demostración completa (usa el modelo: necesita GROQ_API_KEY)
```

Para usar el agente por la terminal con el legacy, en una terminal aparte: `python src/legacy_api.py` (con `LEGACY_CLIENT_ID` y `LEGACY_CLIENT_SECRET` en el `.env`).
Para seguir usando el sistema simulado de la PE4: `BACKEND_SISTEMA=simulado`.

## Decisiones de seguridad

- **Secretos** solo en el `.env` (nunca en el código ni en GitHub).
- **Scopes mínimos:** las herramientas de lectura piden solo `lectura`; la de escritura pide `escritura` (con una `Idempotency-Key`, para que un reintento no ejecute dos veces).
- **Webhook:** firma HMAC-SHA256 comparada en tiempo constante, ventana de 5 minutos, idempotencia por `event_id`, 200 inmediato y procesamiento en segundo plano.
- **Sistema caído:** reintentos con tope y espera creciente; el agente le avisa al usuario que no pudo completar la acción y no afirma que algo se hizo.

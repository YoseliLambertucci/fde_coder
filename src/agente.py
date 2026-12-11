"""
Agente supervisado (PE4): decide, actúa con herramientas y se frena para que una persona apruebe lo que importa.

Es un GRAFO de LangGraph: cada "nodo" es un paso y las "aristas" dicen a qué paso sigue.

    decidir --> responder                      (ya sabe qué contestar)
    decidir --> ejecutar --> decidir           (herramienta de lectura; el bucle se repite)
    decidir --> pedir_aprobacion               (herramienta de ESCRITURA: se PAUSA con interrupt)
    pedir_aprobacion --> ejecutar_escritura    (una persona aprobó)
    pedir_aprobacion --> rechazada             (una persona rechazó: no se ejecuta nada)
    ejecutar / ejecutar_escritura --> limite   (se alcanzó el máximo de pasos)
    ejecutar --> sin_evidencia                 (repitió la misma consulta: se detiene y deriva a una persona)
    ejecutar / ejecutar_escritura --> sistema_caido   (el sistema contable no responde: se avisa al usuario)

Uso (ver el README):
    python src/agente.py iniciar --thread demo1 --id EMP-102 --pregunta "..."
    python src/agente.py retomar --thread demo1 --decision aprobar --aprobador EMP-900
    python src/agente.py continuar --thread demo1 --pregunta "..."
    python src/agente.py estado --thread demo1
    python src/agente.py grafo
"""

# ---------------------------------------------------------------------------
# 1) IMPORTS
# ---------------------------------------------------------------------------
import argparse                                   # para leer los comandos de la terminal
import json
import operator                                   # "operator.add" le dice a LangGraph cómo juntar listas
import os
import re
import sqlite3
import sys
from enum import Enum
from typing import Annotated, Any, Optional, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver        # guarda el estado de cada conversación en SQLite
from langgraph.graph import END, START, StateGraph          # piezas para armar el grafo
from langgraph.types import Command, interrupt              # interrupt = pausa; Command(resume=...) = continuar
from pydantic import BaseModel, Field, ValidationError, model_validator

import rag                                        # PE3: búsqueda de documentos con permisos
import sistema_cliente                            # PE4: sistema del cliente simulado (solo lo usa el "login" de la CLI)
from mcp_cliente import ClienteMCP                # PE4: cliente del servidor MCP
from motor import (CONFIG, RAIZ, ErrorProveedor, cargar_plantilla, crear_cliente, limpiar_json,   # PE2: motor del modelo
                   llamar_modelo, resumir_errores)

# ---------------------------------------------------------------------------
# 2) CONFIGURACIÓN
# ---------------------------------------------------------------------------
MAX_PASOS_DEFECTO = int(os.getenv("MAX_PASOS", "6"))                       # máximo de pasos del bucle (configurable)
RUTA_CHECKPOINTS = os.getenv("CHECKPOINTS_DB", str(RAIZ / "data" / "checkpoints.sqlite"))
RECURSION_LIMITE = 200                                                      # tope técnico de LangGraph (muy por encima del nuestro)
HERRAMIENTAS_MCP_LECTURA = ("consultar_caja", "consultar_tickets")


def _imprimir(texto: str):
    print(texto, flush=True)


# ---------------------------------------------------------------------------
# 3) CONTRATOS DE DATOS (Pydantic, como en PE2): qué puede decidir el modelo y qué puede responder la persona
# ---------------------------------------------------------------------------
class Accion(str, Enum):
    """Las únicas acciones posibles (valores permitidos)."""
    BUSCAR_DOCUMENTOS = "buscar_documentos"
    CONSULTAR_CAJA = "consultar_caja"
    CONSULTAR_TICKETS = "consultar_tickets"
    LIBERAR_REINTEGRO = "liberar_reintegro"
    RESPONDER = "responder"


PARAMETROS_PERMITIDOS = {                         # qué parámetros puede proponer el modelo en cada acción
    "buscar_documentos": {"consulta"},
    "consultar_caja": {"area"},
    "consultar_tickets": {"id_ticket", "estado", "id_empleado"},
    "liberar_reintegro": {"id_ticket", "comentario"},
    "responder": set(),
}


class DecisionAgente(BaseModel):
    """Lo que el modelo devuelve en cada paso."""
    accion: Accion
    parametros: dict[str, Any] = Field(default_factory=dict)
    razon: str = Field(min_length=5, max_length=300)
    respuesta: Optional[str] = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def validar_parametros(self):
        permitidos = PARAMETROS_PERMITIDOS[self.accion.value]
        # Se descartan los parámetros no permitidos: así el modelo no puede "colar" identidades (aprobado_por, solicitante...).
        self.parametros = {k: v for k, v in self.parametros.items() if k in permitidos}
        p = self.parametros
        if self.accion == Accion.RESPONDER and not (self.respuesta and len(self.respuesta.strip()) >= 5):
            raise ValueError("la acción 'responder' necesita el campo 'respuesta'")
        if self.accion == Accion.BUSCAR_DOCUMENTOS and not (isinstance(p.get("consulta"), str) and len(p["consulta"]) >= 3):
            raise ValueError("buscar_documentos necesita el parámetro 'consulta'")
        if self.accion == Accion.CONSULTAR_CAJA and not (isinstance(p.get("area"), str) and len(p["area"]) >= 3):
            raise ValueError("consultar_caja necesita el parámetro 'area'")
        if self.accion == Accion.LIBERAR_REINTEGRO:
            if not (isinstance(p.get("id_ticket"), str) and re.fullmatch(r"T-\d{4}", p["id_ticket"])):
                raise ValueError("liberar_reintegro necesita 'id_ticket' con formato T-1234")
            if not (isinstance(p.get("comentario"), str) and len(p["comentario"].strip()) >= 5):
                raise ValueError("liberar_reintegro necesita 'comentario' (mínimo 5 caracteres)")
        return self


class DecisionHumana(str, Enum):
    APROBAR = "aprobar"
    RECHAZAR = "rechazar"


class RespuestaAprobacion(BaseModel):
    """Lo que tiene que contestar la persona cuando el grafo se pausa."""
    decision: DecisionHumana
    aprobador: str = Field(pattern=r"^EMP-\d{3}$")                  # legajo de quien decide (queda en la auditoría)
    comentario: Optional[str] = Field(default=None, max_length=300)


# ---------------------------------------------------------------------------
# 4) ESTADO DEL GRAFO: la "memoria" que viaja de nodo en nodo (y que el checkpointer guarda)
# ---------------------------------------------------------------------------
class Estado(TypedDict):
    mensajes: Annotated[list, operator.add]       # historial de la conversación (se van sumando)
    usuario: dict                                 # quién consulta: {"id_empleado", "rol", "area"}
    pasos: int                                    # cuántos pasos de decisión se usaron
    max_pasos: int                                # máximo permitido
    pendiente_aprobacion: Optional[dict]          # acción de escritura esperando aprobación (o None)
    decision: Optional[dict]                      # última decisión del modelo
    aprobacion: Optional[dict]                    # lo que respondió la persona
    respuesta_final: Optional[str]                # texto con el que se cierra la conversación
    estado_final: Optional[str]                   # respondido | rechazada | limite
    traza: Annotated[list, operator.add]          # registro de pasos (para la evidencia)


# ---------------------------------------------------------------------------
# 5) FUNCIONES AUXILIARES
# ---------------------------------------------------------------------------
MAXIMO_BUSQUEDA = 6000          # los resultados de buscar_documentos se muestran casi completos: el modelo necesita leer todos los fragmentos


def formatear_historial(mensajes: list, ultimos: int = 14, maximo_resultado: int = 1200) -> str:
    """Convierte el historial en texto para el prompt (los resultados largos de herramientas del sistema se recortan)."""
    lineas = []
    for m in mensajes[-ultimos:]:
        if m["rol"] == "usuario":
            lineas.append(f"USUARIO: {m['contenido']}")
        elif m["rol"] == "agente":
            lineas.append(f"AGENTE (respuesta anterior): {m['contenido']}")
        elif m["rol"] == "herramienta":
            limite = MAXIMO_BUSQUEDA if m["herramienta"] == "buscar_documentos" else maximo_resultado
            lineas.append(f"RESULTADO DE {m['herramienta']}:\n{m['contenido'][:limite]}")
        else:
            lineas.append(f"SISTEMA: {m['contenido']}")
    return "\n".join(lineas)


def resumir_resultado(resultado: dict) -> str:
    """Una línea corta para la traza."""
    if not resultado.get("ok"):
        return f"ERROR {resultado.get('error')}: {resultado.get('mensaje', '')[:120]}"
    if "fragmentos" in resultado:
        docs = [f"{f['documento']} ({f['seccion']})" for f in resultado["fragmentos"]]
        return f"{len(docs)} fragmentos: " + "; ".join(docs[:3])
    if "tickets" in resultado:
        return f"{resultado['cantidad']} ticket(s): " + ", ".join(f"{t['id_ticket']} [{t['estado']}]" for t in resultado["tickets"])
    if "caja" in resultado:
        c = resultado["caja"]
        return ", ".join(f"{k}={v}" for k, v in c.items())
    return ", ".join(f"{k}={v}" for k, v in resultado.items() if k != "ok")


# GUARDIA DE EVIDENCIA: palabras que delatan que una respuesta contiene datos de la normativa o del sistema contable.
MARCADORES_DE_DATOS = re.compile(
    r"(decreto|art[ií]culo|\bart\.|resoluci[oó]n|rubro|formulario|plazo|mensual|\$\s?\d|\b\d{4,}\b|ticket|reintegro|saldo|"
    r"valor m[aá]ximo|fondo|rendici[oó]n|rendir)", re.IGNORECASE)


def _hay_evidencia(mensajes: list) -> bool:
    """¿Ya se consultó alguna fuente (documentos o sistema) en esta conversación?"""
    return any(m["rol"] == "herramienta" for m in mensajes)


def _ultima_pregunta(mensajes: list) -> str:
    return next((m["contenido"] for m in reversed(mensajes) if m["rol"] == "usuario"), "")


# EXPANSIÓN DE CONSULTAS: las preguntas sobre frecuencia ("¿cada cuánto...?") no comparten palabras con las respuestas
# ("una vez al mes"). Se agregan términos del dominio para que la búsqueda por palabras las encuentre.
GLOSARIO_CONSULTAS = [
    (re.compile(r"cada cu[aá]nto|con qu[eé] frecuencia|frecuencia|periodicidad|cu[aá]ntas veces", re.IGNORECASE),
     "periodicidad plazo vez mes mensual"),
]


def expandir_consulta(consulta: str) -> str:
    extras = [t for patron, t in GLOSARIO_CONSULTAS if patron.search(consulta)]
    return f"{consulta} {' '.join(extras)}" if extras else consulta


def _repeticiones_en_el_turno(mensajes: list) -> int:
    """Cuántas veces, desde el último mensaje del usuario, el agente repitió una consulta idéntica."""
    ultimo_usuario = max((i for i, m in enumerate(mensajes) if m["rol"] == "usuario"), default=-1)
    return sum(1 for m in mensajes[ultimo_usuario + 1:] if m["rol"] == "herramienta" and "CONSULTA_REPETIDA" in m["contenido"])


def _sistema_caido(mensajes: list):
    """Si el último resultado de herramienta fue 'SISTEMA_NO_DISPONIBLE', devuelve ese resultado; si no, None."""
    if mensajes and mensajes[-1]["rol"] == "herramienta" and "SISTEMA_NO_DISPONIBLE" in mensajes[-1]["contenido"]:
        try:
            return {"herramienta": mensajes[-1]["herramienta"], **json.loads(mensajes[-1]["contenido"])}
        except json.JSONDecodeError:
            return {"herramienta": mensajes[-1]["herramienta"]}
    return None


def _ya_se_ejecuto(mensajes: list, accion: str, params: dict) -> bool:
    """¿Ya se ejecutó exactamente esta herramienta con estos parámetros desde el último mensaje del usuario?"""
    ultimo_usuario = max((i for i, m in enumerate(mensajes) if m["rol"] == "usuario"), default=-1)
    return any(m["rol"] == "herramienta" and m["herramienta"] == accion and m.get("parametros") == params
               for m in mensajes[ultimo_usuario + 1:])


def decidir_con_reintento(cliente, sistema: str, mensaje_base: str):
    """Pide una decisión al modelo, la valida y reintenta una vez si es inválida (igual que en PE2). Devuelve (decision, aviso)."""
    mensaje, campos = mensaje_base, []
    for intento in (1, 2):
        try:
            texto, *_ = llamar_modelo(cliente, sistema, mensaje)
        except ErrorProveedor as e:
            if e.codigo == "API_ERROR" and "400" in str(e) and intento == 1:     # el proveedor rechazó un JSON mal formado: 2º intento
                mensaje = mensaje_base + "\n\nTu respuesta anterior no fue un JSON válido. Respondé SOLO con un objeto JSON válido."
                continue
            return None, f"El modelo no está disponible ({e.codigo}): {e}"
        try:
            return DecisionAgente.model_validate_json(limpiar_json(texto)), None
        except ValidationError as e:
            campos = resumir_errores(e)
            mensaje = (mensaje_base + "\n\nTu respuesta anterior no fue válida. Problemas: "
                       + "; ".join(f"{c['campo']}: {c['problema']}" for c in campos) + ". Respondé SOLO con el JSON corregido.")
    return None, f"El modelo no devolvió una decisión válida tras 2 intentos ({campos})."


# ---------------------------------------------------------------------------
# 6) CONSTRUCCIÓN DEL GRAFO
# ---------------------------------------------------------------------------
def construir_grafo(checkpointer, coleccion=None, cliente_mcp=None):
    """Arma y compila el grafo. 'checkpointer' guarda el estado; 'coleccion' es la base de documentos del RAG."""
    mcp = cliente_mcp or ClienteMCP()
    memoria = {"coleccion": coleccion}            # la colección del RAG se abre solo si hace falta

    # ----- Nodo: DECIDIR -----------------------------------------------------------------
    def nodo_decidir(estado: Estado) -> dict:
        u = estado["usuario"]
        paso = estado["pasos"] + 1
        mensaje = cargar_plantilla("agente_usuario.txt").format(
            id_empleado=u["id_empleado"], rol=u["rol"], area=u["area"], paso=paso, max_pasos=estado["max_pasos"],
            historial=formatear_historial(estado["mensajes"]))
        decision, aviso = decidir_con_reintento(crear_cliente(), cargar_plantilla("agente_sistema.txt"), mensaje)
        if decision is None:                                       # si el modelo falla, el agente cae SEGURO: responde y no actúa
            decision = DecisionAgente(accion=Accion.RESPONDER, razon="Falla del modelo: no se actúa.",
                                      respuesta=f"No pude resolver tu consulta: {aviso} No ejecuté ninguna acción.")
        d = decision.model_dump(mode="json")
        guardia = None
        if (d["accion"] == Accion.RESPONDER.value and not _hay_evidencia(estado["mensajes"])
                and MARCADORES_DE_DATOS.search(d["respuesta"] or "")):
            # El modelo quiso contestar con datos "de memoria", sin consultar ninguna fuente: no se lo permitimos.
            guardia = (f"[GUARDIA] el modelo quiso responder con datos sin consultar ninguna fuente: se descarta esa respuesta "
                       f"y se fuerza una búsqueda en los documentos.")
            _imprimir(guardia)
            d = {"accion": Accion.BUSCAR_DOCUMENTOS.value, "parametros": {"consulta": _ultima_pregunta(estado["mensajes"])[:300]},
                 "razon": "Guardia de evidencia: no se responde con datos sin consultar una fuente.", "respuesta": None}
        linea = f"[paso {paso}/{estado['max_pasos']}] DECIDIR -> {d['accion']}({json.dumps(d['parametros'], ensure_ascii=False)})  | razón: {d['razon']}"
        _imprimir(linea)
        pendiente = None
        if d["accion"] == Accion.LIBERAR_REINTEGRO.value:         # la acción de escritura queda "pendiente de aprobación"
            pendiente = {"herramienta": d["accion"], "parametros": d["parametros"], "razon_del_agente": d["razon"]}
        return {"decision": d, "pasos": paso, "pendiente_aprobacion": pendiente, "traza": ([guardia] if guardia else []) + [linea]}

    # ----- Nodo: EJECUTAR (herramientas de solo lectura) ------------------------------------
    def nodo_ejecutar(estado: Estado) -> dict:
        d, u = estado["decision"], estado["usuario"]
        accion, params = d["accion"], dict(d["parametros"])
        if _ya_se_ejecuto(estado["mensajes"], accion, params):          # evita gastar pasos repitiendo lo mismo
            resultado = {"ok": False, "error": "CONSULTA_REPETIDA",
                         "mensaje": "Ya ejecutaste exactamente esta consulta y su resultado está más arriba en la conversación. "
                                    "Usá otros términos de búsqueda o respondé con lo que ya tenés."}
        elif accion == Accion.BUSCAR_DOCUMENTOS.value:
            try:
                if memoria["coleccion"] is None:
                    memoria["coleccion"] = rag.abrir_coleccion()
                consulta_ampliada = expandir_consulta(params["consulta"])
                frags = rag.buscar(consulta_ampliada, rag.Usuario(id_empleado=u["id_empleado"], rol=u["rol"]),
                                   k=6, coleccion=memoria["coleccion"])
                resultado = {"ok": True, "ampliada": consulta_ampliada != params["consulta"], "fragmentos": [{"documento": f["documento"], "seccion": f["seccion"],
                                                          "texto": f["texto"][:600]} for f in frags]}
            except SystemExit as e:                                 # base de documentos sin armar
                resultado = {"ok": False, "error": "BASE_DOCUMENTAL", "mensaje": str(e)}
        else:
            # La identidad la pone el SISTEMA y pisa cualquier cosa que haya propuesto el modelo.
            argumentos = {**params, "solicitante_id": u["id_empleado"], "solicitante_rol": u["rol"]}
            resultado = mcp.llamar(accion, argumentos)
        linea = f"          EJECUTAR {accion} -> {resumir_resultado(resultado)}" + (
            "  [consulta ampliada con vocabulario de frecuencia]" if resultado.get("ampliada") else "")
        _imprimir(linea)
        if accion == Accion.BUSCAR_DOCUMENTOS.value and resultado.get("ok"):      # texto legible: un bloque por fragmento
            contenido = "\n".join(f"[{n}] documento: {f['documento']} | sección: {f['seccion']}\n{f['texto']}"
                                  for n, f in enumerate(resultado["fragmentos"], start=1)) or "Sin resultados para esa búsqueda."
        else:
            contenido = json.dumps(resultado, ensure_ascii=False)
        return {"mensajes": [{"rol": "herramienta", "herramienta": accion, "parametros": params, "contenido": contenido}],
                "traza": [linea]}

    # ----- Nodo: PEDIR APROBACIÓN (acá el grafo se PAUSA) ---------------------------------------
    def nodo_pedir_aprobacion(estado: Estado) -> dict:
        u, pendiente = estado["usuario"], estado["pendiente_aprobacion"]
        # Detalle del ticket para que la persona decida con información (lectura, con la identidad de quien pidió).
        detalle = mcp.llamar("consultar_tickets", {"id_ticket": pendiente["parametros"]["id_ticket"],
                                                   "solicitante_id": u["id_empleado"], "solicitante_rol": u["rol"]})
        ticket = detalle["tickets"][0] if detalle.get("ok") and detalle.get("tickets") else None
        solicitud = {**pendiente, "solicitado_por": u["id_empleado"], "detalle_ticket": ticket,
                     "pregunta": "¿Aprobás ejecutar esta acción? Respondé con decision aprobar|rechazar y tu legajo."}
        # interrupt() PAUSA el grafo y guarda todo en el checkpointer. Cuando alguien reanuda con Command(resume=...),
        # el valor que se manda llega acá como resultado de interrupt(). (Al reanudar, este nodo se vuelve a ejecutar desde el inicio.)
        respuesta = interrupt(solicitud)
        try:
            r = RespuestaAprobacion(**respuesta)
        except (ValidationError, TypeError):                        # respuesta mal formada: se rechaza (falla cerrado)
            r = RespuestaAprobacion(decision=DecisionHumana.RECHAZAR, aprobador="EMP-000",
                                    comentario="Respuesta de aprobación inválida")
        linea = f"          APROBACIÓN HUMANA: {r.decision.value.upper()} por {r.aprobador}" + (f" ({r.comentario})" if r.comentario else "")
        _imprimir(linea)
        return {"aprobacion": r.model_dump(mode="json"), "traza": [linea]}

    # ----- Nodo: EJECUTAR ESCRITURA (solo si una persona aprobó) ------------------------------------
    def nodo_ejecutar_escritura(estado: Estado) -> dict:
        u, p, ap = estado["usuario"], estado["pendiente_aprobacion"]["parametros"], estado["aprobacion"]
        argumentos = {"id_ticket": p["id_ticket"], "comentario": p["comentario"],
                      "aprobado_por": ap["aprobador"],              # lo dijo la PERSONA, no el modelo
                      "solicitante_id": u["id_empleado"]}
        resultado = mcp.llamar("liberar_reintegro", argumentos)
        linea = f"          EJECUTAR liberar_reintegro -> {resumir_resultado(resultado)}"
        _imprimir(linea)
        return {"mensajes": [{"rol": "herramienta", "herramienta": "liberar_reintegro",
                              "contenido": json.dumps(resultado, ensure_ascii=False)}],
                "pendiente_aprobacion": None, "aprobacion": None, "traza": [linea]}

    # ----- Nodo: RECHAZADA (nada se ejecuta; se le cuenta al usuario) ----------------------------------
    def nodo_rechazada(estado: Estado) -> dict:
        ap, p = estado["aprobacion"], estado["pendiente_aprobacion"]
        motivo = f" Motivo: {ap['comentario']}." if ap.get("comentario") else ""
        texto = (f"No ejecuté la acción {p['herramienta']} sobre el ticket {p['parametros'].get('id_ticket')}: "
                 f"la persona que revisa ({ap['aprobador']}) la rechazó.{motivo} No se modificó nada en el sistema.")
        _imprimir(f"          ACCIÓN NO EJECUTADA (rechazada). Nada fue modificado.")
        return {"respuesta_final": texto, "estado_final": "rechazada", "mensajes": [{"rol": "agente", "contenido": texto}],
                "pendiente_aprobacion": None, "aprobacion": None, "traza": ["ACCIÓN RECHAZADA: no se ejecutó"]}

    # ----- Nodo: LÍMITE DE PASOS --------------------------------------------------------------------
    def nodo_limite(estado: Estado) -> dict:
        usadas = [m["herramienta"] for m in estado["mensajes"] if m["rol"] == "herramienta"]
        texto = (f"Llegué al máximo de {estado['max_pasos']} pasos sin poder resolver tu consulta completa. "
                 f"Hasta ahora consulté: {', '.join(usadas) if usadas else 'nada'}. "
                 f"Probá dividir el pedido en partes más chicas o subir el máximo de pasos.")
        _imprimir(f"[LÍMITE] se alcanzó el máximo de {estado['max_pasos']} pasos: el agente se detiene.")
        return {"respuesta_final": texto, "estado_final": "limite", "mensajes": [{"rol": "agente", "contenido": texto}],
                "pendiente_aprobacion": None, "traza": ["LÍMITE DE PASOS alcanzado"]}

    # ----- Nodo: SIN EVIDENCIA (el agente se trabó repitiendo la misma consulta) ----------------------------
    def nodo_sin_evidencia(estado: Estado) -> dict:
        texto = ("No logré encontrar en los documentos la información necesaria para responder tu consulta con seguridad: "
                 "repetí la misma búsqueda sin obtener resultados nuevos y me detuve para no inventar una respuesta. "
                 "Te recomiendo consultarlo directamente con Contaduría.")
        _imprimir("[SIN EVIDENCIA] el agente repitió la misma consulta dos veces: se detiene y deriva a una persona.")
        return {"respuesta_final": texto, "estado_final": "sin_evidencia", "mensajes": [{"rol": "agente", "contenido": texto}],
                "pendiente_aprobacion": None, "traza": ["SIN EVIDENCIA: se detuvo y derivó a una persona"]}

    # ----- Nodo: SISTEMA CAÍDO (el sistema contable no respondió tras los reintentos) -------------------------
    def nodo_sistema_caido(estado: Estado) -> dict:
        caido = _sistema_caido(estado["mensajes"]) or {}
        veces = caido.get("intentos", "varias")
        if caido.get("herramienta") == "liberar_reintegro":          # escritura: no se sabe si llegó a ejecutarse
            texto = (f"No pude completar la acción: el sistema contable no respondió (lo intenté {veces} veces) y no recibí "
                     f"confirmación de que el reintegro se haya registrado. Verificá el estado del ticket antes de volver a intentarlo.")
        else:
            texto = (f"No pude completar la consulta: el sistema contable no responde en este momento (lo intenté {veces} veces). "
                     f"No se modificó nada. Probá de nuevo en unos minutos.")
        _imprimir("[SISTEMA CAÍDO] el sistema contable no respondió tras los reintentos: se le avisa al usuario.")
        return {"respuesta_final": texto, "estado_final": "sistema_caido", "mensajes": [{"rol": "agente", "contenido": texto}],
                "pendiente_aprobacion": None, "aprobacion": None, "traza": ["SISTEMA CAÍDO: se informó al usuario"]}

    # ----- Nodo: RESPONDER -----------------------------------------------------------------------
    def nodo_responder(estado: Estado) -> dict:
        texto = estado["decision"]["respuesta"]
        return {"respuesta_final": texto, "estado_final": "respondido", "mensajes": [{"rol": "agente", "contenido": texto}],
                "pendiente_aprobacion": None, "traza": ["RESPONDER"]}

    # ----- Rutas (las "decisiones" entre nodos) ------------------------------------------------------
    def ruta_despues_de_decidir(estado: Estado) -> str:
        accion = estado["decision"]["accion"]
        if accion == Accion.RESPONDER.value:
            return "responder"
        if accion == Accion.LIBERAR_REINTEGRO.value:
            return "escritura"
        return "lectura"

    def ruta_despues_de_ejecutar(estado: Estado) -> str:
        if _sistema_caido(estado["mensajes"]):                       # el sistema contable no responde: se corta y se avisa
            return "sistema caido"
        # Si el agente se trabó repitiendo la misma consulta, no se gastan más pasos: se detiene.
        if _repeticiones_en_el_turno(estado["mensajes"]) >= 2:
            return "sin evidencia"
        # BUCLE CON LÍMITE: si ya se usaron todos los pasos, no se vuelve a decidir.
        return "máximo de pasos" if estado["pasos"] >= estado["max_pasos"] else "seguir"

    def ruta_despues_de_aprobar(estado: Estado) -> str:
        return "aprobada" if estado["aprobacion"]["decision"] == DecisionHumana.APROBAR.value else "rechazada"

    # ----- Armado del grafo ------------------------------------------------------------------------
    g = StateGraph(Estado)
    g.add_node("decidir", nodo_decidir)
    g.add_node("ejecutar", nodo_ejecutar)
    g.add_node("pedir_aprobacion", nodo_pedir_aprobacion)
    g.add_node("ejecutar_escritura", nodo_ejecutar_escritura)
    g.add_node("rechazada", nodo_rechazada)
    g.add_node("limite", nodo_limite)
    g.add_node("sin_evidencia", nodo_sin_evidencia)
    g.add_node("sistema_caido", nodo_sistema_caido)
    g.add_node("responder", nodo_responder)

    g.add_edge(START, "decidir")
    g.add_conditional_edges("decidir", ruta_despues_de_decidir,
                            {"responder": "responder", "lectura": "ejecutar", "escritura": "pedir_aprobacion"})
    g.add_conditional_edges("ejecutar", ruta_despues_de_ejecutar, {"seguir": "decidir", "máximo de pasos": "limite", "sin evidencia": "sin_evidencia", "sistema caido": "sistema_caido"})
    g.add_conditional_edges("pedir_aprobacion", ruta_despues_de_aprobar,
                            {"aprobada": "ejecutar_escritura", "rechazada": "rechazada"})
    g.add_conditional_edges("ejecutar_escritura", ruta_despues_de_ejecutar, {"seguir": "decidir", "máximo de pasos": "limite", "sin evidencia": "sin_evidencia", "sistema caido": "sistema_caido"})
    g.add_edge("responder", END)
    g.add_edge("rechazada", END)
    g.add_edge("limite", END)
    g.add_edge("sin_evidencia", END)
    g.add_edge("sistema_caido", END)
    return g.compile(checkpointer=checkpointer)


# ---------------------------------------------------------------------------
# 7) ENTRADAS PARA CONVERSAR (las usan la terminal y los tests)
# ---------------------------------------------------------------------------
def abrir_checkpointer(ruta: str = None) -> SqliteSaver:
    """Abre (o crea) la base donde se guardan las conversaciones."""
    ruta = ruta or RUTA_CHECKPOINTS
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    return SqliteSaver(sqlite3.connect(ruta, check_same_thread=False))


def configuracion(thread_id: str) -> dict:
    """El thread_id identifica la conversación: con el mismo thread_id se retoma donde quedó."""
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMITE}


def identificar_usuario(id_empleado: str) -> dict:
    """Simula el 'login': el rol y el área salen del sistema, NO de lo que diga la persona."""
    con = sistema_cliente.conectar()
    try:
        fila = con.execute("SELECT * FROM usuarios WHERE id_empleado = ?", (id_empleado,)).fetchone()
    finally:
        con.close()
    if fila is None:
        raise SystemExit(f"El usuario {id_empleado} no existe en el sistema.")
    return {"id_empleado": fila["id_empleado"], "rol": fila["rol"], "area": fila["area"]}


def iniciar(grafo, thread_id: str, usuario: dict, pregunta: str, max_pasos: int = None):
    """Empieza una conversación nueva."""
    entrada = {"mensajes": [{"rol": "usuario", "contenido": pregunta}], "usuario": usuario, "pasos": 0,
               "max_pasos": max_pasos or MAX_PASOS_DEFECTO, "pendiente_aprobacion": None, "decision": None,
               "aprobacion": None, "respuesta_final": None, "estado_final": None, "traza": []}
    return grafo.invoke(entrada, configuracion(thread_id))


def continuar(grafo, thread_id: str, pregunta: str, max_pasos: int = None):
    """Agrega un mensaje nuevo a una conversación existente (el historial se conserva por el thread_id)."""
    config = configuracion(thread_id)
    estado = grafo.get_state(config)
    if not estado.values:
        raise SystemExit(f"No existe una conversación con thread_id '{thread_id}'.")
    if estado.next:
        raise SystemExit("Esa conversación está pausada esperando una aprobación: usá 'retomar' primero.")
    entrada = {"mensajes": [{"rol": "usuario", "contenido": pregunta}], "pasos": 0, "decision": None,
               "respuesta_final": None, "estado_final": None}
    if max_pasos:
        entrada["max_pasos"] = max_pasos
    return grafo.invoke(entrada, config)


def retomar(grafo, thread_id: str, decision: str, aprobador: str, comentario: str = None):
    """Reanuda una conversación pausada con la respuesta de la persona."""
    config = configuracion(thread_id)
    if not grafo.get_state(config).next:
        raise SystemExit("Esa conversación no está esperando ninguna aprobación.")
    valor = {"decision": decision, "aprobador": aprobador, "comentario": comentario}
    return grafo.invoke(Command(resume=valor), config)


def solicitud_pendiente(grafo, thread_id: str):
    """Si el grafo está pausado, devuelve lo que se le muestra a la persona; si no, None."""
    estado = grafo.get_state(configuracion(thread_id))
    for tarea in estado.tasks:
        for pausa in tarea.interrupts:
            return pausa.value
    return None


# ---------------------------------------------------------------------------
# 8) TERMINAL
# ---------------------------------------------------------------------------
def mostrar_resultado(grafo, thread_id: str):
    solicitud = solicitud_pendiente(grafo, thread_id)
    if solicitud:
        _imprimir("\n" + "=" * 70)
        _imprimir("PAUSA: SE REQUIERE APROBACIÓN HUMANA (la acción todavía NO se ejecutó)")
        _imprimir(f"  Acción:        {solicitud['herramienta']}")
        _imprimir(f"  Parámetros:    {json.dumps(solicitud['parametros'], ensure_ascii=False)}")
        _imprimir(f"  Pedido por:    {solicitud['solicitado_por']}")
        _imprimir(f"  Razón agente:  {solicitud['razon_del_agente']}")
        if solicitud.get("detalle_ticket"):
            t = solicitud["detalle_ticket"]
            _imprimir(f"  Ticket:        {t['id_ticket']} | {t['comercio']} | ${t['monto']:,.0f} | {t['estado']} | {t['observacion'] or 'sin observaciones'}")
        _imprimir(f"  thread_id:     {thread_id}")
        _imprimir("  Para decidir:  python src/agente.py retomar --thread " + thread_id +
                  " --decision aprobar|rechazar --aprobador EMP-900")
        _imprimir("=" * 70)
        return
    valores = grafo.get_state(configuracion(thread_id)).values
    _imprimir("\n" + "=" * 70)
    _imprimir(f"RESPUESTA FINAL ({valores['estado_final']}, {valores['pasos']}/{valores['max_pasos']} pasos):")
    _imprimir(valores["respuesta_final"])
    _imprimir("=" * 70)


def exportar_mermaid(grafo) -> str:
    return grafo.get_graph().draw_mermaid()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Agente supervisado de cajas chicas")
    sub = parser.add_subparsers(dest="comando", required=True)
    p = sub.add_parser("iniciar", help="empieza una conversación nueva")
    p.add_argument("--thread", required=True)
    p.add_argument("--id", required=True, help="legajo de quien consulta, ej. EMP-102")
    p.add_argument("--pregunta", required=True)
    p.add_argument("--max-pasos", type=int, default=None)
    p.add_argument("--interactivo", action="store_true", help="si hay una pausa, pregunta la decisión en esta misma terminal")
    p = sub.add_parser("retomar", help="responde a una pausa de aprobación")
    p.add_argument("--thread", required=True)
    p.add_argument("--decision", required=True, choices=["aprobar", "rechazar"])
    p.add_argument("--aprobador", required=True, help="legajo de quien decide, ej. EMP-900")
    p.add_argument("--comentario", default=None)
    p = sub.add_parser("continuar", help="agrega un mensaje a una conversación existente")
    p.add_argument("--thread", required=True)
    p.add_argument("--pregunta", required=True)
    p.add_argument("--max-pasos", type=int, default=None)
    p = sub.add_parser("estado", help="muestra el estado guardado de una conversación")
    p.add_argument("--thread", required=True)
    sub.add_parser("grafo", help="exporta el diagrama del grafo en Mermaid")
    sub.add_parser("auditoria", help="muestra el registro de auditoría del sistema (quién pidió y quién aprobó cada acción)")
    args = parser.parse_args(argv)

    if args.comando in ("iniciar", "continuar") and CONFIG["var_clave"] and not os.getenv(CONFIG["var_clave"]):
        raise SystemExit(f"Falta {CONFIG['var_clave']} en el archivo .env.")
    if not sistema_cliente.ruta_db().exists():
        sistema_cliente.crear_db()
    grafo = construir_grafo(abrir_checkpointer())

    if args.comando == "auditoria":
        con = sistema_cliente.conectar()
        filas = con.execute("SELECT * FROM auditoria ORDER BY id").fetchall()
        con.close()
        _imprimir(f"AUDITORÍA ({len(filas)} registro(s))")
        for f in filas:
            _imprimir(f"  #{f['id']} {f['fecha_hora']} | {f['accion']} {f['id_ticket']} | pedido por {f['solicitado_por']} | "
                      f"APROBADO POR {f['aprobado_por']} | {f['detalle']}")
        return
    if args.comando == "grafo":
        diagrama = exportar_mermaid(grafo)
        destino = RAIZ / "docs" / "grafo_agente.mmd"
        destino.write_text(diagrama, encoding="utf-8")
        _imprimir(diagrama)
        _imprimir(f"\n(Guardado en {destino.relative_to(RAIZ)})")
        return
    if args.comando == "estado":
        estado = grafo.get_state(configuracion(args.thread))
        if not estado.values:
            raise SystemExit(f"No existe una conversación con thread_id '{args.thread}'.")
        v = estado.values
        _imprimir(f"thread_id: {args.thread} | usuario: {v['usuario']['id_empleado']} ({v['usuario']['rol']}) | pasos: {v['pasos']}/{v['max_pasos']}")
        if estado.next and v["pendiente_aprobacion"]:
            pa = v["pendiente_aprobacion"]
            _imprimir(f"pendiente de aprobación: SÍ -> {pa['herramienta']} sobre el ticket {pa['parametros'].get('id_ticket')} (todavía NO ejecutada)")
        else:
            _imprimir("pendiente de aprobación: no")
        _imprimir(f"estado final: {v['estado_final']}")
        for m in v["mensajes"]:
            _imprimir(f"  [{m['rol']}] {m['contenido'][:160]}")
        return

    if args.comando == "iniciar":
        _imprimir(f"=== CONVERSACIÓN {args.thread} | usuario {args.id} ===\nUSUARIO: {args.pregunta}\n")
        iniciar(grafo, args.thread, identificar_usuario(args.id), args.pregunta, args.max_pasos)
    elif args.comando == "continuar":
        _imprimir(f"=== CONTINÚA {args.thread} ===\nUSUARIO: {args.pregunta}\n")
        continuar(grafo, args.thread, args.pregunta, args.max_pasos)
    elif args.comando == "retomar":
        _imprimir(f"=== SE RETOMA {args.thread} (mismo thread_id, otro proceso) ===")
        retomar(grafo, args.thread, args.decision, args.aprobador, args.comentario)

    if args.comando == "iniciar" and args.interactivo and solicitud_pendiente(grafo, args.thread):
        mostrar_resultado(grafo, args.thread)
        decision = "aprobar" if input("¿Aprobás? (s/n): ").strip().lower().startswith("s") else "rechazar"
        aprobador = input("Tu legajo (ej. EMP-900): ").strip()
        retomar(grafo, args.thread, decision, aprobador)
    mostrar_resultado(grafo, args.thread)


if __name__ == "__main__":
    main()

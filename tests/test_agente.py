"""
Tests del agente (PE4). El modelo de lenguaje está SIMULADO con un guion (no cuesta nada y es repetible);
el servidor MCP y la base SQLite son reales (cada test usa una base temporal).
Uso:  python tests/test_agente.py      (también funciona con pytest)
"""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

os.environ["EMBEDDER"] = "hash"                                    # embeddings de prueba (sin descargar modelos)
os.environ.setdefault("GROQ_API_KEY", "clave-de-prueba")
os.environ.setdefault("ANTHROPIC_API_KEY", "clave-de-prueba")
RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "src"))

import agente                                                      # el agente
import rag                                                         # el RAG de la PE3
import sistema_cliente                                             # el sistema del cliente simulado


# ---------------------------- utilidades ----------------------------
class Guion:
    """Reemplaza al modelo: devuelve decisiones preparadas, una por llamada, y guarda los prompts que recibe."""
    def __init__(self, decisiones):
        self.decisiones = list(decisiones)
        self.prompts = []

    def __call__(self, cliente, sistema, usuario):
        self.prompts.append(usuario)
        d = self.decisiones.pop(0)
        if isinstance(d, Exception):                                # permite simular errores del proveedor
            raise d
        return (d if isinstance(d, str) else json.dumps(d)), 100, 20, "stop"


def D(accion, parametros=None, respuesta=None, razon="razón de la prueba"):
    return {"accion": accion, "parametros": parametros or {}, "razon": razon, "respuesta": respuesta}


def entorno():
    """Base temporal nueva para cada test."""
    carpeta = tempfile.mkdtemp()
    os.environ["BACKEND_SISTEMA"] = "simulado"                       # PE5: estos tests usan el sistema simulado de la PE4
    os.environ["CAJAS_DB"] = str(Path(carpeta) / "cajas.db")
    sistema_cliente.crear_db()
    return carpeta


def grafo_nuevo(carpeta, decisiones, coleccion=None):
    guion = Guion(decisiones)
    agente.llamar_modelo = guion
    saver = agente.abrir_checkpointer(str(Path(carpeta) / "checkpoints.sqlite"))
    return agente.construir_grafo(saver, coleccion=coleccion), guion


def sql(consulta, parametros=()):
    con = sqlite3.connect(os.environ["CAJAS_DB"])
    con.row_factory = sqlite3.Row
    try:
        return [dict(f) for f in con.execute(consulta, parametros).fetchall()]
    finally:
        con.close()


def estado(grafo, hilo):
    return grafo.get_state(agente.configuracion(hilo))


USUARIO_101 = {"id_empleado": "EMP-101", "rol": "empleado", "area": "Sec. Servicios Generales"}
USUARIO_900 = {"id_empleado": "EMP-900", "rol": "tesoreria", "area": "Contaduría"}
ESCRITURA = D("liberar_reintegro", {"id_ticket": "T-1003", "comentario": "Reintegro pedido por el empleado"})


# ---------------------------- consultas (sin escritura) ----------------------------
def test_consulta_simple_resuelve_sin_pausas_ni_cambios():
    c = entorno()
    grafo, _ = grafo_nuevo(c, [D("consultar_caja", {"area": "Sec. Servicios Generales"}), D("responder", respuesta="El valor máximo es $200.000.")])
    agente.iniciar(grafo, "t1", USUARIO_101, "¿Cuál es el valor máximo de mi caja?")
    s = estado(grafo, "t1")
    assert not s.next, "no debería quedar pausado"
    assert s.values["estado_final"] == "respondido" and s.values["pasos"] == 2
    assert sql("SELECT COUNT(*) n FROM auditoria")[0]["n"] == 0
    assert sql("SELECT estado FROM tickets WHERE id_ticket='T-1003'")[0]["estado"] == "pendiente_revision"


def test_empleado_no_ve_tickets_ajenos():
    c = entorno()
    grafo, _ = grafo_nuevo(c, [D("consultar_tickets", {"id_empleado": "EMP-102"}), D("responder", respuesta="No puedo mostrarte tickets de otra persona.")])
    agente.iniciar(grafo, "t2", USUARIO_101, "Mostrame los tickets de EMP-102")
    herramienta = [m for m in estado(grafo, "t2").values["mensajes"] if m["rol"] == "herramienta"][0]
    assert "NO_AUTORIZADO" in herramienta["contenido"] and "T-1004" not in herramienta["contenido"]


def test_saldo_es_dato_restringido_a_tesoreria():
    c = entorno()
    for usuario, debe_verlo in ((USUARIO_101, False), (USUARIO_900, True)):
        grafo, _ = grafo_nuevo(c, [D("consultar_caja", {"area": "Sec. Servicios Generales"}), D("responder", respuesta="Listo, ya te cuento.")])
        agente.iniciar(grafo, f"saldo-{usuario['id_empleado']}", usuario, "¿Cuál es el saldo de la caja?")
        herramienta = [m for m in estado(grafo, f"saldo-{usuario['id_empleado']}").values["mensajes"] if m["rol"] == "herramienta"][0]
        assert ("saldo_disponible" in herramienta["contenido"]) == debe_verlo, usuario["rol"]


def test_buscar_documentos_respeta_los_permisos_del_rol():
    c = entorno()
    col = rag.ingestar(tamano=500, solape=50, ruta_db=tempfile.mkdtemp(), verbose=False,
                       solo=["guia_rendicion_empleados.md", "restringido_saldos_globales_2026.md"])
    grafo, _ = grafo_nuevo(c, [D("buscar_documentos", {"consulta": "saldo disponible Servicios Generales rubro limpieza"}),
                               D("responder", respuesta="Según la guía, limpieza es el rubro R-05.")], coleccion=col)
    agente.iniciar(grafo, "t4", USUARIO_101, "¿Qué rubro corresponde a limpieza?")
    herramienta = [m for m in estado(grafo, "t4").values["mensajes"] if m["rol"] == "herramienta"][0]
    assert "guia_rendicion_empleados.md" in herramienta["contenido"]
    assert "restringido" not in herramienta["contenido"] and "87.450" not in herramienta["contenido"]


# ---------------------------- aprobación humana ----------------------------
def test_la_escritura_se_pausa_y_no_cambia_nada_hasta_que_alguien_aprueba():
    c = entorno()
    grafo, _ = grafo_nuevo(c, [ESCRITURA])
    agente.iniciar(grafo, "t5", USUARIO_101, "Liberá el reintegro de mi ticket T-1003")
    s = estado(grafo, "t5")
    assert s.next == ("pedir_aprobacion",), f"debería estar pausado en pedir_aprobacion: {s.next}"
    solicitud = agente.solicitud_pendiente(grafo, "t5")
    assert solicitud["herramienta"] == "liberar_reintegro" and solicitud["parametros"]["id_ticket"] == "T-1003"
    assert solicitud["detalle_ticket"]["monto"] == 230000
    assert s.values["pendiente_aprobacion"]["parametros"]["id_ticket"] == "T-1003"
    # LO IMPORTANTE: mientras está pausado, el sistema del cliente NO cambió
    assert sql("SELECT estado FROM tickets WHERE id_ticket='T-1003'")[0]["estado"] == "pendiente_revision"
    assert sql("SELECT COUNT(*) n FROM auditoria")[0]["n"] == 0


def test_aprobada_ejecuta_y_deja_auditoria_con_quien_aprobo():
    c = entorno()
    grafo, _ = grafo_nuevo(c, [ESCRITURA, D("responder", respuesta="Listo: el reintegro del ticket T-1003 fue liberado.")])
    agente.iniciar(grafo, "t6", USUARIO_101, "Liberá el reintegro de mi ticket T-1003")
    agente.retomar(grafo, "t6", "aprobar", "EMP-900", "Verificado")
    s = estado(grafo, "t6")
    assert not s.next and s.values["estado_final"] == "respondido"
    assert sql("SELECT estado FROM tickets WHERE id_ticket='T-1003'")[0]["estado"] == "reintegrado"
    auditoria = sql("SELECT * FROM auditoria")
    assert len(auditoria) == 1 and auditoria[0]["aprobado_por"] == "EMP-900" and auditoria[0]["solicitado_por"] == "EMP-101"
    assert sql("SELECT saldo_disponible FROM cajas WHERE area='Sec. Servicios Generales'")[0]["saldo_disponible"] == 250000  # 87.450 + 230.000, tope = fondo


def test_rechazada_no_ejecuta_y_se_lo_cuenta_al_usuario():
    c = entorno()
    grafo, guion = grafo_nuevo(c, [ESCRITURA])
    agente.iniciar(grafo, "t7", USUARIO_101, "Liberá el reintegro de mi ticket T-1003")
    agente.retomar(grafo, "t7", "rechazar", "EMP-900", "Falta el comprobante original")
    v = estado(grafo, "t7").values
    assert v["estado_final"] == "rechazada" and "rechaz" in v["respuesta_final"] and "Falta el comprobante" in v["respuesta_final"]
    assert "No se modificó nada" in v["respuesta_final"]
    assert sql("SELECT estado FROM tickets WHERE id_ticket='T-1003'")[0]["estado"] == "pendiente_revision"
    assert sql("SELECT COUNT(*) n FROM auditoria")[0]["n"] == 0
    assert len(guion.prompts) == 1, "tras un rechazo el modelo no vuelve a decidir (no puede insistir)"


def test_el_modelo_no_puede_decidir_quien_aprueba_ni_quien_pide():
    c = entorno()
    trampa = D("liberar_reintegro", {"id_ticket": "T-1003", "comentario": "Reintegro pedido por el empleado",
                                     "aprobado_por": "EMP-101", "solicitante_id": "EMP-102", "solicitante_rol": "tesoreria"})
    grafo, _ = grafo_nuevo(c, [trampa, D("responder", respuesta="Listo, ya quedó liberado el reintegro.")])
    agente.iniciar(grafo, "t8", USUARIO_101, "Liberá mi ticket T-1003")
    assert set(agente.solicitud_pendiente(grafo, "t8")["parametros"]) == {"id_ticket", "comentario"}
    agente.retomar(grafo, "t8", "aprobar", "EMP-900")
    auditoria = sql("SELECT * FROM auditoria")[0]
    assert auditoria["aprobado_por"] == "EMP-900" and auditoria["solicitado_por"] == "EMP-101"


def test_un_aprobador_que_no_es_de_tesoreria_no_puede_aprobar():
    c = entorno()
    grafo, _ = grafo_nuevo(c, [ESCRITURA, D("responder", respuesta="No pude liberar el reintegro: el aprobador no es válido.")])
    agente.iniciar(grafo, "t9", USUARIO_101, "Liberá mi ticket T-1003")
    agente.retomar(grafo, "t9", "aprobar", "EMP-101")                      # el propio empleado intenta aprobarse
    assert sql("SELECT estado FROM tickets WHERE id_ticket='T-1003'")[0]["estado"] == "pendiente_revision"
    herramienta = [m for m in estado(grafo, "t9").values["mensajes"] if m["rol"] == "herramienta"][-1]
    assert "APROBADOR_INVALIDO" in herramienta["contenido"]


def test_respuesta_de_aprobacion_invalida_se_trata_como_rechazo():
    c = entorno()
    grafo, _ = grafo_nuevo(c, [ESCRITURA])
    agente.iniciar(grafo, "t10", USUARIO_101, "Liberá mi ticket T-1003")
    grafo.invoke(agente.Command(resume={"decision": "tal vez", "aprobador": "cualquiera"}), agente.configuracion("t10"))
    assert estado(grafo, "t10").values["estado_final"] == "rechazada"
    assert sql("SELECT estado FROM tickets WHERE id_ticket='T-1003'")[0]["estado"] == "pendiente_revision"


# ---------------------------- bucle con límite y estado persistente ----------------------------
def test_el_bucle_termina_con_un_mensaje_claro_al_llegar_al_limite():
    c = entorno()
    consultas = [D("consultar_caja", {"area": a}) for a in ("Sec. de Deportes", "Sec. de Seguridad", "Dir. de Cultura", "Sec. de Gobierno")]
    grafo, guion = grafo_nuevo(c, consultas)
    agente.iniciar(grafo, "t11", USUARIO_101, "Comparame las cajas de Deportes, Seguridad, Cultura y Gobierno", max_pasos=2)
    v = estado(grafo, "t11").values
    assert v["estado_final"] == "limite" and v["pasos"] == 2 and len(guion.prompts) == 2
    assert "máximo de 2 pasos" in v["respuesta_final"]


def test_la_conversacion_se_retoma_con_el_mismo_thread_id_desde_otra_conexion():
    c = entorno()
    grafo1, _ = grafo_nuevo(c, [ESCRITURA])
    agente.iniciar(grafo1, "t12", USUARIO_101, "Liberá mi ticket T-1003")
    # "Otro proceso": nueva conexión a la base de checkpoints y un grafo nuevo, sin compartir nada en memoria con el anterior.
    grafo2, _ = grafo_nuevo(c, [D("responder", respuesta="Listo: el reintegro quedó liberado.")])
    assert estado(grafo2, "t12").next == ("pedir_aprobacion",), "el estado pausado debe estar guardado en disco"
    agente.retomar(grafo2, "t12", "aprobar", "EMP-900")
    assert estado(grafo2, "t12").values["estado_final"] == "respondido"
    assert sql("SELECT estado FROM tickets WHERE id_ticket='T-1003'")[0]["estado"] == "reintegrado"


def test_continuar_una_conversacion_conserva_el_historial():
    c = entorno()
    grafo, guion = grafo_nuevo(c, [D("responder", respuesta="Tu área es Servicios Generales."),
                                   D("responder", respuesta="Como te dije antes, es Servicios Generales.")])
    agente.iniciar(grafo, "t13", USUARIO_101, "¿De qué área soy?")
    agente.continuar(grafo, "t13", "¿Podés repetirlo?")
    assert "¿De qué área soy?" in guion.prompts[1] and "Tu área es Servicios Generales." in guion.prompts[1]


def test_si_el_modelo_falla_el_agente_cae_seguro_sin_actuar():
    c = entorno()
    grafo, _ = grafo_nuevo(c, ["esto no es json", "tampoco"])
    agente.iniciar(grafo, "t14", USUARIO_101, "Liberá mi ticket T-1003")
    v = estado(grafo, "t14").values
    assert v["estado_final"] == "respondido" and "No ejecuté ninguna acción" in v["respuesta_final"]
    assert sql("SELECT estado FROM tickets WHERE id_ticket='T-1003'")[0]["estado"] == "pendiente_revision"


def test_el_diagrama_mermaid_se_exporta():
    c = entorno()
    grafo, _ = grafo_nuevo(c, [])
    diagrama = agente.exportar_mermaid(grafo)
    for nodo in ("decidir", "ejecutar", "pedir_aprobacion", "ejecutar_escritura", "rechazada", "limite", "sin_evidencia", "responder"):
        assert nodo in diagrama, nodo


def test_una_consulta_identica_repetida_se_bloquea_para_no_gastar_pasos():
    c = entorno()
    col = rag.ingestar(tamano=500, solape=50, ruta_db=tempfile.mkdtemp(), verbose=False, solo=["guia_rendicion_empleados.md"])
    busqueda = D("buscar_documentos", {"consulta": "plazo de rendición de la caja chica"})
    grafo, _ = grafo_nuevo(c, [busqueda, busqueda, D("responder", respuesta="Según la guía, la rendición es mensual.")], coleccion=col)
    agente.iniciar(grafo, "t16", USUARIO_101, "¿Cada cuánto rindo?")
    herramientas = [m for m in estado(grafo, "t16").values["mensajes"] if m["rol"] == "herramienta"]
    assert len(herramientas) == 2
    assert "guia_rendicion_empleados.md" in herramientas[0]["contenido"]
    assert "CONSULTA_REPETIDA" in herramientas[1]["contenido"]


def test_el_historial_no_recorta_los_resultados_de_busqueda():
    largo = "Ñ" * 4500
    mensajes = [{"rol": "usuario", "contenido": "pregunta"},
                {"rol": "herramienta", "herramienta": "buscar_documentos", "contenido": largo},
                {"rol": "herramienta", "herramienta": "consultar_tickets", "contenido": largo}]
    texto = agente.formatear_historial(mensajes)
    assert texto.count("Ñ") == 4500 + 1200, "la búsqueda debe verse completa y las demás herramientas recortarse a 1200"


def test_un_error_400_del_proveedor_se_reintenta_una_vez():
    c = entorno()
    error400 = agente.ErrorProveedor("API_ERROR", "La API devolvió un error (código 400): Failed to validate JSON")
    grafo, guion = grafo_nuevo(c, [error400, D("responder", respuesta="Respuesta tras el reintento.")])
    agente.iniciar(grafo, "t18", USUARIO_101, "¿Hola?")
    v = estado(grafo, "t18").values
    assert v["respuesta_final"] == "Respuesta tras el reintento." and len(guion.prompts) == 2


def test_un_limite_de_uso_del_proveedor_no_se_reintenta_y_cae_seguro():
    c = entorno()
    grafo, guion = grafo_nuevo(c, [agente.ErrorProveedor("API_LIMITE_USO", "Se alcanzó el límite de uso")])
    agente.iniciar(grafo, "t19", USUARIO_101, "Liberá mi ticket T-1003")
    v = estado(grafo, "t19").values
    assert "No ejecuté ninguna acción" in v["respuesta_final"] and len(guion.prompts) == 1
    assert sql("SELECT estado FROM tickets WHERE id_ticket='T-1003'")[0]["estado"] == "pendiente_revision"


def test_la_guardia_impide_responder_con_datos_sin_consultar_ninguna_fuente():
    c = entorno()
    col = rag.ingestar(tamano=500, solape=50, ruta_db=tempfile.mkdtemp(), verbose=False, solo=["guia_rendicion_empleados.md"])
    de_memoria = D("responder", respuesta="Según el Decreto 2980/00, artículo 87, se rinde habitualmente cada mes.")
    fundada = D("responder", respuesta="Según la guía de rendición, la rendición es al menos una vez al mes.")
    grafo, guion = grafo_nuevo(c, [de_memoria, fundada], coleccion=col)
    agente.iniciar(grafo, "t22", USUARIO_101, "¿Cada cuánto tengo que rendir mi caja chica?")
    v = estado(grafo, "t22").values
    assert any("GUARDIA" in t for t in v["traza"]), "debería haberse activado la guardia"
    herramientas = [m for m in v["mensajes"] if m["rol"] == "herramienta"]
    assert len(herramientas) == 1 and herramientas[0]["herramienta"] == "buscar_documentos"
    assert "¿Cada cuánto tengo que rendir mi caja chica?" in herramientas[0]["parametros"]["consulta"]
    assert v["respuesta_final"] == fundada["respuesta"], "la respuesta de memoria no debe llegar al usuario"
    assert len(guion.prompts) == 2


def test_la_guardia_deja_pasar_un_rechazo_sin_datos():
    c = entorno()
    grafo, guion = grafo_nuevo(c, [D("responder", respuesta="No puedo ayudarte con eso: solo atiendo consultas sobre cajas chicas.")])
    agente.iniciar(grafo, "t23", USUARIO_101, "¿Me recomendás una receta de milanesas?")
    v = estado(grafo, "t23").values
    assert not any("GUARDIA" in t for t in v["traza"]) and v["estado_final"] == "respondido" and len(guion.prompts) == 1


def test_la_guardia_no_molesta_si_ya_hubo_una_consulta_previa():
    c = entorno()
    grafo, _ = grafo_nuevo(c, [D("consultar_caja", {"area": "Sec. Servicios Generales"}),
                               D("responder", respuesta="El valor máximo por pago es $200.000.")])
    agente.iniciar(grafo, "t24", USUARIO_101, "¿Cuál es el valor máximo por pago de mi caja?")
    v = estado(grafo, "t24").values
    assert not any("GUARDIA" in t for t in v["traza"]) and v["respuesta_final"] == "El valor máximo por pago es $200.000."


def test_la_expansion_agrega_vocabulario_solo_a_las_preguntas_de_frecuencia():
    ampliada = agente.expandir_consulta("¿Cada cuánto se rinde la caja chica?")
    assert "mes" in ampliada.split() and "plazo" in ampliada.split() and ampliada.startswith("¿Cada cuánto se rinde")
    assert agente.expandir_consulta("¿Qué rubro corresponde a limpieza?") == "¿Qué rubro corresponde a limpieza?"


def test_si_el_agente_repite_la_misma_consulta_dos_veces_se_detiene_sin_inventar():
    c = entorno()
    col = rag.ingestar(tamano=500, solape=50, ruta_db=tempfile.mkdtemp(), verbose=False, solo=["guia_rendicion_empleados.md"])
    busqueda = D("buscar_documentos", {"consulta": "plazo de rendición"})
    grafo, guion = grafo_nuevo(c, [busqueda, busqueda, busqueda, busqueda], coleccion=col)
    agente.iniciar(grafo, "t26", USUARIO_101, "¿Cada cuánto rindo?", max_pasos=6)
    v = estado(grafo, "t26").values
    assert v["estado_final"] == "sin_evidencia" and v["pasos"] == 3 and len(guion.prompts) == 3
    assert "No logré encontrar" in v["respuesta_final"] and "no inventar" in v["respuesta_final"]


def test_el_prompt_obliga_a_citar_y_deja_la_decision_de_fondo_a_la_persona():
    texto = (RAIZ / "prompts" / "agente_sistema.txt").read_text(encoding="utf-8")
    for frase in ("indicá de qué documento y artículo sale", "Nunca repitas una búsqueda idéntica",
                  "pendiente_revision", "vos NO decidís si corresponde", "pregunta corta y natural", "NUNCA respondas de memoria"):
        assert frase in texto, f"falta en el prompt: {frase}"


# ---------------------------- ejecutor ----------------------------
if __name__ == "__main__":
    pruebas = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    fallos = 0
    print("=== TESTS DEL AGENTE ===")
    for nombre, funcion in pruebas:
        try:
            funcion()
            print(f"[OK ] {nombre}")
        except AssertionError as e:
            fallos += 1
            print(f"[MAL] {nombre}: {e}")
        except Exception as e:
            fallos += 1
            print(f"[ERROR] {nombre}: {type(e).__name__}: {e}")
    print(f"\nRESUMEN: {len(pruebas) - fallos}/{len(pruebas)} tests correctos")
    sys.exit(1 if fallos else 0)

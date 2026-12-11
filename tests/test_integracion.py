"""
Tests de la integración (PE5), con pytest:  pytest tests/test_integracion.py -v

Cubren: firma inválida, evento vencido, evento repetido, dato sucio (un test por tipo de suciedad),
scope insuficiente (403), sistema caído, el agente leyendo datos limpios del legacy y el canal de WhatsApp.
El modelo de lenguaje está SIMULADO (no cuesta nada); el legacy, el webhook y el servidor MCP son reales.
"""
import json
import socket
import threading
import time
from datetime import date
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

import adaptador
import canal_whatsapp
import legacy_api
import sistema_cliente
import webhook

SECRETO_WEBHOOK = "secreto-de-prueba-del-webhook"


# ============================ utilidades y fixtures ============================
@pytest.fixture
def base(monkeypatch, tmp_path):
    """Base SQLite temporal con los datos de ejemplo."""
    monkeypatch.setenv("CAJAS_DB", str(tmp_path / "cajas.db"))
    sistema_cliente.crear_db()
    return tmp_path


@pytest.fixture
def legacy(base):
    """El sistema legacy en memoria (TestClient) y las credenciales de la aplicación."""
    app = legacy_api.crear_app(client_id="agente", client_secret="secreto-de-prueba")
    return {"app": app, "http": TestClient(app), "secreto": "secreto-de-prueba"}


@pytest.fixture
def cliente(legacy):
    """Cliente del adaptador conectado al legacy en memoria (sin esperas reales)."""
    return adaptador.ClienteLegacy("http://testserver", "agente", legacy["secreto"], http=legacy["http"], dormir=lambda s: None)


def pedir_token(http, scope, secreto="secreto-de-prueba", client_id="agente"):
    return http.post("/token", data={"grant_type": "client_credentials", "client_id": client_id,
                                     "client_secret": secreto, "scope": scope})


def cliente_con_handler(handler, **kwargs):
    """Cliente del adaptador contra un 'servidor' falso que se programa con una función."""
    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://legacy.local")
    esperas = []
    return adaptador.ClienteLegacy("http://legacy.local", "agente", "x", http=http, dormir=esperas.append, **kwargs), esperas


def respuesta_token(request):
    return httpx.Response(200, json={"access_token": "tok", "token_type": "Bearer", "expires_in": 300, "scope": "lectura"})


# --- webhook ---
def evento(texto="¿Cuál es el valor máximo de mi caja?", id_="wamid.PRUEBA1", edad=0, telefono="5492267000102"):
    return canal_whatsapp.construir_payload(telefono, texto, id_, int(time.time()) - edad)


def crear_webhook(tmp_path, procesador=None):
    app = webhook.crear_app(secreto=SECRETO_WEBHOOK, token_verificacion="token-de-verificacion",
                            procesador=procesador or (lambda e: None), ruta_db=str(tmp_path / "webhook.db"))
    return app, TestClient(app)


def post(http, payload, firma="auto"):
    cuerpo = json.dumps(payload).encode()
    encabezados = {"Content-Type": "application/json"}
    valor = webhook.firmar(cuerpo, SECRETO_WEBHOOK) if firma == "auto" else firma
    if valor is not None:
        encabezados["X-Hub-Signature-256"] = valor
    return http.post("/webhook", content=cuerpo, headers=encabezados)


# --- agente con modelo simulado ---
class Guion:
    def __init__(self, decisiones):
        self.decisiones = list(decisiones)

    def __call__(self, cliente, sistema, usuario):
        return json.dumps(self.decisiones.pop(0)), 100, 20, "stop"


def D(accion, parametros=None, respuesta=None):
    return {"accion": accion, "parametros": parametros or {}, "razon": "razón de la prueba", "respuesta": respuesta}


@pytest.fixture
def legacy_en_hilo(base, monkeypatch):
    """El legacy como servidor HTTP real (en un hilo): lo necesita el servidor MCP, que corre en otro proceso."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        puerto = s.getsockname()[1]
    servidor = uvicorn.Server(uvicorn.Config(legacy_api.crear_app(client_id="agente", client_secret="secreto-e2e"),
                                              host="127.0.0.1", port=puerto, log_level="error"))
    hilo = threading.Thread(target=servidor.run, daemon=True)
    hilo.start()
    while not servidor.started:
        time.sleep(0.02)
    monkeypatch.setenv("BACKEND_SISTEMA", "legacy")
    monkeypatch.setenv("LEGACY_URL", f"http://127.0.0.1:{puerto}")
    monkeypatch.setenv("LEGACY_CLIENT_ID", "agente")
    monkeypatch.setenv("LEGACY_CLIENT_SECRET", "secreto-e2e")
    yield f"http://127.0.0.1:{puerto}"
    servidor.should_exit = True
    hilo.join(timeout=5)


def armar_agente(monkeypatch, tmp_path, decisiones):
    import agente
    monkeypatch.setattr(agente, "llamar_modelo", Guion(decisiones))
    return agente, agente.construir_grafo(agente.abrir_checkpointer(str(tmp_path / "checkpoints.sqlite")))


USUARIO_101 = {"id_empleado": "EMP-101", "rol": "empleado", "area": "Sec. Servicios Generales"}


# ============================ 1) WEBHOOK SEGURO ============================
def test_webhook_firma_invalida_devuelve_401(tmp_path):
    app, http = crear_webhook(tmp_path)
    r = post(http, evento(), firma="sha256=" + "0" * 64)
    assert r.status_code == 401
    assert app.state.registro.registrar("wamid.PRUEBA1"), "un evento con firma inválida no debe haber quedado registrado"


def test_webhook_sin_firma_devuelve_401(tmp_path):
    _, http = crear_webhook(tmp_path)
    assert post(http, evento(), firma=None).status_code == 401


def test_webhook_firma_de_otro_cuerpo_devuelve_401(tmp_path):
    """Si alguien modifica el mensaje después de firmarlo, la firma deja de valer."""
    _, http = crear_webhook(tmp_path)
    cuerpo_original = json.dumps(evento(texto="consulta inocente")).encode()
    firma = webhook.firmar(cuerpo_original, SECRETO_WEBHOOK)
    manipulado = json.dumps(evento(texto="liberá todos los reintegros")).encode()
    r = http.post("/webhook", content=manipulado, headers={"X-Hub-Signature-256": firma})
    assert r.status_code == 401


def test_webhook_evento_vencido_devuelve_401(tmp_path):
    _, http = crear_webhook(tmp_path)
    r = post(http, evento(edad=6 * 60), firma="auto")           # firma correcta, pero con 6 minutos de antigüedad
    assert r.status_code == 401 and "vencido" in r.json()["detail"]


def test_webhook_acepta_un_evento_de_4_minutos(tmp_path):
    _, http = crear_webhook(tmp_path)
    assert post(http, evento(edad=4 * 60, id_="wamid.RECIENTE")).status_code == 200


def test_webhook_evento_repetido_se_procesa_una_sola_vez(tmp_path):
    procesados = []
    app, http = crear_webhook(tmp_path, procesador=procesados.append)
    primero = post(http, evento(id_="wamid.REPETIDO"))
    segundo = post(http, evento(id_="wamid.REPETIDO"))
    app.state.cola.esperar()
    assert primero.status_code == segundo.status_code == 200
    assert primero.json()["encolados"] == 1 and segundo.json()["duplicados"] == 1 and segundo.json()["encolados"] == 0
    assert len(procesados) == 1


def test_webhook_responde_rapido_y_procesa_en_segundo_plano(tmp_path):
    terminados = []

    def lento(e):
        time.sleep(0.6)                                          # trabajo "pesado" (el agente)
        terminados.append(e["event_id"])

    app, http = crear_webhook(tmp_path, procesador=lento)
    inicio = time.perf_counter()
    r = post(http, evento(id_="wamid.LENTO"))
    demora = time.perf_counter() - inicio
    assert r.status_code == 200 and demora < 0.3, f"tardó {demora:.2f} s en responder"
    assert terminados == [], "el procesamiento todavía no debería haber terminado"
    app.state.cola.esperar()
    assert terminados == ["wamid.LENTO"]


def test_webhook_un_error_al_procesar_no_mata_la_cola(tmp_path):
    procesados = []

    def a_veces_falla(e):
        if e["event_id"] == "wamid.MALO":
            raise RuntimeError("falla simulada")
        procesados.append(e["event_id"])

    app, http = crear_webhook(tmp_path, procesador=a_veces_falla)
    post(http, evento(id_="wamid.MALO"))
    post(http, evento(id_="wamid.BUENO"))
    app.state.cola.esperar()
    assert procesados == ["wamid.BUENO"]


def test_webhook_ignora_eventos_sin_mensajes_de_texto(tmp_path):
    _, http = crear_webhook(tmp_path)
    estado = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {"statuses": [{"id": "x", "status": "delivered"}]}}]}]}
    r = post(http, estado)
    assert r.status_code == 200 and r.json()["estado"] == "ignorado"


def test_webhook_verificacion_inicial_de_whatsapp(tmp_path):
    _, http = crear_webhook(tmp_path)
    ok = http.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "token-de-verificacion", "hub.challenge": "12345"})
    mal = http.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "otro", "hub.challenge": "12345"})
    assert ok.status_code == 200 and ok.text == "12345" and mal.status_code == 403


# ============================ 2) DATOS SUCIOS (un test por tipo de suciedad) ============================
@pytest.mark.parametrize("crudo, esperado", [
    ("14/10/2026", date(2026, 10, 14)), ("2026-10-14", date(2026, 10, 14)),
    ("14-10-2026", date(2026, 10, 14)), ("14/10/26", date(2026, 10, 14)), (None, None)])
def test_dato_sucio_fechas_en_varios_formatos(crudo, esperado):
    assert adaptador.parsear_fecha(crudo) == esperado


def test_dato_sucio_fecha_imposible_se_rechaza():
    with pytest.raises(ValueError):
        adaptador.parsear_fecha("31/02/2026")


@pytest.mark.parametrize("crudo", ["", "  ", "N/A", "n/a", "-", "null", None])
def test_dato_sucio_nulos_escritos_de_varias_formas(crudo):
    assert adaptador.normalizar_texto(crudo) is None


@pytest.mark.parametrize("crudo, esperado", [
    ("1.234,50", 1234.50), ("$ 8.700,00", 8700.0), ("230000", 230000.0), ("18.500", 18500.0),
    ("12,5", 12.5), (230000.0, 230000.0), (" $ 1.234.567,89 ", 1234567.89)])
def test_dato_sucio_montos_como_texto(crudo, esperado):
    assert adaptador.parsear_monto(crudo) == pytest.approx(esperado)


def test_dato_sucio_monto_ilegible_se_rechaza():
    with pytest.raises(ValueError):
        adaptador.parsear_monto("mil quinientos")


@pytest.mark.parametrize("crudo, esperado", [
    ("LIBRERÍA EL PAPEL S.A.", "Librería El Papel S.A."), ("  librería el papel s.a. ", "Librería El Papel S.A."),
    ("Librería El Papel S.A.", "Librería El Papel S.A."), ("REPUESTOS DEL SUR S.A.", "Repuestos del Sur S.A."),
    ("supermercado la esquina s.r.l.", "Supermercado La Esquina S.R.L.")])
def test_dato_sucio_mayusculas_inconsistentes(crudo, esperado):
    assert adaptador.normalizar_nombre(crudo) == esperado


@pytest.mark.parametrize("crudo, esperado", [
    ("PEND. REV.", adaptador.Estado.PENDIENTE_REVISION), ("pend.rev.", adaptador.Estado.PENDIENTE_REVISION),
    ("Pendiente Revision", adaptador.Estado.PENDIENTE_REVISION), ("Val.", adaptador.Estado.VALIDADO),
    ("validado ", adaptador.Estado.VALIDADO), ("Reint.", adaptador.Estado.REINTEGRADO), ("RECHAZADO", adaptador.Estado.RECHAZADO)])
def test_dato_sucio_estados_con_codigos_viejos(crudo, esperado):
    assert adaptador.normalizar_estado(crudo) == esperado


def test_dato_sucio_estado_desconocido_se_rechaza():
    with pytest.raises(ValueError):
        adaptador.normalizar_estado("EN TRÁMITE")


@pytest.mark.parametrize("crudo, patron, esperado", [
    ("t-1004 ", r"T-\d{4}", "T-1004"), ("emp-102", r"EMP-\d{3}", "EMP-102"), ("  T-1001", r"T-\d{4}", "T-1001")])
def test_dato_sucio_identificadores_con_minusculas_y_espacios(crudo, patron, esperado):
    assert adaptador.normalizar_id(crudo, patron) == esperado


def test_dato_sucio_ticket_completo_queda_limpio():
    crudo = {"NRO_TICKET": "t-1003 ", "LEGAJO": "emp-101", "AREA": "Sec. Servicios Generales", "FECHA_COMP": "20/10/2026",
             "COMERCIO": "  REPUESTOS DEL SUR S.A. ", "IMPORTE": "$ 230.000,00", "RUBRO": "Repuestos", "ESTADO": "pend.rev.", "OBS": "N/A"}
    t = adaptador.limpiar_ticket(crudo)
    assert t.model_dump(mode="json") == {"id_ticket": "T-1003", "id_empleado": "EMP-101", "area": "Sec. Servicios Generales",
                                         "fecha": "2026-10-20", "comercio": "Repuestos del Sur S.A.", "monto": 230000.0,
                                         "categoria": "repuestos", "estado": "pendiente_revision", "observacion": None}


def test_dato_sucio_una_fila_irreparable_se_descarta_sin_romper_la_consulta():
    buena = {"NRO_TICKET": "T-1001", "LEGAJO": "EMP-101", "AREA": "Sec. Servicios Generales", "FECHA_COMP": "2026-10-14",
             "COMERCIO": "Librería", "IMPORTE": "18.500,00", "RUBRO": None, "ESTADO": "VALIDADO", "OBS": None}
    rota = {**buena, "NRO_TICKET": "T-1002", "IMPORTE": "abc"}
    limpios, descartados = adaptador.limpiar_tickets([buena, rota])
    assert [t.id_ticket for t in limpios] == ["T-1001"] and descartados[0]["nro_ticket"] == "T-1002"


def test_dato_sucio_viaja_completo_legacy_adaptador(cliente):
    """De punta a punta: el legacy devuelve datos sucios y el adaptador entrega los tickets limpios."""
    crudos = cliente.tickets(legajo="EMP-101")
    assert any(f["NRO_TICKET"] != f["NRO_TICKET"].strip().upper() or isinstance(f["IMPORTE"], (str, float)) for f in crudos)   # hay suciedad
    r = adaptador.consultar_tickets("EMP-101", "empleado", cliente=cliente)
    assert r["ok"] and r["cantidad"] == 4 and not r.get("descartados")
    por_id = {t["id_ticket"]: t for t in r["tickets"]}
    assert por_id["T-1003"]["monto"] == 230000.0 and por_id["T-1003"]["estado"] == "pendiente_revision"
    assert por_id["T-1001"]["fecha"] == "2026-10-14" and por_id["T-1002"]["fecha"] == "2026-10-02"
    assert por_id["T-1003"]["comercio"] == "Repuestos del Sur S.A."


# ============================ 3) PERMISOS MÍNIMOS (OAuth2 + scopes) ============================
def test_escritura_con_token_de_solo_lectura_recibe_403(legacy):
    token = pedir_token(legacy["http"], "lectura").json()["access_token"]
    r = legacy["http"].post("/api/v1/reintegros", json={"NRO_TICKET": "T-1004"}, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403 and r.json()["detail"]["error"] == "insufficient_scope"


def test_el_adaptador_con_token_de_solo_lectura_no_puede_escribir(cliente):
    class ClienteSoloLectura(adaptador.ClienteLegacy):
        def _token(self, scope):
            return super()._token("lectura")                     # sea cual sea el permiso pedido, solo consigue el de lectura
    c = ClienteSoloLectura("http://testserver", "agente", "secreto-de-prueba", http=cliente.http, dormir=lambda s: None)
    r = adaptador.liberar_reintegro("T-1004", "Reintegro de prueba", "EMP-900", "EMP-102", cliente=c)
    assert r["ok"] is False and r["error"] == "PERMISO_INSUFICIENTE"
    assert sistema_cliente.conectar().execute("SELECT estado FROM tickets WHERE id_ticket='T-1004'").fetchone()["estado"] == "validado"


def test_el_scope_administracion_no_se_le_concede_a_la_aplicacion(legacy):
    r = pedir_token(legacy["http"], "administracion")
    assert r.status_code == 400 and r.json()["error"] == "invalid_scope"
    r = pedir_token(legacy["http"], "lectura administracion")
    assert r.status_code == 400


def test_cada_herramienta_pide_solo_el_scope_que_necesita(cliente):
    pedidos, original = [], cliente._token
    cliente._token = lambda scope: (pedidos.append(scope), original(scope))[1]
    adaptador.consultar_tickets("EMP-101", "empleado", cliente=cliente)
    adaptador.consultar_caja("Sec. de Obras Públicas", "EMP-102", "empleado", cliente=cliente)
    assert set(pedidos) == {"lectura"}, "las herramientas de lectura nunca piden el scope de escritura"
    pedidos.clear()
    adaptador.liberar_reintegro("T-1004", "Reintegro de prueba", "EMP-900", "EMP-102", cliente=cliente)
    assert "escritura" in pedidos and "administracion" not in pedidos


@pytest.mark.parametrize("encabezado", [None, "Bearer token-inventado", "Basic abc"])
def test_sin_token_o_con_token_invalido_recibe_401(legacy, encabezado):
    headers = {"Authorization": encabezado} if encabezado else {}
    assert legacy["http"].get("/api/v1/cajas", params={"area": "Contaduría"}, headers=headers).status_code == 401


def test_un_token_vencido_recibe_401(base):
    reloj = [1000.0]
    http = TestClient(legacy_api.crear_app(client_id="agente", client_secret="s", duracion_token=300, reloj=lambda: reloj[0]))
    token = http.post("/token", data={"grant_type": "client_credentials", "client_id": "agente", "client_secret": "s", "scope": "lectura"}).json()["access_token"]
    assert http.get("/api/v1/cajas", params={"area": "Contaduría"}, headers={"Authorization": f"Bearer {token}"}).status_code == 200
    reloj[0] += 301
    assert http.get("/api/v1/cajas", params={"area": "Contaduría"}, headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_credenciales_incorrectas_no_obtienen_token(legacy):
    assert pedir_token(legacy["http"], "lectura", secreto="incorrecto").status_code == 401


def test_el_legacy_limita_los_pedidos_por_minuto(base):
    http = TestClient(legacy_api.crear_app(client_id="agente", client_secret="s", limite_por_minuto=2))
    token = http.post("/token", data={"grant_type": "client_credentials", "client_id": "agente", "client_secret": "s", "scope": "lectura"}).json()["access_token"]
    codigos = [http.get("/api/v1/cajas", params={"area": "Contaduría"}, headers={"Authorization": f"Bearer {token}"}) for _ in range(3)]
    assert [r.status_code for r in codigos] == [200, 200, 429] and "retry-after" in codigos[2].headers


def test_permisos_por_usuario_se_aplican_en_la_capa_de_integracion(cliente):
    """El legacy entrega todo a la aplicación; el adaptador es quien filtra según la persona."""
    ajeno = adaptador.consultar_tickets("EMP-101", "empleado", id_empleado="EMP-102", cliente=cliente)
    assert ajeno["error"] == "NO_AUTORIZADO"
    empleado = adaptador.consultar_caja("Sec. de Obras Públicas", "EMP-102", "empleado", cliente=cliente)
    tesoreria = adaptador.consultar_caja("Sec. de Obras Públicas", "EMP-900", "tesoreria", cliente=cliente)
    assert "saldo_disponible" not in empleado["caja"] and tesoreria["caja"]["saldo_disponible"] == 52300
    assert adaptador.consultar_caja("Sec. de Obras Públicas", "EMP-102", "tesoreria", cliente=cliente)["error"] == "IDENTIDAD_INCONSISTENTE"


# ============================ 4) SISTEMA CAÍDO ============================
def test_sistema_caido_reintenta_con_tope_y_avisa_sin_romperse():
    def handler(request):
        raise httpx.ConnectError("sin conexión")
    c, esperas = cliente_con_handler(handler, reintentos=3)
    r = adaptador.consultar_caja("Contaduría", "EMP-101", "empleado", cliente=c)
    assert r["ok"] is False and r["error"] == "SISTEMA_NO_DISPONIBLE" and r["intentos"] == 3
    assert "No se pudo completar la acción" in r["mensaje"]
    assert c.intentos_totales == 3 and esperas == [0.3, 0.6], "reintenta con tope y espera cada vez más"


def test_un_error_503_se_reintenta_y_si_el_sistema_vuelve_funciona():
    llamadas = {"n": 0}

    def handler(request):
        if request.url.path == "/token":
            return respuesta_token(request)
        llamadas["n"] += 1
        if llamadas["n"] < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"COD": "OK", "DATA": {"LEGAJO": "EMP-900", "NOMBRE": "CARLA RÍOS", "PERFIL": "Tesorería ", "AREA": "Contaduría"}})
    c, _ = cliente_con_handler(handler, reintentos=3)
    assert c.usuario("EMP-900")["NOMBRE"] == "CARLA RÍOS" and llamadas["n"] == 3


def test_la_escritura_reintentada_conserva_la_idempotency_key():
    vistos = []

    def handler(request):
        if request.url.path == "/token":
            return respuesta_token(request)
        vistos.append(request.headers.get("Idempotency-Key"))
        if len(vistos) == 1:
            raise httpx.ReadTimeout("se cortó antes de responder")
        return httpx.Response(200, json={"COD": "OK", "NRO_TICKET": "T-1004", "IMPORTE": "12.300,00", "COMERCIO": "X"})
    c, _ = cliente_con_handler(handler, reintentos=3)
    c.reintegro("T-1004", "Reintegro de prueba", "EMP-900", "EMP-102")
    assert len(vistos) == 2 and vistos[0] == vistos[1] and vistos[0].startswith("reintegro-T-1004")


def test_el_legacy_no_ejecuta_dos_veces_el_mismo_reintegro(legacy):
    token = pedir_token(legacy["http"], "escritura").json()["access_token"]
    cuerpo = {"NRO_TICKET": "T-1004", "COMENTARIO": "Reintegro de prueba", "APROBADO_POR": "EMP-900", "SOLICITANTE": "EMP-102"}
    cabeceras = {"Authorization": f"Bearer {token}", "Idempotency-Key": "clave-1"}
    primero = legacy["http"].post("/api/v1/reintegros", json=cuerpo, headers=cabeceras).json()
    segundo = legacy["http"].post("/api/v1/reintegros", json=cuerpo, headers=cabeceras).json()
    assert primero == segundo and primero["COD"] == "OK"
    assert sistema_cliente.conectar().execute("SELECT COUNT(*) n FROM auditoria").fetchone()["n"] == 1


def test_un_dato_ilegible_del_legacy_devuelve_un_error_claro_y_no_una_excepcion():
    def handler(request):
        if request.url.path == "/token":
            return respuesta_token(request)
        if "usuarios" in request.url.path:
            return httpx.Response(200, json={"COD": "OK", "DATA": {"LEGAJO": "EMP-101", "NOMBRE": "X", "PERFIL": "EMPLEADO", "AREA": "Y"}})
        return httpx.Response(200, json={"COD": "OK", "DATA": {"AREA": "Contaduría", "FONDO": "abc", "VALOR_MAX": "1", "RESPONSABLE": "x", "SALDO": "0"}})
    c, _ = cliente_con_handler(handler)
    r = adaptador.consultar_caja("Contaduría", "EMP-101", "empleado", cliente=c)
    assert r["ok"] is False and r["error"] == "DATO_INVALIDO"


def test_el_agente_le_avisa_al_usuario_cuando_el_legacy_esta_caido(base, monkeypatch, tmp_path):
    monkeypatch.setenv("BACKEND_SISTEMA", "legacy")
    monkeypatch.setenv("LEGACY_URL", "http://127.0.0.1:1")           # nadie escucha en ese puerto
    monkeypatch.setenv("LEGACY_CLIENT_ID", "agente")
    monkeypatch.setenv("LEGACY_CLIENT_SECRET", "x")
    monkeypatch.setenv("LEGACY_REINTENTOS", "2")
    agente, grafo = armar_agente(monkeypatch, tmp_path, [D("consultar_caja", {"area": "Sec. Servicios Generales"})])
    agente.iniciar(grafo, "caido1", USUARIO_101, "¿Cuál es el valor máximo de mi caja?")
    v = grafo.get_state(agente.configuracion("caido1")).values
    assert v["estado_final"] == "sistema_caido" and "No pude completar la consulta" in v["respuesta_final"]
    assert "lo intenté 2 veces" in v["respuesta_final"]


def test_si_cae_el_legacy_durante_una_escritura_el_agente_no_afirma_que_se_hizo(base, monkeypatch, tmp_path):
    monkeypatch.setenv("BACKEND_SISTEMA", "legacy")
    monkeypatch.setenv("LEGACY_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("LEGACY_CLIENT_ID", "agente")
    monkeypatch.setenv("LEGACY_CLIENT_SECRET", "x")
    monkeypatch.setenv("LEGACY_REINTENTOS", "2")
    agente, grafo = armar_agente(monkeypatch, tmp_path, [D("liberar_reintegro", {"id_ticket": "T-1003", "comentario": "Reintegro pedido"})])
    agente.iniciar(grafo, "caido2", USUARIO_101, "Liberá mi ticket T-1003")
    agente.retomar(grafo, "caido2", "aprobar", "EMP-900")
    v = grafo.get_state(agente.configuracion("caido2")).values
    assert v["estado_final"] == "sistema_caido" and "no recibí confirmación" in v["respuesta_final"]
    assert "liberado" not in v["respuesta_final"]


# ============================ 5) EL AGENTE CON EL LEGACY (contrato del MCP sin cambios) ============================
def test_el_agente_recibe_datos_limpios_a_traves_del_servidor_mcp(legacy_en_hilo, monkeypatch, tmp_path):
    agente, grafo = armar_agente(monkeypatch, tmp_path, [D("consultar_tickets", {}), D("responder", respuesta="Tenés 4 tickets cargados.")])
    agente.iniciar(grafo, "e2e1", USUARIO_101, "¿Qué tickets tengo?")
    resultado = [m for m in grafo.get_state(agente.configuracion("e2e1")).values["mensajes"] if m["rol"] == "herramienta"][0]["contenido"]
    assert "Librería El Papel S.A." in resultado and '"estado": "validado"' in resultado and '"fecha": "2026-10-14"' in resultado
    assert "Val." not in resultado and "$ 18.500,00" not in resultado, "el agente no debe ver los datos sucios del legacy"


def test_la_accion_aprobada_se_ejecuta_en_el_legacy_con_un_token_de_escritura(legacy_en_hilo, monkeypatch, tmp_path):
    agente, grafo = armar_agente(monkeypatch, tmp_path, [D("liberar_reintegro", {"id_ticket": "T-1003", "comentario": "Reintegro pedido"}),
                                                          D("responder", respuesta="Listo, el reintegro fue liberado.")])
    agente.iniciar(grafo, "e2e2", USUARIO_101, "Liberá mi ticket T-1003")
    assert sistema_cliente.conectar().execute("SELECT estado FROM tickets WHERE id_ticket='T-1003'").fetchone()["estado"] == "pendiente_revision"
    agente.retomar(grafo, "e2e2", "aprobar", "EMP-900")
    fila = sistema_cliente.conectar().execute("SELECT * FROM auditoria").fetchone()
    assert fila["aprobado_por"] == "EMP-900" and fila["solicitado_por"] == "EMP-101"


# ============================ 6) CANAL DE MENSAJERÍA (WhatsApp Business) ============================
def test_formato_de_whatsapp_se_extrae_el_mensaje_de_texto():
    m = canal_whatsapp.extraer_mensajes(evento(texto="Hola", id_="wamid.X1", telefono="5492267000101"))
    assert len(m) == 1 and m[0]["event_id"] == "wamid.X1" and m[0]["telefono"] == "5492267000101" and m[0]["texto"] == "Hola"


def test_el_envio_usa_el_formato_de_la_api_de_whatsapp(monkeypatch):
    capturado = {}

    def handler(request):
        capturado.update(url=str(request.url), auth=request.headers["Authorization"], cuerpo=json.loads(request.content))
        return httpx.Response(200, json={"messages": [{"id": "wamid.OK"}]})
    monkeypatch.setenv("WHATSAPP_API_URL", "http://wa.local")
    monkeypatch.setenv("WHATSAPP_TOKEN", "token-de-prueba")
    canal_whatsapp.enviar_texto("5492267000102", "Hola", http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert capturado["url"].endswith("/v20.0/100000000000001/messages") and capturado["auth"] == "Bearer token-de-prueba"
    assert capturado["cuerpo"]["messaging_product"] == "whatsapp" and capturado["cuerpo"]["to"] == "5492267000102"
    assert capturado["cuerpo"]["type"] == "text" and capturado["cuerpo"]["text"]["body"] == "Hola"


def test_un_telefono_desconocido_recibe_un_aviso_y_no_llega_al_agente():
    enviados = []
    canal_whatsapp.manejar_evento({"event_id": "x", "telefono": "5490000000000", "texto": "hola"},
                                  agente_fn=lambda *a: pytest.fail("no debería llamar al agente"), enviar_fn=lambda t, x: enviados.append((t, x)))
    assert enviados and "No reconozco este número" in enviados[0][1]


def test_un_error_interno_no_deja_al_usuario_sin_respuesta_ni_le_muestra_detalles():
    enviados = []

    def agente_roto(*a):
        raise RuntimeError("contraseña de la base: 1234")
    canal_whatsapp.manejar_evento({"event_id": "x", "telefono": "5492267000102", "texto": "hola"},
                                  agente_fn=agente_roto, enviar_fn=lambda t, x: enviados.append((t, x)))
    assert "problema interno" in enviados[0][1] and "contraseña" not in enviados[0][1]


def test_mensaje_de_whatsapp_entra_por_el_webhook_pasa_por_el_agente_y_produce_respuesta(legacy_en_hilo, monkeypatch, tmp_path):
    agente, grafo = armar_agente(monkeypatch, tmp_path, [D("consultar_caja", {"area": "Sec. de Obras Públicas"}),
                                                          D("responder", respuesta="El valor máximo por pago de tu caja es $100.000.")])
    enviados = []
    procesador = lambda e: canal_whatsapp.manejar_evento(
        e, agente_fn=lambda id_, tel, txt: canal_whatsapp.responder_con_agente(id_, tel, txt, grafo=grafo),
        enviar_fn=lambda tel, texto: enviados.append((tel, texto)))
    app, http = crear_webhook(tmp_path, procesador=procesador)
    r = post(http, evento(texto="¿Cuál es el valor máximo por pago de mi caja?", id_="wamid.E2E", telefono="5492267000102"))
    assert r.status_code == 200
    app.state.cola.esperar()
    assert enviados == [("5492267000102", "El valor máximo por pago de tu caja es $100.000.")]
    assert post(http, evento(id_="wamid.E2E", telefono="5492267000102")).json()["duplicados"] == 1       # el reenvío no responde dos veces


def test_si_el_agente_se_pausa_el_canal_avisa_que_queda_pendiente_de_aprobacion(legacy_en_hilo, monkeypatch, tmp_path):
    agente, grafo = armar_agente(monkeypatch, tmp_path, [D("liberar_reintegro", {"id_ticket": "T-1004", "comentario": "Reintegro pedido"})])
    respuesta = canal_whatsapp.responder_con_agente("EMP-102", "5492267000102", "Liberá mi ticket T-1004", grafo=grafo)
    assert "pendiente de la aprobación" in respuesta and "no se ejecutó nada" in respuesta
    segunda = canal_whatsapp.responder_con_agente("EMP-102", "5492267000102", "¿ya salió?", grafo=grafo)
    assert "pedido pendiente" in segunda

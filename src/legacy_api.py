"""
Sistema LEGACY simulado (PE5): una API que se comporta como el sistema contable viejo de un municipio.

Rasgos "de sistema viejo" a propósito (el adaptador los tiene que limpiar):
  - campos en MAYÚSCULAS con nombres propios (NRO_TICKET, LEGAJO, IMPORTE...);
  - fechas en dos formatos (14/10/2026 y 2026-10-14);
  - importes como texto ("18.500,00", "$ 8.700,00", "230000");
  - mayúsculas y espacios inconsistentes, nulos, códigos de estado raros ("PEND. REV.").

Seguridad: OAuth2 (flujo de credenciales de cliente) con scopes lectura / escritura / administracion.
La aplicación del agente NO tiene el scope "administracion" (se le niega a propósito).
Límite de uso: por defecto 60 pedidos por minuto y por token (responde 429 con Retry-After).

Uso:  python src/legacy_api.py        (levanta el servidor en http://127.0.0.1:8001)
"""
import os                                       # variables de entorno (credenciales)
import secrets                                  # para generar tokens al azar y comparar secretos de forma segura
import threading
import time
from datetime import datetime
from typing import Optional

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from dotenv import load_dotenv                  # lee el archivo .env (secretos), igual que el resto del proyecto
import sistema_cliente as almacen                # la base SQLite de la PE4 es el "almacén de datos" del legacy
load_dotenv()

SCOPES_DEL_SISTEMA = {"lectura", "escritura", "administracion"}   # todos los permisos que existen en el sistema


def requerido(nombre: str) -> str:
    """Lee un secreto del entorno; si falta, se detiene con un mensaje claro (los secretos no van escritos en el código)."""
    valor = os.getenv(nombre)
    if not valor:
        raise RuntimeError(f"Falta la variable {nombre} en el archivo .env")
    return valor


# ---------------------------------------------------------------------------
# 1) CÓMO "ENSUCIA" LOS DATOS EL LEGACY (determinístico: el mismo ticket siempre sale igual de sucio)
# ---------------------------------------------------------------------------
def _formato_es(numero: float, decimales: int = 2) -> str:
    """18500 -> '18.500,00' (punto de miles y coma decimal)."""
    texto = f"{numero:,.{decimales}f}"
    return texto.replace(",", "X").replace(".", ",").replace("X", ".")


ESTADOS_LEGACY = {                               # cada estado tiene varias formas de escribirse en el sistema viejo
    "validado": ["VALIDADO", "validado ", "Val."],
    "pendiente_revision": ["PEND. REV.", "pend.rev.", "Pendiente Revision"],
    "reintegrado": ["REINTEGRADO", "Reint.", "reintegrado"],
    "rechazado": ["RECHAZADO", "rechazado", "Rech."],
}


def ticket_sucio(t: dict) -> dict:
    n = int(t["id_ticket"][2:])                  # el número del ticket decide el "estilo" de suciedad
    fecha = datetime.strptime(t["fecha"], "%Y-%m-%d")
    comercio = t["comercio"]
    return {
        "NRO_TICKET": t["id_ticket"] if n % 2 == 0 else t["id_ticket"].lower() + " ",           # minúsculas y espacio sobrante
        "LEGAJO": t["id_empleado"] if n % 2 == 0 else t["id_empleado"].lower(),
        "AREA": t["area"],
        "FECHA_COMP": fecha.strftime("%d/%m/%Y") if n % 2 == 0 else t["fecha"],                  # dos formatos de fecha
        "COMERCIO": [comercio.upper(), "  " + comercio.lower() + " ", comercio][n % 3],           # mayúsculas inconsistentes
        "IMPORTE": [_formato_es(t["monto"]), "$ " + _formato_es(t["monto"]), str(int(t["monto"])), t["monto"]][n % 4],  # texto o número
        "RUBRO": [t["categoria"].upper(), t["categoria"].capitalize(), None][n % 3],            # a veces nulo
        "ESTADO": ESTADOS_LEGACY[t["estado"]][n % 3],
        "OBS": [t["observacion"] or None, t["observacion"] or "N/A", t["observacion"] or ""][n % 3],
    }


def caja_sucia(c: dict) -> dict:
    return {"AREA": c["area"], "FONDO": _formato_es(c["fondo"]), "VALOR_MAX": str(c["valor_maximo"]),
            "RESPONSABLE": c["responsable"].upper(), "SALDO": _formato_es(c["saldo_disponible"])}


def usuario_sucio(u: dict) -> dict:
    perfil = {"empleado": "EMPLEADO", "tesoreria": "Tesorería "}[u["rol"]]
    return {"LEGAJO": u["id_empleado"], "NOMBRE": u["nombre"].upper(), "PERFIL": perfil, "AREA": u["area"]}


# ---------------------------------------------------------------------------
# 2) LA APLICACIÓN
# ---------------------------------------------------------------------------
def crear_app(client_id: str = None, client_secret: str = None, scopes_concedibles=("lectura", "escritura"),
              duracion_token: int = 300, limite_por_minuto: int = None, reloj=time.time) -> FastAPI:
    """
    Arma el servidor. 'scopes_concedibles' son los permisos que ESTE cliente (el agente) puede pedir.
    'administracion' existe en el sistema pero no se le concede: pedirlo da error invalid_scope.
    """
    client_id = client_id or requerido("LEGACY_CLIENT_ID")
    client_secret = client_secret or requerido("LEGACY_CLIENT_SECRET")
    limite = limite_por_minuto or int(os.getenv("LEGACY_LIMITE_POR_MINUTO", "60"))
    app = FastAPI(title="Sistema contable legacy (simulado)")
    tokens: dict = {}                            # token -> {"scopes": {...}, "vence": segundos}
    pedidos: dict = {}                           # token -> instantes de sus últimos pedidos (para el límite de uso)
    idempotencia: dict = {}                      # Idempotency-Key -> respuesta ya entregada
    candado = threading.Lock()

    # ----- OAuth2: endpoint /token (flujo de credenciales de cliente) -----
    @app.post("/token")
    def token(grant_type: str = Form(...), client_id: str = Form(...), client_secret: str = Form(...), scope: str = Form("lectura")):
        # Siempre se comparan los secretos con compare_digest (evita ataques por tiempo de respuesta).
        if not (secrets.compare_digest(client_id, app.state.client_id) and secrets.compare_digest(client_secret, app.state.client_secret)):
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        if grant_type != "client_credentials":
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
        pedidos_scope = set(scope.split())
        if not pedidos_scope or not pedidos_scope <= set(scopes_concedibles):
            return JSONResponse({"error": "invalid_scope", "scopes_permitidos": sorted(scopes_concedibles)}, status_code=400)
        valor = secrets.token_urlsafe(32)
        with candado:
            tokens[valor] = {"scopes": pedidos_scope, "vence": reloj() + duracion_token}
        return {"access_token": valor, "token_type": "Bearer", "expires_in": duracion_token, "scope": " ".join(sorted(pedidos_scope))}

    app.state.client_id, app.state.client_secret = client_id, client_secret

    # ----- Dependencia que exige un token con un scope determinado -----
    def exigir(scope_requerido: str):
        def verificar(authorization: Optional[str] = Header(None)):
            if not authorization or not authorization.lower().startswith("bearer "):
                raise HTTPException(401, detail="token requerido", headers={"WWW-Authenticate": "Bearer"})
            valor = authorization.split(" ", 1)[1].strip()
            with candado:
                info = tokens.get(valor)
                if info is None or info["vence"] <= reloj():
                    raise HTTPException(401, detail="token inválido o vencido", headers={"WWW-Authenticate": "Bearer"})
                if scope_requerido not in info["scopes"]:
                    raise HTTPException(403, detail={"error": "insufficient_scope", "scope_requerido": scope_requerido})
                ahora = reloj()                                          # límite de uso por token (ventana de 60 segundos)
                recientes = [t for t in pedidos.get(valor, []) if ahora - t < 60]
                if len(recientes) >= limite:
                    espera = max(1, int(60 - (ahora - recientes[0])))
                    raise HTTPException(429, detail="límite de uso excedido", headers={"Retry-After": str(espera)})
                recientes.append(ahora)
                pedidos[valor] = recientes
            return valor
        return verificar

    # ----- Endpoints (la "tabla de integración" del PDF) -----
    @app.get("/health")
    def salud():
        return {"estado": "ok"}

    @app.get("/api/v1/cajas", dependencies=[Depends(exigir("lectura"))])
    def cajas(area: str = Query(...)):
        con = almacen.conectar()
        try:
            fila = con.execute("SELECT * FROM cajas WHERE area = ?", (area,)).fetchone()
        finally:
            con.close()
        return {"COD": "OK", "DATA": caja_sucia(dict(fila))} if fila else {"COD": "ERR", "ERROR": "AREA_INEXISTENTE", "MENSAJE": f"Área '{area}' sin caja chica"}

    @app.get("/api/v1/tickets", dependencies=[Depends(exigir("lectura"))])
    def tickets(legajo: Optional[str] = None, nro_ticket: Optional[str] = None, estado: Optional[str] = None):
        consulta, parametros = "SELECT * FROM tickets WHERE 1=1", []
        for columna, valor in (("id_empleado", legajo), ("id_ticket", nro_ticket), ("estado", estado)):
            if valor:
                consulta += f" AND {columna} = ?"
                parametros.append(valor)
        con = almacen.conectar()
        try:
            filas = con.execute(consulta + " ORDER BY id_ticket LIMIT 50", parametros).fetchall()
        finally:
            con.close()
        return {"COD": "OK", "TOTAL": len(filas), "DATA": [ticket_sucio(dict(f)) for f in filas]}

    @app.get("/api/v1/usuarios/{legajo}", dependencies=[Depends(exigir("lectura"))])
    def usuario(legajo: str):
        con = almacen.conectar()
        try:
            fila = con.execute("SELECT * FROM usuarios WHERE id_empleado = ?", (legajo,)).fetchone()
        finally:
            con.close()
        return {"COD": "OK", "DATA": usuario_sucio(dict(fila))} if fila else {"COD": "ERR", "ERROR": "USUARIO_DESCONOCIDO", "MENSAJE": f"Legajo {legajo} inexistente"}

    @app.post("/api/v1/reintegros", dependencies=[Depends(exigir("escritura"))])
    async def reintegros(request: Request, idempotency_key: Optional[str] = Header(None)):
        if idempotency_key and idempotency_key in idempotencia:          # mismo pedido repetido: se devuelve lo que ya se contestó
            return idempotencia[idempotency_key]
        cuerpo = await request.json()
        resultado = almacen.liberar_reintegro(cuerpo.get("NRO_TICKET", ""), cuerpo.get("COMENTARIO", ""),
                                              cuerpo.get("APROBADO_POR", ""), cuerpo.get("SOLICITANTE", ""))
        if resultado.get("ok"):
            respuesta = {"COD": "OK", "NRO_TICKET": resultado["id_ticket"], "IMPORTE": _formato_es(resultado["monto_reintegrado"]),
                         "COMERCIO": resultado["comercio"].upper(), "APROBADO_POR": resultado["aprobado_por"], "ESTADO": "REINTEGRADO"}
        else:
            respuesta = {"COD": "ERR", "ERROR": resultado["error"], "MENSAJE": resultado["mensaje"]}
        if idempotency_key:
            idempotencia[idempotency_key] = respuesta
        return respuesta

    @app.delete("/api/v1/tickets/{nro_ticket}", dependencies=[Depends(exigir("administracion"))])
    def borrar_ticket(nro_ticket: str):
        return {"COD": "OK", "MENSAJE": "El agente nunca llega acá: su aplicación no tiene el scope 'administracion'."}

    return app


if __name__ == "__main__":
    import uvicorn
    if not almacen.ruta_db().exists():
        almacen.crear_db()
    uvicorn.run(crear_app(), host="127.0.0.1", port=int(os.getenv("LEGACY_PUERTO", "8001")))

"""
Adaptador del sistema legacy (PE5).

Hace tres cosas:
  1) LIMPIA los datos sucios del legacy y los convierte en modelos Pydantic (fechas, montos, mayúsculas, nulos, estados...).
  2) HABLA con el legacy: pide tokens OAuth2 con el scope mínimo, reintenta con tope si el sistema no responde.
  3) EXPONE las mismas funciones que el sistema simulado de la PE4, así el servidor MCP las usa SIN cambiar su contrato.

Los permisos por USUARIO (un empleado solo ve sus tickets, el saldo es de Tesorería) se aplican acá: el legacy solo conoce
los permisos de la APLICACIÓN (scopes), no los de cada persona.
"""
import os
import re
import time
import unicodedata
from datetime import date, datetime
from enum import Enum
from typing import Optional

import httpx                                      # cliente HTTP
from pydantic import BaseModel, Field, ValidationError


# ---------------------------------------------------------------------------
# 1) ERRORES PROPIOS (cada uno tiene un código claro para el agente y el usuario)
# ---------------------------------------------------------------------------
class ErrorLegacy(Exception):
    codigo = "ERROR_LEGACY"


class SistemaNoDisponible(ErrorLegacy):
    codigo = "SISTEMA_NO_DISPONIBLE"

    def __init__(self, intentos: int, detalle: str = ""):
        super().__init__(f"El sistema contable no responde (se probó {intentos} vez/veces). {detalle}".strip())
        self.intentos = intentos


class PermisoInsuficiente(ErrorLegacy):
    codigo = "PERMISO_INSUFICIENTE"


class AutenticacionFallida(ErrorLegacy):
    codigo = "AUTENTICACION_FALLIDA"


class LimiteExcedido(ErrorLegacy):
    codigo = "LIMITE_DE_USO"


# ---------------------------------------------------------------------------
# 2) MODELOS LIMPIOS (el contrato de datos que ve el resto del sistema)
# ---------------------------------------------------------------------------
class Estado(str, Enum):
    VALIDADO = "validado"
    PENDIENTE_REVISION = "pendiente_revision"
    REINTEGRADO = "reintegrado"
    RECHAZADO = "rechazado"


class Rol(str, Enum):
    EMPLEADO = "empleado"
    TESORERIA = "tesoreria"


class TicketLimpio(BaseModel):
    id_ticket: str = Field(pattern=r"^T-\d{4}$")
    id_empleado: str = Field(pattern=r"^EMP-\d{3}$")
    area: str = Field(min_length=3)
    fecha: Optional[date] = None
    comercio: str = Field(min_length=2)
    monto: float = Field(gt=0, le=10_000_000)
    categoria: Optional[str] = None
    estado: Estado
    observacion: Optional[str] = None


class CajaLimpia(BaseModel):
    area: str = Field(min_length=3)
    fondo_asignado: float = Field(gt=0)
    valor_maximo_por_pago: float = Field(gt=0)
    responsable: Optional[str] = None
    saldo_disponible: Optional[float] = Field(default=None, ge=0)


class UsuarioLimpio(BaseModel):
    id_empleado: str = Field(pattern=r"^EMP-\d{3}$")
    nombre: Optional[str] = None
    rol: Rol
    area: Optional[str] = None


# ---------------------------------------------------------------------------
# 3) FUNCIONES DE LIMPIEZA (una por tipo de suciedad; cada una tiene su test)
# ---------------------------------------------------------------------------
NULOS = {"", "n/a", "na", "-", "null", "none", "s/d", "sin dato"}      # formas de escribir "no hay dato"
FORMATOS_FECHA = ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%y")      # los que usa el legacy
MINUSCULAS_NOMBRE = {"de", "del", "y", "e"}


def sin_acentos(texto: str) -> str:
    return unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("ascii")


def normalizar_texto(valor) -> Optional[str]:
    """SUCIEDAD: nulos escritos de mil formas ('', 'N/A', '-') y espacios sobrantes."""
    if valor is None:
        return None
    texto = re.sub(r"\s+", " ", str(valor)).strip()
    return None if texto.lower() in NULOS else texto


def parsear_fecha(valor) -> Optional[date]:
    """SUCIEDAD: fechas en distintos formatos (14/10/2026, 2026-10-14, 14-10-2026, 14/10/26)."""
    texto = normalizar_texto(valor)
    if texto is None:
        return None
    for formato in FORMATOS_FECHA:
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    raise ValueError(f"fecha no reconocida: {valor!r}")


def parsear_monto(valor) -> Optional[float]:
    """SUCIEDAD: importes como texto ('1.234,50', '$ 8.700,00', '230000') o como número."""
    if valor is None:
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    texto = str(valor).replace("$", "").replace(" ", "").strip()
    if texto == "":
        return None
    if "," in texto and "." in texto:                  # formato español: punto de miles y coma decimal
        texto = texto.replace(".", "").replace(",", ".")
    elif "," in texto:                                 # solo coma: es el decimal
        texto = texto.replace(",", ".")
    elif "." in texto:
        partes = texto.split(".")
        if len(partes) > 2 or len(partes[-1]) == 3:    # '18.500' o '1.234.567': el punto es de miles
            texto = texto.replace(".", "")
    return float(texto)                                # si no es un número, lanza ValueError


def normalizar_nombre(valor) -> Optional[str]:
    """SUCIEDAD: mayúsculas inconsistentes ('LIBRERÍA EL PAPEL S.A.' / 'librería el papel s.a.' -> 'Librería El Papel S.A.')."""
    texto = normalizar_texto(valor)
    if texto is None:
        return None
    resultado = []
    for i, palabra in enumerate(texto.lower().split(" ")):
        if re.fullmatch(r"(s\.?a\.?|s\.?r\.?l\.?|s\.?a\.?s\.?)", palabra):      # siglas societarias en mayúscula
            resultado.append(palabra.upper())
        elif palabra in MINUSCULAS_NOMBRE and i > 0:
            resultado.append(palabra)
        else:
            resultado.append(palabra[:1].upper() + palabra[1:])
    return " ".join(resultado)


MAPA_ESTADOS = {                                      # códigos viejos -> estado limpio
    "validado": Estado.VALIDADO, "val": Estado.VALIDADO,
    "pendrev": Estado.PENDIENTE_REVISION, "pendienterevision": Estado.PENDIENTE_REVISION, "pr": Estado.PENDIENTE_REVISION,
    "reintegrado": Estado.REINTEGRADO, "reint": Estado.REINTEGRADO,
    "rechazado": Estado.RECHAZADO, "rech": Estado.RECHAZADO,
}


def normalizar_estado(valor) -> Estado:
    """SUCIEDAD: códigos de estado raros ('PEND. REV.', 'Val.', 'Reint.')."""
    clave = re.sub(r"[^a-z]", "", sin_acentos(str(valor or "")).lower())
    if clave not in MAPA_ESTADOS:
        raise ValueError(f"estado desconocido: {valor!r}")
    return MAPA_ESTADOS[clave]


def normalizar_categoria(valor) -> Optional[str]:
    """SUCIEDAD: rubros en mayúsculas, capitalizados o nulos."""
    texto = normalizar_texto(valor)
    return None if texto is None else sin_acentos(texto).lower().replace(" ", "_")


def normalizar_id(valor, patron: str) -> str:
    """SUCIEDAD: identificadores con minúsculas y espacios ('t-1004 ', 'emp-102')."""
    texto = (normalizar_texto(valor) or "").upper()
    if not re.fullmatch(patron, texto):
        raise ValueError(f"identificador inválido: {valor!r}")
    return texto


def normalizar_rol(valor) -> Rol:
    clave = sin_acentos(normalizar_texto(valor) or "").lower()
    if clave not in ("empleado", "tesoreria"):
        raise ValueError(f"perfil desconocido: {valor!r}")
    return Rol(clave)


# --- conversión de una fila cruda completa a un modelo limpio -------------------------------------
def limpiar_ticket(crudo: dict) -> TicketLimpio:
    return TicketLimpio(
        id_ticket=normalizar_id(crudo.get("NRO_TICKET"), r"T-\d{4}"),
        id_empleado=normalizar_id(crudo.get("LEGAJO"), r"EMP-\d{3}"),
        area=normalizar_texto(crudo.get("AREA")) or "",
        fecha=parsear_fecha(crudo.get("FECHA_COMP")),
        comercio=normalizar_nombre(crudo.get("COMERCIO")) or "",
        monto=parsear_monto(crudo.get("IMPORTE")),
        categoria=normalizar_categoria(crudo.get("RUBRO")),
        estado=normalizar_estado(crudo.get("ESTADO")),
        observacion=normalizar_texto(crudo.get("OBS")),
    )


def limpiar_caja(crudo: dict) -> CajaLimpia:
    return CajaLimpia(area=normalizar_texto(crudo.get("AREA")) or "", fondo_asignado=parsear_monto(crudo.get("FONDO")),
                      valor_maximo_por_pago=parsear_monto(crudo.get("VALOR_MAX")), responsable=normalizar_nombre(crudo.get("RESPONSABLE")),
                      saldo_disponible=parsear_monto(crudo.get("SALDO")))


def limpiar_usuario(crudo: dict) -> UsuarioLimpio:
    return UsuarioLimpio(id_empleado=normalizar_id(crudo.get("LEGAJO"), r"EMP-\d{3}"), nombre=normalizar_nombre(crudo.get("NOMBRE")),
                         rol=normalizar_rol(crudo.get("PERFIL")), area=normalizar_texto(crudo.get("AREA")))


def limpiar_tickets(filas: list):
    """Limpia una lista. Una fila que no se puede arreglar NO rompe todo: se descarta y se informa el motivo."""
    limpios, descartados = [], []
    for fila in filas:
        try:
            limpios.append(limpiar_ticket(fila))
        except (ValueError, ValidationError, TypeError) as e:
            descartados.append({"nro_ticket": fila.get("NRO_TICKET"), "motivo": str(e).splitlines()[0][:150]})
    return limpios, descartados


# ---------------------------------------------------------------------------
# 4) CLIENTE DEL LEGACY: OAuth2 con scope mínimo + reintentos con tope
# ---------------------------------------------------------------------------
class ClienteLegacy:
    def __init__(self, base_url: str, client_id: str, client_secret: str, http: httpx.Client = None,
                 reintentos: int = 3, espera_base: float = 0.3, timeout: float = 5.0, dormir=time.sleep, reloj=time.time):
        self.http = http or httpx.Client(base_url=base_url, timeout=timeout)
        self.client_id, self.client_secret = client_id, client_secret
        self.reintentos, self.espera_base, self.dormir, self.reloj = reintentos, espera_base, dormir, reloj
        self._tokens: dict = {}                          # scope -> (token, instante en que vence)
        self.intentos_totales = 0                        # (para los tests)

    @classmethod
    def desde_entorno(cls):
        def requerido(nombre):
            valor = os.getenv(nombre)
            if not valor:
                raise RuntimeError(f"Falta la variable {nombre} en el archivo .env")
            return valor
        return cls(os.getenv("LEGACY_URL", "http://127.0.0.1:8001"), requerido("LEGACY_CLIENT_ID"), requerido("LEGACY_CLIENT_SECRET"),
                   reintentos=int(os.getenv("LEGACY_REINTENTOS", "3")), timeout=float(os.getenv("LEGACY_TIMEOUT", "5")))

    # ----- token por scope: cada herramienta pide SOLO el permiso que necesita -----
    def _token(self, scope: str) -> str:
        guardado = self._tokens.get(scope)
        if guardado and guardado[1] > self.reloj():
            return guardado[0]
        r = self.http.post("/token", data={"grant_type": "client_credentials", "client_id": self.client_id,
                                           "client_secret": self.client_secret, "scope": scope})
        if r.status_code == 401:
            raise AutenticacionFallida("El sistema rechazó las credenciales de la aplicación.")
        if r.status_code == 400:
            raise PermisoInsuficiente(f"El sistema no concede el scope '{scope}' a esta aplicación.")
        r.raise_for_status()
        datos = r.json()
        self._tokens[scope] = (datos["access_token"], self.reloj() + datos["expires_in"] - 10)   # 10 s de margen
        return datos["access_token"]

    def _pedir(self, metodo: str, ruta: str, scope: str, reintentar_en_5xx: bool = True, **kwargs) -> httpx.Response:
        """Hace el pedido con el token del scope indicado. Reintenta con tope si el sistema no responde."""
        ultimo_error = ""
        encabezados_extra = kwargs.pop("headers", {})                   # (se sacan ANTES del bucle: valen para todos los intentos)
        for intento in range(1, self.reintentos + 1):
            self.intentos_totales += 1
            try:
                token = self._token(scope)
                headers = {"Authorization": f"Bearer {token}", **encabezados_extra}
                r = self.http.request(metodo, ruta, headers=headers, **kwargs)
            except httpx.TransportError as e:                           # sin conexión, tiempo agotado, conexión cortada...
                ultimo_error = type(e).__name__
                r = None
            if r is not None:
                if r.status_code == 401:                                 # token vencido: se descarta y se vuelve a pedir
                    self._tokens.pop(scope, None)
                    ultimo_error = "401"
                elif r.status_code == 403:
                    raise PermisoInsuficiente(f"El token con scope '{scope}' no alcanza para {metodo} {ruta}.")
                elif r.status_code == 429:
                    ultimo_error = "429"
                    if intento == self.reintentos:
                        raise LimiteExcedido("Se excedió el límite de uso del sistema contable.")
                elif r.status_code in (502, 503, 504) and reintentar_en_5xx:
                    ultimo_error = str(r.status_code)
                else:
                    return r
            if intento < self.reintentos:
                self.dormir(self.espera_base * 2 ** (intento - 1))       # espera 0,3 s, 0,6 s, 1,2 s...
        raise SistemaNoDisponible(self.reintentos, f"Último error: {ultimo_error}.")

    # ----- operaciones -----
    def caja(self, area: str) -> Optional[dict]:
        j = self._pedir("GET", "/api/v1/cajas", "lectura", params={"area": area}).json()
        return j["DATA"] if j.get("COD") == "OK" else None

    def tickets(self, legajo=None, nro_ticket=None, estado=None) -> list:
        params = {k: v for k, v in (("legajo", legajo), ("nro_ticket", nro_ticket), ("estado", estado)) if v}
        return self._pedir("GET", "/api/v1/tickets", "lectura", params=params).json().get("DATA", [])

    def usuario(self, legajo: str) -> Optional[dict]:
        j = self._pedir("GET", f"/api/v1/usuarios/{legajo}", "lectura").json()
        return j["DATA"] if j.get("COD") == "OK" else None

    def reintegro(self, nro_ticket: str, comentario: str, aprobado_por: str, solicitante: str) -> dict:
        """ESCRITURA: usa un token con scope 'escritura' y una Idempotency-Key (un reintento nunca ejecuta dos veces)."""
        return self._pedir("POST", "/api/v1/reintegros", "escritura",
                           json={"NRO_TICKET": nro_ticket, "COMENTARIO": comentario, "APROBADO_POR": aprobado_por, "SOLICITANTE": solicitante},
                           headers={"Idempotency-Key": f"reintegro-{nro_ticket}-{aprobado_por}"}).json()


_cliente_defecto: Optional[ClienteLegacy] = None


def cliente_defecto() -> ClienteLegacy:
    global _cliente_defecto
    if _cliente_defecto is None:
        _cliente_defecto = ClienteLegacy.desde_entorno()
    return _cliente_defecto


# ---------------------------------------------------------------------------
# 5) FUNCIONES CON EL MISMO CONTRATO QUE EL SISTEMA SIMULADO DE LA PE4 (el servidor MCP las usa tal cual)
# ---------------------------------------------------------------------------
def _error(codigo: str, mensaje: str, **extra) -> dict:
    return {"ok": False, "error": codigo, "mensaje": mensaje, **extra}


def _ejecutar(operacion, cliente):
    """Corre la operación y traduce los errores de integración a respuestas claras (nunca una excepción al agente)."""
    try:
        return operacion(cliente or cliente_defecto())
    except SistemaNoDisponible as e:
        return _error(e.codigo, str(e) + " No se pudo completar la acción.", intentos=e.intentos)
    except ErrorLegacy as e:
        return _error(e.codigo, str(e))
    except (ValueError, ValidationError) as e:
        return _error("DATO_INVALIDO", f"El sistema devolvió un dato que no se pudo interpretar: {str(e).splitlines()[0][:150]}")


def _identidad(cliente, solicitante_id: str, solicitante_rol: str):
    """El rol que declara quien consulta tiene que coincidir con el registrado en el sistema."""
    crudo = cliente.usuario(solicitante_id)
    if crudo is None:
        return None, _error("USUARIO_DESCONOCIDO", f"El usuario {solicitante_id} no existe en el sistema.")
    if limpiar_usuario(crudo).rol.value != solicitante_rol:
        return None, _error("IDENTIDAD_INCONSISTENTE", "El rol declarado no coincide con el registrado para ese usuario.")
    return limpiar_usuario(crudo), None


def consultar_caja(area: str, solicitante_id: str, solicitante_rol: str, cliente: ClienteLegacy = None) -> dict:
    def operacion(c):
        _, err = _identidad(c, solicitante_id, solicitante_rol)
        if err:
            return err
        crudo = c.caja(area)
        if crudo is None:
            return _error("AREA_INEXISTENTE", f"No existe una caja chica para el área '{area}'.")
        caja = limpiar_caja(crudo)
        datos = {"area": caja.area, "fondo_asignado": int(caja.fondo_asignado), "valor_maximo_por_pago": int(caja.valor_maximo_por_pago),
                 "responsable": caja.responsable}
        if solicitante_rol == "tesoreria":                  # dato restringido: el legacy lo entrega a cualquiera, acá se filtra
            datos["saldo_disponible"] = int(caja.saldo_disponible or 0)
        return {"ok": True, "caja": datos}
    return _ejecutar(operacion, cliente)


def consultar_tickets(solicitante_id: str, solicitante_rol: str, id_empleado: str = None, id_ticket: str = None,
                      estado: str = None, cliente: ClienteLegacy = None) -> dict:
    def operacion(c):
        _, err = _identidad(c, solicitante_id, solicitante_rol)
        if err:
            return err
        duenio = id_empleado
        if solicitante_rol == "empleado":
            if id_empleado and id_empleado != solicitante_id:
                return _error("NO_AUTORIZADO", "Un empleado solo puede consultar sus propios tickets.")
            duenio = solicitante_id                         # se fuerza el filtro por dueño
        limpios, descartados = limpiar_tickets(c.tickets(legajo=duenio, nro_ticket=id_ticket, estado=estado))
        tickets = [{**t.model_dump(mode="json"), "estado": t.estado.value} for t in limpios]
        resultado = {"ok": True, "cantidad": len(tickets), "tickets": tickets}
        if descartados:
            resultado["descartados"] = descartados          # filas que no se pudieron interpretar (no rompen la consulta)
        return resultado
    return _ejecutar(operacion, cliente)


def liberar_reintegro(id_ticket: str, comentario: str, aprobado_por: str, solicitante_id: str, cliente: ClienteLegacy = None) -> dict:
    def operacion(c):
        aprobador = c.usuario(aprobado_por)
        if aprobador is None or limpiar_usuario(aprobador).rol != Rol.TESORERIA:
            return _error("APROBADOR_INVALIDO", "Quien aprueba debe ser un usuario de Tesorería registrado.")
        respuesta = c.reintegro(id_ticket, comentario, aprobado_por, solicitante_id)
        if respuesta.get("COD") != "OK":
            return _error(respuesta.get("ERROR", "ERROR_LEGACY"), respuesta.get("MENSAJE", "El sistema rechazó la operación."))
        return {"ok": True, "id_ticket": id_ticket, "monto_reintegrado": parsear_monto(respuesta.get("IMPORTE")),
                "comercio": normalizar_nombre(respuesta.get("COMERCIO")), "aprobado_por": aprobado_por, "estado_nuevo": "reintegrado"}
    return _ejecutar(operacion, cliente)

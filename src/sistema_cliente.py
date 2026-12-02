"""
Sistema del cliente SIMULADO (PE4): una base SQLite con datos ficticios de las cajas chicas.

Es el "sistema contable" al que se conecta el servidor MCP. En la PE5 este archivo se reemplaza por la integración con
el sistema legacy real; el servidor MCP (y por lo tanto el agente) no cambia.

Uso:  python src/sistema_cliente.py        (crea o recrea data/cajas_chicas.db con los datos de ejemplo)
"""

import os                                  # para leer la ruta de la base desde una variable de entorno
import sqlite3                             # base de datos incluida en Python (no hay que instalar nada)
from datetime import datetime              # para registrar la fecha y hora de cada acción
from pathlib import Path                   # rutas de archivos

RAIZ = Path(__file__).resolve().parent.parent
RUTA_DB_DEFECTO = RAIZ / "data" / "cajas_chicas.db"


def ruta_db() -> Path:
    """Ruta de la base. Se puede cambiar con la variable CAJAS_DB (los tests usan una base temporal)."""
    return Path(os.getenv("CAJAS_DB", str(RUTA_DB_DEFECTO)))


def conectar() -> sqlite3.Connection:
    conexion = sqlite3.connect(str(ruta_db()))
    conexion.row_factory = sqlite3.Row         # permite leer las filas como diccionarios
    return conexion


# ---------------------------------------------------------------------------
# DATOS FICTICIOS (los fondos y valores máximos salen del Decreto 77/26; los saldos son de fantasía)
# area: (fondo, valor máximo por pago, responsable, saldo disponible)
# ---------------------------------------------------------------------------
CAJAS = {
    "Contaduría": (200000, 150000, "Silvia Marcela Cherrutti", 142300),
    "Contrataciones": (250000, 200000, "Sergio Daniel Freije", 181500),
    "Del. Municipal R. 11": (200000, 150000, "Santiago José Santoro", 96800),
    "Dirección Hospital": (300000, 150000, "Carlos Tagliaferro", 120400),
    "Dirección de Museos y Escuela Bellas Artes": (200000, 150000, "Cecilia Salvarezza", 175000),
    "H. Concejo Deliberante": (200000, 100000, "Marcos Jovanovic", 138900),
    "Dir. de Cultura": (300000, 250000, "Paola Etcheverry", 211250),
    "Sec. de Deportes": (300000, 250000, "Emiliano San Martín", 64700),
    "Sec. de Desarrollo Social": (150000, 150000, "Graciela Mendez", 99900),
    "Sec. de Gobierno": (300000, 200000, "Silvia Mara Simiele", 257800),
    "Sec. de Legal, Tec. y Adm.": (250000, 150000, "Cristian Olivera", 203600),
    "Sec. de Obras Públicas": (150000, 100000, "Diana Markovic", 52300),
    "Sec. de Producción": (200000, 150000, "Antonela Lopez", 167450),
    "Sec. de Seguridad": (250000, 150000, "Zahira Bustamante", 138000),
    "Sec. Servicios Generales": (250000, 200000, "Martin Tortora", 87450),
}

# Usuarios del sistema (nombres de fantasía, como pide la PE1). Los de rol "tesoreria" pueden aprobar reintegros.
USUARIOS = [
    ("EMP-101", "Juan Pérez", "empleado", "Sec. Servicios Generales"),
    ("EMP-102", "Laura Gómez", "empleado", "Sec. de Obras Públicas"),
    ("EMP-900", "Carla Ríos", "tesoreria", "Contaduría"),
    ("EMP-901", "Pablo Sosa", "tesoreria", "Contaduría"),
]

# Tickets ya cargados: (id, empleado, área, fecha, comercio, monto, categoría, estado, observación)
TICKETS = [
    ("T-1001", "EMP-101", "Sec. Servicios Generales", "2026-10-14", "Librería El Papel S.A.", 18500, "papeleria", "validado", ""),
    ("T-1002", "EMP-101", "Sec. Servicios Generales", "2026-10-02", "Supermercado La Esquina S.R.L.", 24700, "limpieza", "validado", ""),
    ("T-1003", "EMP-101", "Sec. Servicios Generales", "2026-10-20", "Repuestos del Sur S.A.", 230000, "repuestos", "pendiente_revision",
     "Supera el valor máximo por pago del área ($200.000)"),
    ("T-1004", "EMP-102", "Sec. de Obras Públicas", "2026-10-09", "Ferretería Don Pedro", 12300, "repuestos", "validado", ""),
    ("T-1005", "EMP-102", "Sec. de Obras Públicas", "2026-10-15", "Papelera Central", 45900, "papeleria", "validado", ""),
    ("T-1006", "EMP-102", "Sec. de Obras Públicas", "2026-10-21", "Kiosco El Atajo S.R.L.", 8700, "comestibles", "pendiente_revision",
     "Comercio observado: requiere revisión humana"),
    ("T-1007", "EMP-101", "Sec. Servicios Generales", "2026-09-18", "Librería El Papel S.A.", 15200, "papeleria", "reintegrado", ""),
]


def crear_db(recrear: bool = True) -> Path:
    """Crea la base con las tablas y los datos de ejemplo. Si 'recrear' es True, borra la anterior."""
    ruta = ruta_db()
    ruta.parent.mkdir(parents=True, exist_ok=True)
    if recrear and ruta.exists():
        ruta.unlink()
    con = sqlite3.connect(str(ruta))
    con.executescript("""
        CREATE TABLE usuarios (id_empleado TEXT PRIMARY KEY, nombre TEXT, rol TEXT, area TEXT);
        CREATE TABLE cajas (area TEXT PRIMARY KEY, fondo INTEGER, valor_maximo INTEGER, responsable TEXT, saldo_disponible INTEGER);
        CREATE TABLE tickets (id_ticket TEXT PRIMARY KEY, id_empleado TEXT, area TEXT, fecha TEXT, comercio TEXT,
                              monto REAL, categoria TEXT, estado TEXT, observacion TEXT);
        CREATE TABLE auditoria (id INTEGER PRIMARY KEY AUTOINCREMENT, fecha_hora TEXT, accion TEXT, id_ticket TEXT,
                                solicitado_por TEXT, aprobado_por TEXT, detalle TEXT);
    """)
    con.executemany("INSERT INTO usuarios VALUES (?,?,?,?)", USUARIOS)
    con.executemany("INSERT INTO cajas VALUES (?,?,?,?,?)", [(a, *v) for a, v in CAJAS.items()])
    con.executemany("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)", TICKETS)
    con.commit()
    con.close()
    return ruta


# ---------------------------------------------------------------------------
# OPERACIONES (las expone el servidor MCP). Cada una devuelve un diccionario con "ok": True/False.
# ---------------------------------------------------------------------------
def _error(codigo: str, mensaje: str) -> dict:
    return {"ok": False, "error": codigo, "mensaje": mensaje}


def _usuario(con, id_empleado: str):
    return con.execute("SELECT * FROM usuarios WHERE id_empleado = ?", (id_empleado,)).fetchone()


def _verificar_identidad(con, solicitante_id: str, solicitante_rol: str):
    """El rol que declara quien consulta tiene que coincidir con el que figura en el sistema."""
    u = _usuario(con, solicitante_id)
    if u is None:
        return None, _error("USUARIO_DESCONOCIDO", f"El usuario {solicitante_id} no existe en el sistema.")
    if u["rol"] != solicitante_rol:
        return None, _error("IDENTIDAD_INCONSISTENTE", "El rol declarado no coincide con el registrado para ese usuario.")
    return u, None


def consultar_caja(area: str, solicitante_id: str, solicitante_rol: str) -> dict:
    """Fondo, valor máximo por pago y responsable de una caja chica. El saldo disponible solo lo ve Tesorería."""
    con = conectar()
    try:
        _, err = _verificar_identidad(con, solicitante_id, solicitante_rol)
        if err:
            return err
        c = con.execute("SELECT * FROM cajas WHERE area = ?", (area,)).fetchone()
        if c is None:
            return _error("AREA_INEXISTENTE", f"No existe una caja chica para el área '{area}'.")
        datos = {"area": c["area"], "fondo_asignado": c["fondo"], "valor_maximo_por_pago": c["valor_maximo"],
                 "responsable": c["responsable"]}
        if solicitante_rol == "tesoreria":                     # dato restringido (igual que en el RAG de la PE3)
            datos["saldo_disponible"] = c["saldo_disponible"]
        return {"ok": True, "caja": datos}
    finally:
        con.close()


def consultar_tickets(solicitante_id: str, solicitante_rol: str, id_empleado: str = None,
                      id_ticket: str = None, estado: str = None) -> dict:
    """Tickets del sistema contable. Un empleado solo puede ver los suyos; Tesorería ve todos."""
    con = conectar()
    try:
        _, err = _verificar_identidad(con, solicitante_id, solicitante_rol)
        if err:
            return err
        if solicitante_rol == "empleado":
            if id_empleado and id_empleado != solicitante_id:
                return _error("NO_AUTORIZADO", "Un empleado solo puede consultar sus propios tickets.")
            id_empleado = solicitante_id                       # se fuerza el filtro por dueño
        consulta, parametros = "SELECT * FROM tickets WHERE 1=1", []
        for columna, valor in (("id_empleado", id_empleado), ("id_ticket", id_ticket), ("estado", estado)):
            if valor:
                consulta += f" AND {columna} = ?"
                parametros.append(valor)
        filas = con.execute(consulta + " ORDER BY id_ticket LIMIT 20", parametros).fetchall()
        return {"ok": True, "cantidad": len(filas), "tickets": [dict(f) for f in filas]}
    finally:
        con.close()


def liberar_reintegro(id_ticket: str, comentario: str, aprobado_por: str, solicitante_id: str) -> dict:
    """
    ESCRITURA: libera el reintegro de un ticket (el monto vuelve al saldo de la caja chica) y deja registro de auditoría
    con la persona que aprobó. Solo puede aprobar un usuario con rol 'tesoreria'.
    """
    con = conectar()
    try:
        aprobador = _usuario(con, aprobado_por)
        if aprobador is None or aprobador["rol"] != "tesoreria":
            return _error("APROBADOR_INVALIDO", "Quien aprueba debe ser un usuario de Tesorería registrado.")
        solicitante = _usuario(con, solicitante_id)
        if solicitante is None:
            return _error("USUARIO_DESCONOCIDO", f"El usuario {solicitante_id} no existe en el sistema.")
        t = con.execute("SELECT * FROM tickets WHERE id_ticket = ?", (id_ticket,)).fetchone()
        if t is None:
            return _error("TICKET_INEXISTENTE", f"No existe el ticket {id_ticket}.")
        if solicitante["rol"] == "empleado" and t["id_empleado"] != solicitante_id:
            return _error("NO_AUTORIZADO", "Un empleado solo puede pedir el reintegro de sus propios tickets.")
        if t["estado"] not in ("validado", "pendiente_revision"):
            return _error("ESTADO_INVALIDO", f"El ticket {id_ticket} está en estado '{t['estado']}' y no se puede reintegrar.")
        with con:                                              # transacción: o se hace todo o no se hace nada
            con.execute("UPDATE tickets SET estado = 'reintegrado' WHERE id_ticket = ?", (id_ticket,))
            con.execute("UPDATE cajas SET saldo_disponible = MIN(fondo, saldo_disponible + ?) WHERE area = ?",
                        (t["monto"], t["area"]))
            con.execute("INSERT INTO auditoria (fecha_hora, accion, id_ticket, solicitado_por, aprobado_por, detalle) "
                        "VALUES (?,?,?,?,?,?)",
                        (datetime.now().isoformat(timespec="seconds"), "liberar_reintegro", id_ticket,
                         solicitante_id, aprobado_por, comentario))
        return {"ok": True, "id_ticket": id_ticket, "monto_reintegrado": t["monto"], "comercio": t["comercio"],
                "aprobado_por": aprobado_por, "estado_nuevo": "reintegrado"}
    finally:
        con.close()


if __name__ == "__main__":
    print(f"Base creada en: {crear_db()}")
    print(f"{len(CAJAS)} cajas, {len(USUARIOS)} usuarios y {len(TICKETS)} tickets de ejemplo.")

"""
Muestra un dato sucio ANTES y DESPUÉS del adaptador (evidencia de la PE5).
Uso:  python src/ejemplo_dato_sucio.py
No necesita servidores ni clave: usa el legacy en memoria.
"""
import json
import os
import secrets
import tempfile
from pathlib import Path

os.environ.setdefault("CAJAS_DB", str(Path(tempfile.mkdtemp()) / "demo.db"))
import sistema_cliente
sistema_cliente.crear_db()

from fastapi.testclient import TestClient
import adaptador
import legacy_api

secreto = secrets.token_hex(8)
http = TestClient(legacy_api.crear_app(client_id="agente", client_secret=secreto))
cliente = adaptador.ClienteLegacy("http://testserver", "agente", secreto, http=http)

crudos = {f["NRO_TICKET"].strip().upper(): f for f in cliente._pedir("GET", "/api/v1/tickets", "lectura").json()["DATA"]}
print("=== DATOS SUCIOS: lo que devuelve el sistema legacy (GET /api/v1/tickets) ===")
for nro in ("T-1001", "T-1002", "T-1003", "T-1004"):
    print(json.dumps(crudos[nro], ensure_ascii=False))
print("\n=== DESPUÉS DEL ADAPTADOR: modelos Pydantic limpios ===")
for nro in ("T-1001", "T-1002", "T-1003", "T-1004"):
    print(adaptador.limpiar_ticket(crudos[nro]).model_dump_json())

print("\n=== SUCIEDAD POR SUCIEDAD (antes -> después) ===")
ejemplos = [
    ("fecha en dos formatos", "'14/10/2026' y '2026-10-14'", f"{adaptador.parsear_fecha('14/10/2026')} y {adaptador.parsear_fecha('2026-10-14')}"),
    ("monto como texto", "'1.234,50' / '$ 8.700,00' / '230000'", f"{adaptador.parsear_monto('1.234,50')} / {adaptador.parsear_monto('$ 8.700,00')} / {adaptador.parsear_monto('230000')}"),
    ("mayúsculas inconsistentes", "'LIBRERÍA EL PAPEL S.A.'", repr(adaptador.normalizar_nombre("LIBRERÍA EL PAPEL S.A."))),
    ("nulos escritos de varias formas", "'N/A', '', '-', None", str([adaptador.normalizar_texto(x) for x in ("N/A", "", "-", None)])),
    ("estados con códigos viejos", "'PEND. REV.', 'Val.', 'Reint.'", str([adaptador.normalizar_estado(x).value for x in ("PEND. REV.", "Val.", "Reint.")])),
    ("identificadores sucios", "'t-1004 ', 'emp-102'", str([adaptador.normalizar_id("t-1004 ", r"T-\d{4}"), adaptador.normalizar_id("emp-102", r"EMP-\d{3}")])),
]
for nombre, antes, despues in ejemplos:
    print(f"- {nombre}: {antes}  ->  {despues}")

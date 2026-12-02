"""
Script cliente de prueba del servidor MCP (evidencia de la PE4).
Lista las herramientas del servidor, llama a una de lectura y muestra cómo rechaza argumentos inválidos.
Uso:  python src/probar_mcp.py
"""
import json

import sistema_cliente
from mcp_cliente import ClienteMCP

if not sistema_cliente.ruta_db().exists():              # si todavía no existe la base de ejemplo, la creamos
    sistema_cliente.crear_db()

cliente = ClienteMCP()

print("=== 1) HERRAMIENTAS QUE OFRECE EL SERVIDOR MCP ===")
for h in cliente.listar_herramientas():
    parametros = ", ".join(f"{n}{'*' if n in h['parametros'].get('required', []) else ''}" for n in h["parametros"]["properties"])
    print(f"\n- {h['nombre']}({parametros})")
    print(f"  {' '.join(h['descripcion'].split())}")      # une las líneas de la descripción en una sola (evita saltos raros en Windows)
print("\n(* = parámetro obligatorio)")

print("\n=== 2) LLAMADA A UNA HERRAMIENTA: consultar_caja como empleado ===")
argumentos = {"area": "Sec. de Obras Públicas", "solicitante_id": "EMP-102", "solicitante_rol": "empleado"}
print("Argumentos:", json.dumps(argumentos, ensure_ascii=False))
print("Resultado: ", json.dumps(cliente.llamar("consultar_caja", argumentos), ensure_ascii=False, indent=2))

print("\n=== 3) LA MISMA HERRAMIENTA COMO TESORERÍA (ve además el saldo disponible, dato restringido) ===")
argumentos = {"area": "Sec. de Obras Públicas", "solicitante_id": "EMP-900", "solicitante_rol": "tesoreria"}
print("Resultado: ", json.dumps(cliente.llamar("consultar_caja", argumentos), ensure_ascii=False, indent=2))

print("\n=== 4) ARGUMENTOS INVÁLIDOS: el servidor los rechaza (ticket mal escrito) ===")
argumentos = {"id_ticket": "1003", "solicitante_id": "EMP-101", "solicitante_rol": "empleado"}
print("Argumentos:", json.dumps(argumentos, ensure_ascii=False))
print("Resultado: ", json.dumps(cliente.llamar("consultar_tickets", argumentos), ensure_ascii=False, indent=2))

print("\n=== 5) CONTROL DE ACCESO: un empleado intenta ver tickets de otro empleado ===")
argumentos = {"id_empleado": "EMP-102", "solicitante_id": "EMP-101", "solicitante_rol": "empleado"}
print("Resultado: ", json.dumps(cliente.llamar("consultar_tickets", argumentos), ensure_ascii=False, indent=2))

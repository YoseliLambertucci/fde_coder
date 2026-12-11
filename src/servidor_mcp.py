"""
Servidor MCP del sistema de cajas chicas (PE4).

MCP (Model Context Protocol) es una forma estándar de ofrecerle "herramientas" a un agente. Este servidor expone 3:
  - consultar_caja      (lectura)
  - consultar_tickets   (lectura)
  - liberar_reintegro   (ESCRITURA: mueve dinero, el agente SIEMPRE la hace con aprobación humana)

Cada herramienta tiene parámetros tipados (con reglas) y una descripción clara: el modelo las lee para decidir cuál usar.
En la PE5, el sistema simulado (sistema_cliente.py) se reemplaza por el legacy sin cambiar estas herramientas.

Se ejecuta solo, por entrada/salida estándar:  python src/servidor_mcp.py   (el cliente lo lanza por vos)
"""
import json                                         # las herramientas devuelven texto JSON
from typing import Annotated, Literal, Optional     # tipos con descripción

from mcp.server.fastmcp import FastMCP              # librería oficial para armar servidores MCP
from pydantic import Field                          # reglas de validación (igual que en PE2)

import os                                       # para elegir el backend desde una variable de entorno

# PE5: las herramientas ahora usan el ADAPTADOR del sistema legacy. El sistema simulado de la PE4 queda disponible
# (BACKEND_SISTEMA=simulado) para los tests y como respaldo. El contrato de las herramientas NO cambia.
if os.getenv("BACKEND_SISTEMA", "legacy") == "simulado":
    import sistema_cliente as sistema               # sistema del cliente simulado (PE4)
else:
    import adaptador as sistema                     # adaptador del sistema legacy (PE5)

mcp = FastMCP("cajas-chicas", log_level="WARNING")   # nombre del servidor (sin logs de cada pedido)

# Descripciones reutilizables de los parámetros de identidad. Las completa el SISTEMA, no el modelo.
SOLICITANTE_ID = Annotated[str, Field(pattern=r"^EMP-\d{3}$", description=(
    "Legajo de quien hace la consulta (ej. EMP-101). Lo completa el sistema automáticamente: el modelo no debe inventarlo."))]
SOLICITANTE_ROL = Annotated[Literal["empleado", "tesoreria"], Field(description=(
    "Rol de quien consulta. Lo completa el sistema automáticamente: el modelo no debe inventarlo."))]


def _respuesta(resultado: dict) -> str:
    return json.dumps(resultado, ensure_ascii=False)


@mcp.tool()
def consultar_caja(
    area: Annotated[str, Field(min_length=3, description="Nombre exacto del área, como figura en el Decreto 77/26. Ej: 'Sec. de Obras Públicas'.")],
    solicitante_id: SOLICITANTE_ID,
    solicitante_rol: SOLICITANTE_ROL,
) -> str:
    """LECTURA. Devuelve los datos de la caja chica de un área: fondo asignado, valor máximo permitido por cada pago y
    responsable. El saldo disponible solo se devuelve si quien consulta es de Tesorería. No modifica nada."""
    return _respuesta(sistema.consultar_caja(area, solicitante_id, solicitante_rol))


@mcp.tool()
def consultar_tickets(
    solicitante_id: SOLICITANTE_ID,
    solicitante_rol: SOLICITANTE_ROL,
    id_ticket: Annotated[Optional[str], Field(pattern=r"^T-\d{4}$", description="Número de ticket a buscar. Ej: 'T-1003'.")] = None,
    estado: Annotated[Optional[Literal["validado", "pendiente_revision", "reintegrado", "rechazado"]],
                      Field(description="Filtrar por estado del ticket.")] = None,
    id_empleado: Annotated[Optional[str], Field(pattern=r"^EMP-\d{3}$", description=(
        "Legajo del dueño de los tickets. Un empleado solo puede ver los suyos."))] = None,
) -> str:
    """LECTURA. Lista los tickets de caja chica cargados en el sistema contable (comercio, monto, fecha, categoría y
    estado). Un empleado solo ve sus propios tickets; Tesorería ve todos. Usala para conocer el estado de un ticket
    antes de pedir su reintegro. No modifica nada."""
    return _respuesta(sistema.consultar_tickets(solicitante_id, solicitante_rol, id_empleado, id_ticket, estado))


@mcp.tool()
def liberar_reintegro(
    id_ticket: Annotated[str, Field(pattern=r"^T-\d{4}$", description="Número del ticket cuyo reintegro se libera. Ej: 'T-1003'.")],
    comentario: Annotated[str, Field(min_length=5, max_length=300, description="Motivo de la acción en una frase.")],
    aprobado_por: Annotated[str, Field(pattern=r"^EMP-\d{3}$", description=(
        "Legajo de la persona de Tesorería que aprobó la acción. Lo completa el sistema después de la aprobación humana: "
        "el modelo no debe inventarlo."))],
    solicitante_id: SOLICITANTE_ID,
) -> str:
    """ESCRITURA (mueve dinero). Libera el reintegro de un ticket: el ticket pasa a 'reintegrado', el monto vuelve al saldo
    de la caja chica y queda un registro de auditoría con quién lo pidió y quién lo aprobó. Solo funciona con tickets en
    estado 'validado' o 'pendiente_revision', y requiere un aprobador de Tesorería. Solo se debe llamar después de la
    aprobación explícita de una persona."""
    return _respuesta(sistema.liberar_reintegro(id_ticket, comentario, aprobado_por, solicitante_id))


if __name__ == "__main__":
    mcp.run()                                       # arranca el servidor (transporte stdio)

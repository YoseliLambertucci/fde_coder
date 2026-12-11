"""
Cliente MCP (PE4): se conecta al servidor MCP, lista sus herramientas y las llama.

El agente usa esta clase. Cada llamada lanza el servidor como un proceso (por entrada/salida estándar), hace el
pedido y lo cierra. Es simple y robusto, aunque cada llamada tarda ~1 segundo; para producción se mantendría una
conexión abierta.
"""
import asyncio                                      # las librerías MCP son "asíncronas"; acá las usamos de forma simple
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters   # sesión con el servidor
from mcp.client.stdio import stdio_client               # conexión por entrada/salida estándar

RUTA_SERVIDOR = Path(__file__).resolve().parent / "servidor_mcp.py"


class ClienteMCP:
    def __init__(self, ruta_servidor=RUTA_SERVIDOR):
        self.ruta_servidor = str(ruta_servidor)

    def _parametros(self) -> StdioServerParameters:
        """Cómo lanzar el servidor: con el mismo Python que está corriendo este programa."""
        claves = ("CAJAS_DB", "BACKEND_SISTEMA", "LEGACY_URL", "LEGACY_CLIENT_ID", "LEGACY_CLIENT_SECRET", "LEGACY_TIMEOUT", "LEGACY_REINTENTOS")
        entorno = {k: v for k, v in os.environ.items() if k in claves}          # el servidor solo recibe lo que necesita
        return StdioServerParameters(command=sys.executable, args=[self.ruta_servidor], env=entorno or None)

    async def _con_sesion(self, trabajo):
        """Abre la conexión, ejecuta 'trabajo(sesion)' y cierra."""
        async with stdio_client(self._parametros()) as (lectura, escritura):
            async with ClientSession(lectura, escritura) as sesion:
                await sesion.initialize()                              # saludo inicial del protocolo
                return await trabajo(sesion)

    def listar_herramientas(self) -> list:
        """Devuelve las herramientas del servidor: nombre, descripción y parámetros."""
        async def trabajo(sesion):
            respuesta = await sesion.list_tools()
            return [{"nombre": t.name, "descripcion": t.description, "parametros": t.inputSchema} for t in respuesta.tools]
        return asyncio.run(self._con_sesion(trabajo))

    def llamar(self, nombre: str, argumentos: dict) -> dict:
        """Llama a una herramienta y devuelve su resultado como diccionario (siempre con la clave 'ok')."""
        async def trabajo(sesion):
            return await sesion.call_tool(nombre, argumentos)
        try:
            resultado = asyncio.run(self._con_sesion(trabajo))
        except Exception as e:                                          # servidor caído, etc.
            return {"ok": False, "error": "SERVIDOR_MCP", "mensaje": f"No pude comunicarme con el servidor MCP: {e}"}
        texto = "".join(getattr(c, "text", "") for c in resultado.content)
        if resultado.isError:                                           # el servidor rechazó los argumentos (tipos/reglas)
            return {"ok": False, "error": "ARGUMENTOS_INVALIDOS", "mensaje": texto[:400]}
        try:
            return json.loads(texto)
        except json.JSONDecodeError:
            return {"ok": False, "error": "RESPUESTA_INVALIDA", "mensaje": texto[:400]}

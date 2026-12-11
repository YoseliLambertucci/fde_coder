"""
Canal de mensajería (PE5): formato de WhatsApp Business (Cloud API), envío de respuestas y conexión con el agente.

Flujo:  WhatsApp -> POST /webhook (firmado) -> cola -> manejar_evento() -> agente -> enviar_texto() -> WhatsApp

En desarrollo, enviar_texto() apunta a un servidor de prueba (src/whatsapp_prueba.py): no hace falta una cuenta real.
Los teléfonos del directorio son de fantasía.
"""
import logging
import os
from typing import Callable, Optional

import httpx

log = logging.getLogger("canal")

# "Directorio" que asocia cada teléfono con un usuario del sistema (en producción vendría del proveedor de identidad).
DIRECTORIO_TELEFONOS = {
    "5492267000101": "EMP-101",
    "5492267000102": "EMP-102",
    "5492267000900": "EMP-900",
}
LIMITE_TEXTO_WHATSAPP = 4096                        # máximo de caracteres de un mensaje de texto


# ---------------------------------------------------------------------------
# 1) FORMATO DE LOS MENSAJES (según la documentación de WhatsApp Business Cloud API)
# ---------------------------------------------------------------------------
def construir_payload(telefono: str, texto: str, message_id: str, timestamp: int, nombre: str = "Usuario de prueba") -> dict:
    """Arma un evento entrante con la misma forma que envía WhatsApp (sirve para el ejemplo y los tests)."""
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "100000000000000",                                # id de la cuenta de WhatsApp Business
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "15550000000", "phone_number_id": "100000000000001"},
                    "contacts": [{"profile": {"name": nombre}, "wa_id": telefono}],
                    "messages": [{"from": telefono, "id": message_id, "timestamp": str(timestamp),
                                  "type": "text", "text": {"body": texto}}],
                },
            }],
        }],
    }


def extraer_mensajes(payload: dict) -> list:
    """Devuelve los mensajes de TEXTO del evento: [{event_id, telefono, texto, timestamp, nombre}]. Ignora estados y otros tipos."""
    resultado = []
    for entrada in payload.get("entry", []):
        for cambio in entrada.get("changes", []):
            valor = cambio.get("value", {})
            nombres = {c.get("wa_id"): c.get("profile", {}).get("name") for c in valor.get("contacts", [])}
            for m in valor.get("messages", []):
                if m.get("type") != "text":
                    continue
                resultado.append({"event_id": m["id"], "telefono": m["from"], "texto": m["text"]["body"],
                                  "timestamp": int(m["timestamp"]), "nombre": nombres.get(m["from"])})
    return resultado


# ---------------------------------------------------------------------------
# 2) ENVÍO DE RESPUESTAS
# ---------------------------------------------------------------------------
def enviar_texto(telefono: str, texto: str, http: httpx.Client = None) -> dict:
    """Envía un mensaje de texto con el formato de la Cloud API. En desarrollo apunta al servidor de prueba."""
    base = os.getenv("WHATSAPP_API_URL", "http://127.0.0.1:8003")
    telefono_id = os.getenv("WHATSAPP_PHONE_ID", "100000000000001")
    token = os.getenv("WHATSAPP_TOKEN", "")
    cuerpo = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": telefono, "type": "text",
              "text": {"preview_url": False, "body": texto[:LIMITE_TEXTO_WHATSAPP]}}
    cliente = http or httpx.Client(timeout=10)
    r = cliente.post(f"{base}/v20.0/{telefono_id}/messages", json=cuerpo, headers={"Authorization": f"Bearer {token}"})
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# 3) CONEXIÓN CON EL AGENTE
# ---------------------------------------------------------------------------
def responder_con_agente(id_empleado: str, telefono: str, texto: str, grafo=None) -> str:
    """
    Pasa el mensaje por el agente de la PE4 y devuelve el texto de la respuesta.
    Cada teléfono tiene su propia conversación (thread_id), que se retoma en el mensaje siguiente.
    """
    import agente                                   # se importa acá para que el webhook no cargue el agente si no hace falta
    grafo = grafo or agente.construir_grafo(agente.abrir_checkpointer())
    hilo = f"wa-{telefono}"
    estado = grafo.get_state(agente.configuracion(hilo))
    if estado.values and estado.next:               # ya hay un pedido esperando aprobación
        return "Tenés un pedido pendiente de aprobación de Tesorería. Cuando lo resuelvan, te aviso."
    if estado.values:
        agente.continuar(grafo, hilo, texto)
    else:
        agente.iniciar(grafo, hilo, agente.identificar_usuario(id_empleado), texto)
    solicitud = agente.solicitud_pendiente(grafo, hilo)
    if solicitud:                                    # el agente se pausó: una persona de Tesorería tiene que aprobar
        return (f"Recibí tu pedido ({solicitud['herramienta']} del ticket {solicitud['parametros'].get('id_ticket')}). "
                f"Queda pendiente de la aprobación de una persona de Tesorería; no se ejecutó nada todavía.")
    return grafo.get_state(agente.configuracion(hilo)).values["respuesta_final"]


def manejar_evento(evento: dict, agente_fn: Callable = responder_con_agente, enviar_fn: Callable = enviar_texto) -> Optional[str]:
    """Procesa un mensaje entrante: identifica a la persona, consulta al agente y le responde por el mismo canal."""
    id_empleado = DIRECTORIO_TELEFONOS.get(evento["telefono"])
    if id_empleado is None:
        respuesta = "No reconozco este número de teléfono. Pedí que lo registren para poder ayudarte."
    else:
        try:
            respuesta = agente_fn(id_empleado, evento["telefono"], evento["texto"])
        except Exception:                            # un error interno no se le muestra al usuario (ni lo deja sin respuesta)
            log.exception("Error procesando el evento %s", evento.get("event_id"))
            respuesta = "Tuve un problema interno y no pude procesar tu mensaje. Probá de nuevo en unos minutos."
    enviar_fn(evento["telefono"], respuesta)
    return respuesta

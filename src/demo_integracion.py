"""
Demostración de punta a punta de la PE5 (evidencia para el PDF).

Levanta en esta misma terminal: el sistema legacy (puerto 8001), el servidor de prueba de WhatsApp (8003) y el webhook (8002).
Después manda eventos con el formato de WhatsApp Business al webhook:
   1) con firma inválida            -> 401
   2) con más de 5 minutos           -> 401
   3) un mensaje válido              -> 200 rápido; el agente lo procesa en segundo plano y le responde por WhatsApp
   4) el mismo mensaje otra vez      -> 200, pero NO se procesa de nuevo

Uso:  python src/demo_integracion.py
      python src/demo_integracion.py --pregunta "¿Qué tickets tengo pendientes?"
Necesita la clave del modelo (GROQ_API_KEY en el .env).
"""
import argparse
import json
import os
import secrets
import threading
import time

import httpx
import uvicorn

import sistema_cliente
import canal_whatsapp
import legacy_api
import webhook
import whatsapp_prueba

parser = argparse.ArgumentParser()
parser.add_argument("--pregunta", default="¿Cuál es el valor máximo por pago de mi caja chica y quién es la responsable?")
parser.add_argument("--telefono", default="5492267000102", help="teléfono de fantasía del directorio (EMP-102 por defecto)")
args = parser.parse_args()

# Secretos de la demostración: se generan al azar si no están en el .env (nunca van escritos en el código).
for nombre in ("LEGACY_CLIENT_ID", "LEGACY_CLIENT_SECRET", "WEBHOOK_APP_SECRET", "WEBHOOK_VERIFY_TOKEN", "WHATSAPP_TOKEN"):
    os.environ.setdefault(nombre, secrets.token_hex(12))
os.environ["LEGACY_URL"] = "http://127.0.0.1:8001"
os.environ["WHATSAPP_API_URL"] = "http://127.0.0.1:8003"
os.environ["BACKEND_SISTEMA"] = "legacy"


def levantar(app, puerto: int):
    servidor = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=puerto, log_level="warning"))
    threading.Thread(target=servidor.run, daemon=True).start()
    while not servidor.started:
        time.sleep(0.05)
    return servidor


sistema_cliente.crear_db()                                           # datos de ejemplo frescos
app_whatsapp = whatsapp_prueba.crear_app()
app_webhook = webhook.crear_app(ruta_db=":memory:")
levantar(legacy_api.crear_app(), 8001)
levantar(app_whatsapp, 8003)
levantar(app_webhook, 8002)
print("Servidores listos: legacy :8001 | WhatsApp de prueba :8003 | webhook :8002\n")

secreto = os.environ["WEBHOOK_APP_SECRET"]
url = "http://127.0.0.1:8002/webhook"


def enviar(payload: dict, firma: str = None) -> httpx.Response:
    cuerpo = json.dumps(payload).encode()
    return httpx.post(url, content=cuerpo, headers={"Content-Type": "application/json",
                                                     "X-Hub-Signature-256": firma or webhook.firmar(cuerpo, secreto)})


ahora = int(time.time())
evento = canal_whatsapp.construir_payload(args.telefono, args.pregunta, f"wamid.DEMO{ahora}", ahora, "Laura Gómez")

print("=== 1) FIRMA INVÁLIDA ===")
r = enviar(evento, firma="sha256=" + "0" * 64)
print(f"POST /webhook con firma falsa -> {r.status_code} {r.json()}\n")

print("=== 2) EVENTO VENCIDO (6 minutos de antigüedad, firma correcta) ===")
viejo = canal_whatsapp.construir_payload(args.telefono, args.pregunta, "wamid.DEMOVIEJO", ahora - 360)
r = enviar(viejo)
print(f"POST /webhook -> {r.status_code} {r.json()}\n")

print("=== 3) MENSAJE VÁLIDO (formato WhatsApp Business) ===")
print(json.dumps(evento, ensure_ascii=False, indent=2))
inicio = time.perf_counter()
r = enviar(evento)
print(f"\nPOST /webhook -> {r.status_code} {r.json()}   (respondió en {(time.perf_counter() - inicio) * 1000:.0f} ms; el agente trabaja en segundo plano)\n")
print("--- Traza del agente (procesa el evento desde la cola) ---")
app_webhook.state.cola.esperar()

print("\n=== 4) MISMO EVENTO REENVIADO (mismo id de mensaje) ===")
r = enviar(evento)
print(f"POST /webhook -> {r.status_code} {r.json()}   (no se procesa otra vez)\n")
app_webhook.state.cola.esperar()

print("=== RESPUESTA ENVIADA POR WHATSAPP (servidor de prueba) ===")
for m in app_whatsapp.state.mensajes:
    print(json.dumps(m, ensure_ascii=False, indent=2))
print(f"\nMensajes enviados: {len(app_whatsapp.state.mensajes)} (el reenvío no generó una segunda respuesta)")

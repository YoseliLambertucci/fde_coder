"""
Webhook de entrada (PE5): recibe eventos de WhatsApp y NO confía en ninguno sin verificarlo.

Para cada POST /webhook:
  1) FIRMA: el cuerpo se firma con HMAC-SHA256 y el secreto compartido; si no coincide -> 401.
  2) FRESCURA: si el mensaje tiene más de 5 minutos de antigüedad -> 401 (evita que alguien reenvíe un evento viejo capturado).
  3) IDEMPOTENCIA: un mismo event_id solo se procesa una vez (WhatsApp reenvía eventos si no recibe un 200 a tiempo).
  4) RAPIDEZ: se responde 200 enseguida y el trabajo pesado (el agente) se hace en segundo plano, en una cola.

Uso:  python src/webhook.py        (levanta el servidor en http://127.0.0.1:8002)
"""
import hashlib
import hmac
import json
import logging
import os
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from dotenv import load_dotenv                  # lee el archivo .env (secretos), igual que el resto del proyecto
import canal_whatsapp

load_dotenv()
log = logging.getLogger("webhook")
TOLERANCIA_SEGUNDOS = 300                           # 5 minutos
RAIZ = Path(__file__).resolve().parent.parent


def requerido(nombre: str) -> str:
    valor = os.getenv(nombre)
    if not valor:
        raise RuntimeError(f"Falta la variable {nombre} en el archivo .env")
    return valor


# ---------------------------------------------------------------------------
# 1) FIRMA HMAC
# ---------------------------------------------------------------------------
def firmar(cuerpo: bytes, secreto: str) -> str:
    """Firma como lo hace WhatsApp: 'sha256=' + HMAC-SHA256 del cuerpo exacto, con el secreto de la aplicación."""
    return "sha256=" + hmac.new(secreto.encode(), cuerpo, hashlib.sha256).hexdigest()


def firma_valida(cuerpo: bytes, encabezado: Optional[str], secreto: str) -> bool:
    # compare_digest compara en tiempo constante: no filtra información por cuánto tarda en detectar la diferencia.
    return encabezado is not None and hmac.compare_digest(firmar(cuerpo, secreto), encabezado)


# ---------------------------------------------------------------------------
# 2) REGISTRO DE EVENTOS YA RECIBIDOS (idempotencia, guardado en SQLite)
# ---------------------------------------------------------------------------
class RegistroEventos:
    def __init__(self, ruta: str):
        Path(ruta).parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(ruta, check_same_thread=False)
        self.con.execute("CREATE TABLE IF NOT EXISTS eventos (event_id TEXT PRIMARY KEY, recibido REAL)")
        self.candado = threading.Lock()

    def registrar(self, event_id: str) -> bool:
        """True si el evento es NUEVO (y lo anota); False si ya lo habíamos recibido. La operación es atómica."""
        with self.candado:
            cursor = self.con.execute("INSERT OR IGNORE INTO eventos VALUES (?, ?)", (event_id, time.time()))
            self.con.commit()
            return cursor.rowcount == 1


# ---------------------------------------------------------------------------
# 3) COLA DE EVENTOS CON UN TRABAJADOR EN SEGUNDO PLANO
# ---------------------------------------------------------------------------
class ColaEventos:
    def __init__(self, procesador: Callable):
        self.cola: queue.Queue = queue.Queue()
        self.procesador = procesador
        self.hilo = threading.Thread(target=self._trabajar, daemon=True)
        self.hilo.start()

    def poner(self, evento: dict):
        self.cola.put(evento)

    def esperar(self):
        """Espera a que se procesen todos los eventos encolados (lo usan los tests y la demo)."""
        self.cola.join()

    def _trabajar(self):
        while True:
            evento = self.cola.get()
            try:
                self.procesador(evento)
            except Exception:                        # un evento con error no puede matar al trabajador
                log.exception("Falló el procesamiento del evento %s", evento.get("event_id"))
            finally:
                self.cola.task_done()


# ---------------------------------------------------------------------------
# 4) LA APLICACIÓN
# ---------------------------------------------------------------------------
def crear_app(secreto: str = None, token_verificacion: str = None, procesador: Callable = None,
              ruta_db: str = None, reloj: Callable = time.time) -> FastAPI:
    secreto = secreto or requerido("WEBHOOK_APP_SECRET")
    token_verificacion = token_verificacion or requerido("WEBHOOK_VERIFY_TOKEN")
    app = FastAPI(title="Webhook de WhatsApp (PE5)")
    app.state.registro = RegistroEventos(ruta_db or os.getenv("WEBHOOK_DB", str(RAIZ / "data" / "webhook.db")))
    app.state.cola = ColaEventos(procesador or canal_whatsapp.manejar_evento)

    @app.get("/webhook")
    def verificar(hub_mode: str = Query(None, alias="hub.mode"), hub_verify_token: str = Query(None, alias="hub.verify_token"),
                  hub_challenge: str = Query(None, alias="hub.challenge")):
        """Verificación inicial de WhatsApp: devuelve el 'challenge' solo si el token coincide."""
        if hub_mode == "subscribe" and hub_verify_token and hmac.compare_digest(hub_verify_token, token_verificacion):
            return PlainTextResponse(hub_challenge or "")
        raise HTTPException(403, detail="token de verificación inválido")

    @app.post("/webhook")
    async def recibir(request: Request, x_hub_signature_256: Optional[str] = Header(None)):
        cuerpo = await request.body()                                    # los bytes EXACTOS que se firmaron
        if not firma_valida(cuerpo, x_hub_signature_256, secreto):       # 1) firma
            raise HTTPException(401, detail="firma inválida")
        try:
            payload = json.loads(cuerpo)
        except json.JSONDecodeError:
            raise HTTPException(400, detail="cuerpo no es JSON")
        mensajes = canal_whatsapp.extraer_mensajes(payload)
        if not mensajes:                                                 # p. ej. avisos de estado de entrega: nada que procesar
            return {"estado": "ignorado", "encolados": 0, "duplicados": 0}
        ahora = reloj()
        if any(abs(ahora - m["timestamp"]) > TOLERANCIA_SEGUNDOS for m in mensajes):   # 2) frescura
            raise HTTPException(401, detail="evento vencido")
        nuevos = duplicados = 0
        for m in mensajes:                                               # 3) idempotencia
            if app.state.registro.registrar(m["event_id"]):
                app.state.cola.poner(m)                                  # 4) a la cola; se responde ya
                nuevos += 1
            else:
                duplicados += 1
        return {"estado": "recibido", "encolados": nuevos, "duplicados": duplicados}

    return app


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(crear_app(), host="127.0.0.1", port=int(os.getenv("WEBHOOK_PUERTO", "8002")))

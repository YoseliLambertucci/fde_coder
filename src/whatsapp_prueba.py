"""
Servidor de PRUEBA que imita el endpoint de envío de mensajes de WhatsApp Business (PE5).
En desarrollo, canal_whatsapp.enviar_texto() le manda las respuestas a este servidor en vez de a WhatsApp real.
Guarda los mensajes recibidos para poder mostrarlos (GET /mensajes).

Uso:  python src/whatsapp_prueba.py        (levanta el servidor en http://127.0.0.1:8003)
"""
import os
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Request


def crear_app() -> FastAPI:
    app = FastAPI(title="WhatsApp Business (servidor de prueba)")
    app.state.mensajes = []

    @app.post("/v20.0/{phone_id}/messages")
    async def enviar(phone_id: str, request: Request, authorization: Optional[str] = Header(None)):
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(401, detail="falta el token de acceso")
        cuerpo = await request.json()
        if cuerpo.get("messaging_product") != "whatsapp" or cuerpo.get("type") != "text":
            raise HTTPException(400, detail="formato de mensaje inválido")
        identificador = f"wamid.PRUEBA{len(app.state.mensajes) + 1:04d}"
        app.state.mensajes.append({"id": identificador, "phone_id": phone_id, "para": cuerpo["to"], "texto": cuerpo["text"]["body"]})
        return {"messaging_product": "whatsapp", "contacts": [{"input": cuerpo["to"], "wa_id": cuerpo["to"]}], "messages": [{"id": identificador}]}

    @app.get("/mensajes")
    def mensajes():
        return app.state.mensajes

    return app


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(crear_app(), host="127.0.0.1", port=int(os.getenv("WHATSAPP_PUERTO", "8003")))

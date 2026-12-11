"""Configuración común de pytest: rutas y variables de entorno de prueba (nada de esto toca servicios reales)."""
import os
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "src"))                    # para poder importar adaptador, webhook, agente, etc.
os.environ.setdefault("EMBEDDER", "hash")                # embeddings de prueba (sin descargar modelos)
os.environ.setdefault("GROQ_API_KEY", "clave-de-prueba")
os.environ.setdefault("ANTHROPIC_API_KEY", "clave-de-prueba")

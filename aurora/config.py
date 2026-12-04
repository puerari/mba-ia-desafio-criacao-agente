"""Configuração central: caminhos, modelos e variáveis de ambiente."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")

# O ADK lê GOOGLE_API_KEY do ambiente; sem Vertex AI, a chave é do Google AI Studio.
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "FALSE")

DIR_DADOS = RAIZ / "dados"
DIR_ESTADO = Path(os.getenv("AURORA_DIR_ESTADO", RAIZ / "var"))

BANCO_CONDOMINIO = DIR_ESTADO / "condominio.db"
BANCO_SESSOES = DIR_ESTADO / "sessoes.db"
ARQUIVO_REGULAMENTO = DIR_DADOS / "regulamento.md"

NOME_APP = "residencial_aurora"
# As sessões são localizadas só pelo session_id; o apartamento mora no state.
USUARIO_SESSAO = "morador"
CHAVE_APARTAMENTO = "apartamento"

MODELO_PRINCIPAL = os.getenv("AURORA_MODELO_PRINCIPAL", "gemini-3.5-flash")
MODELO_ESPECIALISTAS = os.getenv("AURORA_MODELO_ESPECIALISTAS", "gemini-3.5-flash")

HOST = os.getenv("AURORA_HOST", "127.0.0.1")
PORTA = int(os.getenv("AURORA_PORTA", "8000"))

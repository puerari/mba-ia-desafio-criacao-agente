"""API HTTP do assistente, no contrato do enunciado."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from google.genai import errors as genai_errors
from pydantic import BaseModel

from . import banco, config
from .servico import (
    ApartamentoInvalido,
    Assistente,
    ConfirmacaoNaoPendente,
    SessaoNaoEncontrada,
)


class NovaSessao(BaseModel):
    apartamento: str


class NovaMensagem(BaseModel):
    texto: str


class RespostaConfirmacao(BaseModel):
    id: str
    confirmado: bool


@asynccontextmanager
async def _ciclo_de_vida(app: FastAPI):
    banco.garantir_inicializado()
    app.state.assistente = Assistente()
    try:
        yield
    finally:
        await app.state.assistente.fechar()


app = FastAPI(title="Assistente do Residencial Aurora", lifespan=_ciclo_de_vida)


def _assistente(request: Request) -> Assistente:
    return request.app.state.assistente


@app.exception_handler(SessaoNaoEncontrada)
async def _sessao_nao_encontrada(_: Request, __: SessaoNaoEncontrada) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": "Sessão não encontrada."})


@app.exception_handler(genai_errors.APIError)
async def _modelo_indisponivel(_: Request, erro: genai_errors.APIError) -> JSONResponse:
    # O modelo falhou mesmo depois das novas tentativas (sobrecarga ou cota).
    return JSONResponse(
        status_code=503,
        content={"detail": f"Modelo indisponível no momento ({erro.code}). Tente de novo."},
    )


@app.post("/sessoes", status_code=201)
async def criar_sessao(corpo: NovaSessao, request: Request) -> dict[str, str]:
    try:
        session_id = await _assistente(request).criar_sessao(corpo.apartamento.strip())
    except ApartamentoInvalido:
        raise HTTPException(422, "Apartamento não cadastrado.")
    return {"session_id": session_id}


@app.post("/sessoes/{session_id}/mensagens")
async def enviar_mensagem(
    session_id: str, corpo: NovaMensagem, request: Request
) -> dict[str, Any]:
    return await _assistente(request).enviar_mensagem(session_id, corpo.texto)


@app.post("/sessoes/{session_id}/confirmacoes")
async def responder_confirmacao(
    session_id: str, corpo: RespostaConfirmacao, request: Request
) -> dict[str, Any]:
    try:
        return await _assistente(request).responder_confirmacao(
            session_id, corpo.id, corpo.confirmado
        )
    except ConfirmacaoNaoPendente:
        raise HTTPException(
            409, "Não existe confirmação pendente com esse id nesta sessão."
        )


@app.get("/sessoes/{session_id}/eventos")
async def listar_eventos(session_id: str, request: Request) -> list[dict[str, Any]]:
    return await _assistente(request).eventos(session_id)


# --- Rotas de verificação: leem o banco direto, sem passar pelo modelo. ------


@app.get("/apartamentos/{numero}/reservas")
async def reservas_do_apartamento(numero: str) -> list[dict[str, str]]:
    return banco.reservas_do_apartamento(numero)


@app.get("/apartamentos/{numero}/visitantes")
async def visitantes_do_apartamento(numero: str) -> list[dict[str, str]]:
    return banco.visitantes_do_apartamento(numero)


def main() -> None:
    uvicorn.run("aurora.api:app", host=config.HOST, port=config.PORTA)


if __name__ == "__main__":
    main()

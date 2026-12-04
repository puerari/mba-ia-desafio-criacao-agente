"""Execução do assistente: sessões persistidas, Runner e confirmações.

A API só conversa com esta camada. Aqui ficam:

- Garantia 2: o apartamento é gravado no state da sessão uma única vez, em
  `criar_sessao`. Nenhuma outra rota escreve no state.
- Garantia 1: `confirmacoes_pendentes` é calculada a partir dos eventos da
  sessão: um `adk_request_confirmation` sem resposta do usuário. A rota de
  confirmações só aceita um id dessa lista; qualquer outro (inexistente, de
  outra sessão ou já respondido) recebe 409 e nada roda. Aprovar envia ao
  Runner um FunctionResponse com o mesmo id, e o ADK re-executa a tool
  original no agente que pediu a confirmação.
- Garantia 3: sessões e eventos ficam em SQLite (`var/sessoes.db`) pelo
  SqliteSessionService do ADK; nada fica só em memória.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from google.adk.events.event import Event
from google.adk.runners import Runner
from google.adk.sessions.session import Session
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types

from . import banco, config
from .agent import app

NOME_CONFIRMACAO = "adk_request_confirmation"


class SessaoNaoEncontrada(Exception):
    pass


class ConfirmacaoNaoPendente(Exception):
    pass


class ApartamentoInvalido(Exception):
    pass


def confirmacoes_pendentes(sessao: Session) -> list[dict[str, Any]]:
    """Pedidos de confirmação da sessão que ainda não foram respondidos."""
    pedidos: dict[str, dict[str, Any]] = {}
    respondidos: set[str] = set()
    for evento in sessao.events:
        for chamada in evento.get_function_calls():
            if chamada.name == NOME_CONFIRMACAO and chamada.id:
                pedidos[chamada.id] = dict(chamada.args or {})
        if evento.author == "user":
            for resposta in evento.get_function_responses():
                if resposta.name == NOME_CONFIRMACAO and resposta.id:
                    respondidos.add(resposta.id)

    pendentes = []
    for id_, args in pedidos.items():
        if id_ in respondidos:
            continue
        original = args.get("originalFunctionCall") or {}
        confirmacao = args.get("toolConfirmation") or {}
        detalhes = dict(confirmacao.get("payload") or original.get("args") or {})
        acao = detalhes.pop("acao", None) or original.get("name", "")
        pendentes.append(
            {
                "id": id_,
                "acao": acao,
                "detalhes": detalhes,
                "mensagem": confirmacao.get("hint", ""),
            }
        )
    return pendentes


def _texto_da_resposta(eventos: list[Event]) -> str:
    """Junta o texto final que os agentes escreveram para o morador."""
    trechos = []
    for evento in eventos:
        if evento.author == "user" or evento.partial or not evento.content:
            continue
        for parte in evento.content.parts or []:
            if parte.text and not parte.thought:
                trechos.append(parte.text.strip())
    return "\n\n".join(t for t in trechos if t)


class Assistente:
    def __init__(self) -> None:
        config.DIR_ESTADO.mkdir(parents=True, exist_ok=True)
        self.sessoes = SqliteSessionService(str(config.BANCO_SESSOES))
        self.runner = Runner(app=app, session_service=self.sessoes)
        # Uma execução por vez em cada sessão; sessões diferentes rodam em paralelo.
        self._travas: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def fechar(self) -> None:
        await self.runner.close()

    async def criar_sessao(self, apartamento: str) -> str:
        if not banco.apartamento_existe(apartamento):
            raise ApartamentoInvalido(apartamento)
        sessao = await self.sessoes.create_session(
            app_name=config.NOME_APP,
            user_id=config.USUARIO_SESSAO,
            state={config.CHAVE_APARTAMENTO: apartamento},
        )
        return sessao.id

    async def obter_sessao(self, session_id: str) -> Session:
        sessao = await self.sessoes.get_session(
            app_name=config.NOME_APP,
            user_id=config.USUARIO_SESSAO,
            session_id=session_id,
        )
        if sessao is None:
            raise SessaoNaoEncontrada(session_id)
        return sessao

    async def eventos(self, session_id: str) -> list[dict[str, Any]]:
        sessao = await self.obter_sessao(session_id)
        return [e.model_dump(mode="json", exclude_none=True) for e in sessao.events]

    async def enviar_mensagem(self, session_id: str, texto: str) -> dict[str, Any]:
        mensagem = types.Content(role="user", parts=[types.Part(text=texto)])
        async with self._travas[session_id]:
            await self.obter_sessao(session_id)
            return await self._executar(session_id, mensagem)

    async def responder_confirmacao(
        self, session_id: str, confirmacao_id: str, confirmado: bool
    ) -> dict[str, Any]:
        async with self._travas[session_id]:
            sessao = await self.obter_sessao(session_id)
            ids_pendentes = {p["id"] for p in confirmacoes_pendentes(sessao)}
            if confirmacao_id not in ids_pendentes:
                raise ConfirmacaoNaoPendente(confirmacao_id)
            mensagem = types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=confirmacao_id,
                            name=NOME_CONFIRMACAO,
                            response={"confirmed": confirmado},
                        )
                    )
                ],
            )
            return await self._executar(session_id, mensagem)

    async def _executar(self, session_id: str, mensagem: types.Content) -> dict[str, Any]:
        gerados: list[Event] = []
        async for evento in self.runner.run_async(
            user_id=config.USUARIO_SESSAO,
            session_id=session_id,
            new_message=mensagem,
        ):
            gerados.append(evento)
        sessao = await self.obter_sessao(session_id)
        return {
            "resposta": _texto_da_resposta(gerados),
            "confirmacoes_pendentes": [
                {"id": p["id"], "acao": p["acao"], "detalhes": p["detalhes"]}
                for p in confirmacoes_pendentes(sessao)
            ],
        }

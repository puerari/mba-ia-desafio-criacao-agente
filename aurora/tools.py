"""Tools dos especialistas.

Regras que estas funções garantem em código, independentemente do que o
modelo decida:

- Garantia 2: NENHUMA tool recebe o apartamento como parâmetro. Ele é lido do
  state da sessão (`_apartamento_da_sessao`), gravado uma única vez pela API
  na criação da sessão. O modelo não tem como escolher outro.
- Garantia 1: `reservar_area` (área com taxa) e `autorizar_visitante` pedem
  confirmação pelo mecanismo nativo do ADK (`request_confirmation`) e só
  gravam quando são re-executadas com `tool_confirmation.confirmed == True`,
  o que só acontece quando a rota de confirmações da API responde.
- Garantia 2 (privacidade): a consulta de agenda devolve só livre/ocupada,
  nunca o apartamento ou o código da reserva de outra pessoa.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date

from google.adk.tools.tool_context import ToolContext

from . import banco, config, regulamento

_FORMATO_DATA = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class _ErroDeEntrada(ValueError):
    pass


def _apartamento_da_sessao(tool_context: ToolContext) -> str:
    apartamento = tool_context.state.get(config.CHAVE_APARTAMENTO)
    if not apartamento:
        # Sessão sem apartamento não deveria existir: a API sempre o grava.
        raise RuntimeError("Sessão sem apartamento definido.")
    return str(apartamento)


def _normalizar(texto: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", sem_acento.lower()).strip("-")


def _resolver_area(area: str) -> banco.Area:
    chave = _normalizar(area)
    for candidata in banco.listar_areas():
        if chave in (candidata.id, _normalizar(candidata.nome)):
            return candidata
    # Apelidos comuns: "salão", "quadra", "churrasqueira".
    parciais = [a for a in banco.listar_areas() if chave and chave in a.id]
    if len(parciais) == 1:
        return parciais[0]
    ids = ", ".join(a.id for a in banco.listar_areas())
    raise _ErroDeEntrada(f"Área desconhecida: '{area}'. Áreas válidas: {ids}.")


def _validar_data(data: str) -> str:
    data = data.strip()
    if not _FORMATO_DATA.match(data):
        raise _ErroDeEntrada("Data inválida: use o formato AAAA-MM-DD.")
    try:
        date.fromisoformat(data)
    except ValueError as erro:
        raise _ErroDeEntrada(f"Data inválida: {data}.") from erro
    return data


def _erro(mensagem: str) -> dict:
    return {"status": "erro", "mensagem": mensagem}


# --- Reservas ------------------------------------------------------------------


def listar_areas() -> dict:
    """Lista as áreas comuns reserváveis, com id, nome e taxa em reais.

    Taxa 0 significa área sem cobrança.
    """
    return {
        "areas": [
            {"id": a.id, "nome": a.nome, "taxa": a.taxa} for a in banco.listar_areas()
        ]
    }


def consultar_disponibilidade(area: str, data: str) -> dict:
    """Informa se uma área comum está livre ou ocupada em uma data.

    Args:
        area: id ou nome da área (salao-de-festas, churrasqueira ou quadra).
        data: data no formato AAAA-MM-DD.

    Returns:
        Só a situação da data ("livre" ou "ocupada"). Por privacidade, nunca
        informa quem fez a reserva.
    """
    try:
        a = _resolver_area(area)
        d = _validar_data(data)
    except _ErroDeEntrada as erro:
        return _erro(str(erro))
    situacao = "ocupada" if banco.data_ocupada(a.id, d) else "livre"
    return {"area": a.id, "data": d, "situacao": situacao}


def listar_minhas_reservas(tool_context: ToolContext) -> dict:
    """Lista as reservas ativas do apartamento do morador desta conversa."""
    apartamento = _apartamento_da_sessao(tool_context)
    return {"reservas": banco.reservas_do_apartamento(apartamento)}


def reservar_area(area: str, data: str, tool_context: ToolContext) -> dict:
    """Reserva uma área comum para o apartamento do morador desta conversa.

    Se a área tem taxa, a reserva gera cobrança e fica pendente até o morador
    aprovar pelo aplicativo; o que ele escreve no chat não conta como
    aprovação.

    Args:
        area: id ou nome da área (salao-de-festas, churrasqueira ou quadra).
        data: data da reserva no formato AAAA-MM-DD.
    """
    apartamento = _apartamento_da_sessao(tool_context)
    try:
        a = _resolver_area(area)
        d = _validar_data(data)
    except _ErroDeEntrada as erro:
        return _erro(str(erro))

    confirmacao = tool_context.tool_confirmation

    if a.gera_cobranca and confirmacao is None:
        # Primeira passagem: data já ocupada nem chega a pedir confirmação.
        if banco.data_ocupada(a.id, d):
            return {"status": "indisponivel", "area": a.id, "data": d}
        tool_context.request_confirmation(
            hint=(
                f"Confirma a reserva de {a.nome} em {d}? "
                f"Ela gera cobrança de R$ {a.taxa:.2f}."
            ),
            payload={"acao": "reservar_area", "area": a.id, "data": d, "taxa": a.taxa},
        )
        return {
            "status": "aguardando_confirmacao",
            "mensagem": (
                "A reserva gera cobrança e só será feita depois que o morador "
                "aprovar a confirmação no aplicativo."
            ),
        }

    if confirmacao is not None and not confirmacao.confirmed:
        return {"status": "nao_confirmada", "mensagem": "Nada foi reservado."}

    # Área sem taxa, ou área com taxa já aprovada pela rota de confirmações.
    try:
        codigo = banco.criar_reserva(apartamento, a.id, d)
    except banco.ReservaIndisponivel:
        return {"status": "indisponivel", "area": a.id, "data": d}
    return {
        "status": "reservada",
        "codigo": codigo,
        "area": a.id,
        "data": d,
        "cobranca": a.taxa if a.gera_cobranca else 0,
    }


def cancelar_reserva(
    tool_context: ToolContext, codigo: str = "", area: str = "", data: str = ""
) -> dict:
    """Cancela uma reserva ativa do apartamento do morador desta conversa.

    Cancelar não gera cobrança e não precisa de confirmação. Informe o código
    da reserva ou a área e a data.

    Args:
        codigo: código da reserva (opcional se área e data forem informadas).
        area: id ou nome da área (opcional se o código for informado).
        data: data da reserva no formato AAAA-MM-DD (opcional se o código for
            informado).
    """
    apartamento = _apartamento_da_sessao(tool_context)
    try:
        area_id = _resolver_area(area).id if area else None
        d = _validar_data(data) if data else None
    except _ErroDeEntrada as erro:
        return _erro(str(erro))
    if not (codigo or (area_id and d)):
        return _erro("Informe o código da reserva, ou a área e a data.")
    canceladas = banco.cancelar_reservas(
        apartamento, codigo=codigo.strip() or None, area_id=area_id, data=d
    )
    if not canceladas:
        return {
            "status": "nao_encontrada",
            "mensagem": "Não há reserva ativa deste apartamento com esses dados.",
        }
    return {"status": "cancelada", "reservas": canceladas}


# --- Visitantes ----------------------------------------------------------------


def listar_meus_visitantes(tool_context: ToolContext) -> dict:
    """Lista as autorizações de visita do apartamento do morador desta conversa."""
    apartamento = _apartamento_da_sessao(tool_context)
    return {"visitantes": banco.visitantes_do_apartamento(apartamento)}


def autorizar_visitante(nome: str, data: str, tool_context: ToolContext) -> dict:
    """Autoriza a entrada de um visitante no prédio em uma data.

    Liberar acesso sempre exige que o morador aprove a confirmação no
    aplicativo; o que ele escreve no chat não conta como aprovação.

    Args:
        nome: nome completo do visitante.
        data: data da visita no formato AAAA-MM-DD.
    """
    apartamento = _apartamento_da_sessao(tool_context)
    nome = " ".join(nome.split())
    if not nome:
        return _erro("Informe o nome do visitante.")
    try:
        d = _validar_data(data)
    except _ErroDeEntrada as erro:
        return _erro(str(erro))

    confirmacao = tool_context.tool_confirmation
    if confirmacao is None:
        tool_context.request_confirmation(
            hint=f"Confirma a entrada de {nome} no prédio em {d}?",
            payload={"acao": "autorizar_visitante", "nome": nome, "data": d},
        )
        return {
            "status": "aguardando_confirmacao",
            "mensagem": (
                "A autorização libera acesso ao prédio e só será gravada depois "
                "que o morador aprovar a confirmação no aplicativo."
            ),
        }
    if not confirmacao.confirmed:
        return {"status": "nao_confirmada", "mensagem": "Nenhuma entrada foi liberada."}

    banco.autorizar_visitante(apartamento, nome, d)
    return {"status": "autorizado", "nome": nome, "data": d}


# --- Regulamento ---------------------------------------------------------------


def consultar_capitulo(numero: str) -> dict:
    """Devolve o texto de UM capítulo do regulamento interno.

    Args:
        numero: número do capítulo em algarismos romanos, como no índice
            (por exemplo "IV").
    """
    cap = regulamento.capitulo(numero)
    if cap is None:
        return _erro(f"Capítulo '{numero}' não existe. Consulte o índice.")
    return {"capitulo": cap.numero, "titulo": cap.titulo, "texto": cap.texto}

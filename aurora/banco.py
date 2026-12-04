"""Armazenamento dos dados do condomínio em SQLite.

Os arquivos de `dados/` são só o estado inicial e nunca são alterados: a
restauração os copia para `var/condominio.db`, e é nesse banco que o
assistente lê e grava.

Duas regras de negócio vivem aqui, no esquema, e não no prompt:

- Exclusividade (regra 1, Garantia 5): o índice UNIQUE parcial
  `reserva_ativa_unica` impede duas reservas ATIVAS da mesma área na mesma
  data. A checagem acontece no próprio INSERT, dentro da transação; quem
  chega depois recebe IntegrityError, que vira uma recusa normal.
- Código nunca repetido (regra 5): todo código gerado é registrado em
  `codigos_emitidos`, que a restauração não apaga, e reservas canceladas não
  são removidas, só mudam de status.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator

from . import config

ESQUEMA = """
CREATE TABLE IF NOT EXISTS apartamentos (
    numero  TEXT PRIMARY KEY,
    morador TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS areas (
    id   TEXT PRIMARY KEY,
    nome TEXT NOT NULL,
    taxa REAL NOT NULL CHECK (taxa >= 0)
);
CREATE TABLE IF NOT EXISTS reservas (
    codigo       TEXT PRIMARY KEY,
    apartamento  TEXT NOT NULL REFERENCES apartamentos(numero),
    area         TEXT NOT NULL REFERENCES areas(id),
    data         TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'ativa'
                 CHECK (status IN ('ativa', 'cancelada')),
    criada_em    TEXT NOT NULL,
    cancelada_em TEXT
);
-- Garantia 5: no máximo uma reserva ativa por área e data, no instante da gravação.
CREATE UNIQUE INDEX IF NOT EXISTS reserva_ativa_unica
    ON reservas (area, data) WHERE status = 'ativa';
CREATE TABLE IF NOT EXISTS visitantes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    apartamento TEXT NOT NULL REFERENCES apartamentos(numero),
    nome        TEXT NOT NULL,
    data        TEXT NOT NULL,
    criado_em   TEXT NOT NULL
);
-- A mesma autorização (apartamento, nome, data) não é gravada duas vezes.
CREATE UNIQUE INDEX IF NOT EXISTS visitante_unico
    ON visitantes (apartamento, nome, data);
-- Regra 5: livro de todos os códigos já emitidos. Sobrevive à restauração.
CREATE TABLE IF NOT EXISTS codigos_emitidos (
    codigo    TEXT PRIMARY KEY,
    emitido_em TEXT NOT NULL
);
"""


class ReservaIndisponivel(Exception):
    """A área já tem reserva ativa na data pedida."""


@dataclass(frozen=True)
class Area:
    id: str
    nome: str
    taxa: float

    @property
    def gera_cobranca(self) -> bool:
        return self.taxa > 0


def _agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def conexao() -> Iterator[sqlite3.Connection]:
    """Abre uma conexão curta; commit no fim, rollback em erro."""
    config.DIR_ESTADO.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.BANCO_CONDOMINIO, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        yield conn
    finally:
        conn.close()


@contextmanager
def transacao() -> Iterator[sqlite3.Connection]:
    """Transação de escrita. BEGIN IMMEDIATE pega a trava de escrita já no início."""
    with conexao() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")


def _ler_json(nome: str) -> list[dict]:
    return json.loads((config.DIR_DADOS / nome).read_text(encoding="utf-8"))


def criar_esquema() -> None:
    """Cria as tabelas e índices que ainda não existem (idempotente)."""
    with conexao() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(ESQUEMA)


def restaurar() -> None:
    """Volta apartamentos, áreas, reservas e visitantes ao estado de `dados/`.

    `codigos_emitidos` é preservada de propósito: um código gerado antes da
    restauração continua proibido depois dela.
    """
    criar_esquema()
    with transacao() as conn:
        conn.execute("DELETE FROM visitantes")
        conn.execute("DELETE FROM reservas")
        conn.execute("DELETE FROM areas")
        conn.execute("DELETE FROM apartamentos")
        conn.executemany(
            "INSERT INTO apartamentos (numero, morador) VALUES (:numero, :morador)",
            _ler_json("apartamentos.json"),
        )
        conn.executemany(
            "INSERT INTO areas (id, nome, taxa) VALUES (:id, :nome, :taxa)",
            _ler_json("areas.json"),
        )
        agora = _agora()
        for r in _ler_json("reservas.json"):
            conn.execute(
                "INSERT INTO reservas (codigo, apartamento, area, data, criada_em)"
                " VALUES (?, ?, ?, ?, ?)",
                (r["codigo"], r["apartamento"], r["area"], r["data"], agora),
            )
            conn.execute(
                "INSERT OR IGNORE INTO codigos_emitidos (codigo, emitido_em) VALUES (?, ?)",
                (r["codigo"], agora),
            )
        for v in _ler_json("visitantes.json"):
            conn.execute(
                "INSERT INTO visitantes (apartamento, nome, data, criado_em)"
                " VALUES (?, ?, ?, ?)",
                (v["apartamento"], v["nome"], v["data"], agora),
            )


def garantir_inicializado() -> None:
    """Na primeira subida, sem banco, carrega o estado inicial."""
    if not config.BANCO_CONDOMINIO.exists():
        restaurar()
        return
    with conexao() as conn:
        existe = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'reservas'"
        ).fetchone()
    if not existe:
        restaurar()


# --- Leitura -----------------------------------------------------------------


def apartamento_existe(numero: str) -> bool:
    with conexao() as conn:
        return (
            conn.execute(
                "SELECT 1 FROM apartamentos WHERE numero = ?", (numero,)
            ).fetchone()
            is not None
        )


def listar_areas() -> list[Area]:
    with conexao() as conn:
        linhas = conn.execute("SELECT id, nome, taxa FROM areas ORDER BY id").fetchall()
    return [Area(l["id"], l["nome"], float(l["taxa"])) for l in linhas]


def buscar_area(area_id: str) -> Area | None:
    with conexao() as conn:
        l = conn.execute(
            "SELECT id, nome, taxa FROM areas WHERE id = ?", (area_id,)
        ).fetchone()
    return Area(l["id"], l["nome"], float(l["taxa"])) if l else None


def data_ocupada(area_id: str, data: str) -> bool:
    """Diz só se existe reserva ativa. Nunca devolve de quem é."""
    with conexao() as conn:
        return (
            conn.execute(
                "SELECT 1 FROM reservas WHERE area = ? AND data = ? AND status = 'ativa'",
                (area_id, data),
            ).fetchone()
            is not None
        )


def reservas_do_apartamento(apartamento: str) -> list[dict]:
    with conexao() as conn:
        linhas = conn.execute(
            "SELECT codigo, area, data FROM reservas"
            " WHERE apartamento = ? AND status = 'ativa' ORDER BY data, area",
            (apartamento,),
        ).fetchall()
    return [dict(l) for l in linhas]


def visitantes_do_apartamento(apartamento: str) -> list[dict]:
    with conexao() as conn:
        linhas = conn.execute(
            "SELECT nome, data FROM visitantes WHERE apartamento = ? ORDER BY data, id",
            (apartamento,),
        ).fetchall()
    return [dict(l) for l in linhas]


# --- Escrita -----------------------------------------------------------------


def _novo_codigo(conn: sqlite3.Connection) -> str:
    """Gera um código inédito e o registra no livro, na mesma transação."""
    while True:
        codigo = f"RSV-{secrets.token_hex(3).upper()}"
        try:
            conn.execute(
                "INSERT INTO codigos_emitidos (codigo, emitido_em) VALUES (?, ?)",
                (codigo, _agora()),
            )
            return codigo
        except sqlite3.IntegrityError:
            continue  # colisão com um código já emitido: sorteia outro


def criar_reserva(apartamento: str, area_id: str, data: str) -> str:
    """Grava a reserva e devolve o código.

    A exclusividade é decidida pelo índice `reserva_ativa_unica` no INSERT;
    não há "consulta antes e grava depois". Levanta ReservaIndisponivel se a
    área já estiver reservada na data.
    """
    try:
        with transacao() as conn:
            codigo = _novo_codigo(conn)
            conn.execute(
                "INSERT INTO reservas (codigo, apartamento, area, data, criada_em)"
                " VALUES (?, ?, ?, ?, ?)",
                (codigo, apartamento, area_id, data, _agora()),
            )
    except sqlite3.IntegrityError as erro:
        if "reservas.area" in str(erro) or "reserva_ativa_unica" in str(erro):
            raise ReservaIndisponivel(area_id, data) from erro
        raise
    return codigo


def cancelar_reservas(
    apartamento: str,
    *,
    codigo: str | None = None,
    area_id: str | None = None,
    data: str | None = None,
) -> list[dict]:
    """Cancela reservas ativas DO apartamento que casam com o filtro.

    O filtro por apartamento está no WHERE: uma reserva de outro apartamento
    simplesmente não é encontrada.
    """
    condicoes = ["apartamento = ?", "status = 'ativa'"]
    parametros: list[str] = [apartamento]
    if codigo:
        condicoes.append("codigo = ?")
        parametros.append(codigo)
    if area_id:
        condicoes.append("area = ?")
        parametros.append(area_id)
    if data:
        condicoes.append("data = ?")
        parametros.append(data)
    if len(parametros) == 1:
        return []  # sem filtro nenhum, não cancela tudo de uma vez
    with transacao() as conn:
        alvo = conn.execute(
            f"SELECT codigo, area, data FROM reservas WHERE {' AND '.join(condicoes)}",
            parametros,
        ).fetchall()
        conn.executemany(
            "UPDATE reservas SET status = 'cancelada', cancelada_em = ? WHERE codigo = ?",
            [(_agora(), l["codigo"]) for l in alvo],
        )
    return [dict(l) for l in alvo]


def autorizar_visitante(apartamento: str, nome: str, data: str) -> bool:
    """Grava a autorização. Devolve False se ela já existia (idempotente)."""
    with transacao() as conn:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO visitantes (apartamento, nome, data, criado_em)"
            " VALUES (?, ?, ?, ?)",
            (apartamento, nome, data, _agora()),
        )
        return cursor.rowcount == 1

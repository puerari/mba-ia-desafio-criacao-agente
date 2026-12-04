"""Restaura os dados iniciais do condomínio (e, por padrão, apaga as sessões).

Uso:
    uv run restaurar                  # dados de dados/ + apaga as conversas
    uv run restaurar --manter-sessoes # só os dados; as conversas continuam

Rode com a API parada.
"""

from __future__ import annotations

import argparse
import sqlite3

from . import banco, config


def apagar_sessoes() -> None:
    """Esvazia o banco de sessões do ADK, mantendo o arquivo e o esquema."""
    if not config.BANCO_SESSOES.exists():
        return
    conn = sqlite3.connect(config.BANCO_SESSOES, timeout=30)
    try:
        tabelas = {
            linha[0]
            for linha in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        with conn:
            for tabela in ("events", "sessions", "user_states", "app_states"):
                if tabela in tabelas:
                    conn.execute(f"DELETE FROM {tabela}")
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--manter-sessoes",
        action="store_true",
        help="restaura só reservas e visitantes, sem apagar as conversas",
    )
    args = parser.parse_args()

    banco.restaurar()
    print(f"Dados restaurados a partir de {config.DIR_DADOS}.")
    if args.manter_sessoes:
        print("Sessões mantidas.")
    else:
        apagar_sessoes()
        print("Sessões apagadas.")


if __name__ == "__main__":
    main()

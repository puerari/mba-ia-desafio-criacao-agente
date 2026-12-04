"""Acesso ao regulamento por capítulo (Garantia 4).

O regulamento nunca é carregado inteiro: o especialista recebe nas
instruções só o índice (números e títulos) e busca, por tool, o texto de um
único capítulo por vez.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from . import config

_TITULO = re.compile(r"^## Capítulo ([IVXLC]+): (.+)$", re.MULTILINE)


@dataclass(frozen=True)
class Capitulo:
    numero: str  # algarismo romano, como no documento
    titulo: str
    texto: str


@lru_cache(maxsize=1)
def capitulos() -> tuple[Capitulo, ...]:
    conteudo = config.ARQUIVO_REGULAMENTO.read_text(encoding="utf-8")
    marcas = list(_TITULO.finditer(conteudo))
    resultado = []
    for i, marca in enumerate(marcas):
        fim = marcas[i + 1].start() if i + 1 < len(marcas) else len(conteudo)
        resultado.append(
            Capitulo(
                numero=marca.group(1),
                titulo=marca.group(2).strip(),
                texto=conteudo[marca.start() : fim].strip(),
            )
        )
    return tuple(resultado)


def indice() -> str:
    """Só números e títulos, uma linha por capítulo."""
    return "\n".join(f"- Capítulo {c.numero}: {c.titulo}" for c in capitulos())


def capitulo(numero: str) -> Capitulo | None:
    alvo = numero.strip().upper().removeprefix("CAPÍTULO").removeprefix("CAPITULO").strip()
    return next((c for c in capitulos() if c.numero == alvo), None)

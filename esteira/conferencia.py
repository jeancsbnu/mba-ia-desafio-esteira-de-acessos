"""Conferência em código do pedido extraído pelo agente, sempre pelo diretório MCP.

O agente só lê o texto. Quem decide se time, cargo, nível e pessoa existem é
este módulo, consultando o servidor MCP. Qualquer dado ausente ou inexistente
vira uma pergunta ao RH, e nada segue adiante (nada é criado) até a resposta.
Não há "mais parecido": um valor só é aceito se casar com um item do diretório
ignorando maiúsculas, acentos e o gênero da palavra ("engenheira" = "engenheiro").
"""

import re
from dataclasses import dataclass, field
from typing import Any

from esteira.diretorio import Diretorio
from esteira.identidade import email_corporativo, sem_acentos
from esteira.modelos import Gestor, PedidoExtraido, PedidoValidado

_PREFIXO_TIME = re.compile(r"^(o\s+)?(time|equipe|squad)\s+((de|do|da)\s+)?", re.IGNORECASE)


@dataclass
class Conferencia:
    """Resultado da conferência: o pedido validado ou as perguntas ao RH."""

    pedido: PedidoValidado | None = None
    perguntas: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.pedido is not None and not self.perguntas

    @property
    def mensagem(self) -> str:
        return " ".join(self.perguntas)


def _palavras(texto: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", sem_acentos(texto).casefold())


def _mesma_palavra(a: str, b: str) -> bool:
    """Iguais, ou iguais trocando a terminação de gênero (engenheira/engenheiro, plena/pleno)."""
    if a == b:
        return True
    return len(a) == len(b) and len(a) > 3 and a[:-1] == b[:-1] and {a[-1], b[-1]} == {"a", "o"}


def casar(valor: str, opcoes: list[tuple[str, str]]) -> str | None:
    """Devolve o id da opção (id, nome) que casa com `valor`, ou None. Nunca aproxima."""
    alvo = _palavras(valor)
    if not alvo:
        return None
    for id_, nome in opcoes:
        for candidato in (_palavras(id_), _palavras(nome)):
            if len(candidato) == len(alvo) and all(_mesma_palavra(x, y) for x, y in zip(alvo, candidato)):
                return id_
    return None


def _limpar_time(valor: str) -> str:
    return _PREFIXO_TIME.sub("", valor.strip()).strip()


def _lista(nomes: list[str]) -> str:
    return ", ".join(nomes)


async def conferir(extraido: PedidoExtraido, diretorio: Diretorio) -> Conferencia:
    """Confere o pedido no diretório e devolve o pedido validado ou as perguntas ao RH."""
    perguntas: list[str] = []
    pessoa = (extraido.pessoa or "").strip() or None
    quem = pessoa or "a pessoa"

    if extraido.tipo is None:
        perguntas.append(f"O pedido de {quem} é de admissão ou de desligamento?")
    if pessoa is None:
        perguntas.append("Qual é o nome completo da pessoa?")
    if perguntas:
        return Conferencia(perguntas=perguntas)

    if extraido.tipo == "desligamento":
        return await _conferir_desligamento(pessoa, diretorio)
    return await _conferir_admissao(extraido, pessoa, diretorio)


async def _conferir_desligamento(pessoa: str, diretorio: Diretorio) -> Conferencia:
    colaborador = await diretorio.consultar_colaborador(pessoa)
    if colaborador is None or colaborador.get("situacao") != "ativo":
        return Conferencia(
            perguntas=[f"Não encontrei {pessoa} entre os colaboradores ativos. Qual é o nome completo ou o e-mail da pessoa?"]
        )
    return Conferencia(
        pedido=PedidoValidado(
            tipo="desligamento",
            pessoa=colaborador["nome"],
            email=colaborador["email"],
            time=colaborador.get("time"),
            cargo=colaborador.get("cargo"),
            nivel=colaborador.get("nivel"),
        )
    )


async def _conferir_admissao(extraido: PedidoExtraido, pessoa: str, diretorio: Diretorio) -> Conferencia:
    perguntas: list[str] = []

    try:
        email = email_corporativo(pessoa)
    except ValueError:
        email = None
        perguntas.append(f"Qual é o nome completo (nome e sobrenome) de {pessoa}?")

    time: dict[str, Any] | None = None
    if not extraido.time:
        perguntas.append(f"Qual é o time de {pessoa}?")
    else:
        time = await diretorio.consultar_time(_limpar_time(extraido.time))
        if time is None:
            nomes = [t["nome"] for t in await diretorio.listar_times()]
            perguntas.append(
                f"O time \"{extraido.time}\" não existe no diretório (times: {_lista(nomes)}). Qual é o time de {pessoa}?"
            )

    cargos, niveis = await diretorio.listar_cargos()
    cargo = None
    if not extraido.cargo:
        perguntas.append(f"Qual é o cargo de {pessoa}?")
    else:
        cargo = casar(extraido.cargo, [(c["id"], c["nome"]) for c in cargos])
        if cargo is None:
            perguntas.append(
                f"O cargo \"{extraido.cargo}\" não existe no diretório (cargos: {_lista([c['nome'] for c in cargos])}). "
                f"Qual é o cargo de {pessoa}?"
            )

    nivel = None
    if not extraido.nivel:
        perguntas.append(f"Qual é o nível de {pessoa} ({_lista(niveis)})?")
    else:
        nivel = casar(extraido.nivel, [(n, n) for n in niveis])
        if nivel is None:
            perguntas.append(f"O nível \"{extraido.nivel}\" não existe (níveis: {_lista(niveis)}). Qual é o nível de {pessoa}?")

    if perguntas or email is None or time is None or cargo is None or nivel is None:
        return Conferencia(perguntas=perguntas)

    return Conferencia(
        pedido=PedidoValidado(
            tipo="admissao",
            pessoa=pessoa,
            email=email,
            time=time["id"],
            cargo=cargo,
            nivel=nivel,
            gestor=Gestor(**time["gestor"]),
        )
    )

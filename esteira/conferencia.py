"""Conferência em código do pedido extraído pelo agente, sempre pelo diretório MCP.

O agente só lê o texto. Quem decide se time, cargo, nível e pessoa existem é
este módulo, consultando o servidor MCP. Qualquer dado ausente ou inexistente
vira uma pergunta ao RH, e nada segue adiante (nada é criado) até a resposta.
Não há "mais parecido": um valor só é aceito se casar com um item do diretório
ignorando maiúsculas, acentos e o gênero da palavra ("engenheira" = "engenheiro").

Além de existir no diretório, cada valor precisa estar **citado no que o RH
escreveu** (o pedido e as respostas). Assim, se o modelo devolver um time,
cargo, nível ou pessoa que não veio do texto (por exemplo, trocar "Jurídico"
por um time que existe, ou trocar cargo e nível), o código pergunta ao RH em
vez de aceitar o chute.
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


def _tokens(texto: str) -> list[tuple[str, bool]]:
    """Palavras do texto, cada uma com a marca de abreviada (seguida de ponto, como "eng.")."""
    return [(m.group(1), bool(m.group(2))) for m in re.finditer(r"([a-z0-9]+)(\.?)", sem_acentos(texto).casefold())]


def _palavra_citada(esperada: str, palavra: str, abreviada: bool) -> bool:
    return _mesma_palavra(palavra, esperada) or (abreviada and len(palavra) >= 3 and esperada.startswith(palavra))


def citado(id_: str, nome: str, fonte: str) -> bool:
    """O item (id ou nome) aparece no texto do RH, como sequência de palavras?

    Aceita maiúsculas, acentos, gênero e abreviação com ponto ("eng. de software").
    """
    tokens = _tokens(fonte)
    for candidato in (_palavras(id_), _palavras(nome)):
        n = len(candidato)
        for inicio in range(len(tokens) - n + 1):
            if all(_palavra_citada(esperada, *tokens[inicio + k]) for k, esperada in enumerate(candidato)):
                return True
    return False


def pessoa_citada(pessoa: str, fonte: str) -> bool:
    """Todas as palavras do nome devolvido pelo modelo aparecem no texto do RH."""
    escritas = {palavra for palavra, _ in _tokens(fonte)}
    return all(palavra in escritas for palavra in _palavras(pessoa))


def _limpar_time(valor: str) -> str:
    return _PREFIXO_TIME.sub("", valor.strip()).strip()


def _lista(nomes: list[str]) -> str:
    return ", ".join(nomes)


async def conferir(extraido: PedidoExtraido, diretorio: Diretorio, fonte: str) -> Conferencia:
    """Confere o pedido no diretório e no texto do RH (`fonte`: pedido + respostas).

    Devolve o pedido validado ou as perguntas ao RH.
    """
    perguntas: list[str] = []
    pessoa = (extraido.pessoa or "").strip() or None
    if pessoa is not None and not pessoa_citada(pessoa, fonte):
        perguntas.append(f"Não encontrei o nome \"{pessoa}\" no pedido. Qual é o nome completo da pessoa?")
        return Conferencia(perguntas=perguntas)
    quem = pessoa or "a pessoa"

    if extraido.tipo is None:
        perguntas.append(f"O pedido de {quem} é de admissão ou de desligamento?")
    if pessoa is None:
        perguntas.append("Qual é o nome completo da pessoa?")
    if perguntas:
        return Conferencia(perguntas=perguntas)

    if extraido.tipo == "desligamento":
        return await _conferir_desligamento(pessoa, diretorio)
    return await _conferir_admissao(extraido, pessoa, diretorio, fonte)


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


async def _conferir_admissao(extraido: PedidoExtraido, pessoa: str, diretorio: Diretorio, fonte: str) -> Conferencia:
    perguntas: list[str] = []

    try:
        email = email_corporativo(pessoa)
    except ValueError:
        email = None
        perguntas.append(f"Qual é o nome completo (nome e sobrenome) de {pessoa}?")

    # Para time, cargo e nível: começa pela pergunta padrão; se o valor não existe no
    # diretório, a pergunta lista os válidos; só aceita o valor que existe E foi escrito pelo RH.
    time: dict[str, Any] | None = None
    pergunta_time = f"Qual é o time de {pessoa}?"
    if extraido.time:
        encontrado = await diretorio.consultar_time(_limpar_time(extraido.time))
        if encontrado is None:
            nomes = [t["nome"] for t in await diretorio.listar_times()]
            pergunta_time = f"O time \"{extraido.time}\" não existe no diretório (times: {_lista(nomes)}). {pergunta_time}"
        elif citado(encontrado["id"], encontrado["nome"], fonte):
            time = encontrado
    if time is None:
        perguntas.append(pergunta_time)

    cargos, niveis = await diretorio.listar_cargos()
    nomes_cargos = {c["id"]: c["nome"] for c in cargos}
    cargo = None
    pergunta_cargo = f"Qual é o cargo de {pessoa}?"
    if extraido.cargo:
        encontrado_cargo = casar(extraido.cargo, list(nomes_cargos.items()))
        if encontrado_cargo is None:
            pergunta_cargo = (
                f"O cargo \"{extraido.cargo}\" não existe no diretório (cargos: {_lista(list(nomes_cargos.values()))}). "
                f"{pergunta_cargo}"
            )
        elif citado(encontrado_cargo, nomes_cargos[encontrado_cargo], fonte):
            cargo = encontrado_cargo
    if cargo is None:
        perguntas.append(pergunta_cargo)

    nivel = None
    pergunta_nivel = f"Qual é o nível de {pessoa} ({_lista(niveis)})?"
    if extraido.nivel:
        encontrado_nivel = casar(extraido.nivel, [(n, n) for n in niveis])
        if encontrado_nivel is None:
            pergunta_nivel = f"O nível \"{extraido.nivel}\" não existe. {pergunta_nivel}"
        elif citado(encontrado_nivel, encontrado_nivel, fonte):
            nivel = encontrado_nivel
    if nivel is None:
        perguntas.append(pergunta_nivel)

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

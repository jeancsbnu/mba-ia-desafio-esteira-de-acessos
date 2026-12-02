"""Garantia 1: a lista de acessos sai de `dados/politica.json`, aplicada em código.

O modelo nunca escolhe, acrescenta ou remove acesso. Este módulo recebe time e
nível já conferidos no diretório e devolve exatamente o que a política manda:
a soma dos blocos `todos`, `por_time[time]` e `por_nivel[nivel]`, sem repetir,
com os itens do bloco `sensiveis` marcados.
"""

import json
from functools import lru_cache
from typing import Any

from esteira.config import CAMINHO_POLITICA
from esteira.modelos import Acesso, PlanoAcessos, Sistema

# Campo da política -> sistema que o atende.
CAMPOS: dict[str, Sistema] = {
    "times_github": "github",
    "canais": "chat",
    "papeis_nuvem": "nuvem",
}


@lru_cache(maxsize=1)
def carregar_politica() -> dict[str, Any]:
    with CAMINHO_POLITICA.open(encoding="utf-8") as arquivo:
        return json.load(arquivo)


def _sem_repetir(itens: list[str]) -> list[str]:
    return list(dict.fromkeys(itens))


def calcular_plano(email: str, time: str, nivel: str, politica: dict[str, Any] | None = None) -> PlanoAcessos:
    """Aplica a política a um time e um nível e devolve o plano de acessos da pessoa."""
    politica = politica if politica is not None else carregar_politica()
    if time not in politica.get("por_time", {}):
        raise ValueError(f"time sem bloco na política: {time}")
    if nivel not in politica.get("por_nivel", {}):
        raise ValueError(f"nível sem bloco na política: {nivel}")

    camadas = (politica.get("todos", {}), politica["por_time"][time], politica["por_nivel"][nivel])
    sensiveis = politica.get("sensiveis", {})

    acessos: list[Acesso] = []
    if any(camada.get("email", False) for camada in camadas):
        acessos.append(Acesso(sistema="email", recurso=email, sensivel=bool(sensiveis.get("email", False))))
    for campo, sistema in CAMPOS.items():
        for recurso in _sem_repetir([item for camada in camadas for item in camada.get(campo, [])]):
            acessos.append(Acesso(sistema=sistema, recurso=recurso, sensivel=recurso in sensiveis.get(campo, [])))
    return PlanoAcessos(email=email, time=time, nivel=nivel, acessos=acessos)


def alvos_de_revogacao(politica: dict[str, Any] | None = None) -> dict[Sistema, list[str]]:
    """Times do GitHub e canais que aparecem em qualquer bloco da política (Garantia 5).

    O desligamento confere cada um deles, inclusive os sensíveis. Os papéis da
    nuvem não entram aqui porque a nuvem lista as atribuições por e-mail.
    """
    politica = politica if politica is not None else carregar_politica()
    blocos: list[dict[str, Any]] = [politica.get("todos", {}), politica.get("sensiveis", {})]
    blocos += list(politica.get("por_time", {}).values())
    blocos += list(politica.get("por_nivel", {}).values())
    return {
        "github": _sem_repetir([t for bloco in blocos for t in bloco.get("times_github", [])]),
        "chat": _sem_repetir([c for bloco in blocos for c in bloco.get("canais", [])]),
    }

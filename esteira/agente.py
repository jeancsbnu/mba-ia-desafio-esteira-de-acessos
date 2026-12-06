"""O agente que lê o pedido do RH e devolve um pedido estruturado (Requisito 1).

O agente só lê o texto: devolve tipo, pessoa, time, cargo e nível no formato de
`PedidoExtraido` (output schema). Ele recebe na mensagem a lista do diretório,
obtida pelo servidor MCP, para devolver ids quando o texto cita um item da
lista. Tudo o que ele devolve é conferido de novo em código no diretório
(`esteira/conferencia.py`) antes de qualquer acesso, então um erro do modelo
vira pergunta ao RH, nunca acesso errado. O agente não vê nem escolhe acessos.
"""

import asyncio
import logging
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner
from google.genai import types
from pydantic import ValidationError

from esteira.config import config
from esteira.diretorio import Catalogo
from esteira.modelos import PedidoExtraido

logger = logging.getLogger("esteira.agente")

NOME_AGENTE = "leitor_de_pedidos"
ESPERA_ANTES_DE_REPETIR = 2.0
TEMPO_LIMITE_MODELO = 90.0  # segundos por chamada ao modelo

INSTRUCAO = """\
Você lê pedidos do RH da Nimbus, escritos em português, e devolve o pedido
estruturado no formato JSON pedido. Você não decide acessos: só lê o texto.

Campos:
- tipo: "admissao" para entrada, contratação ou admissão; "desligamento" para
  saída, demissão, desligamento ou último dia. Nulo se o texto não deixar claro.
- pessoa: nome completo da pessoa, como escrito, sem artigos ou títulos
  ("da Carla Mendes" -> "Carla Mendes").
- time, cargo, nivel: só na admissão (no desligamento, deixe nulos).

Como preencher time, cargo e nível, usando a lista do diretório da mensagem:
- Se o texto cita claramente um item da lista, ignorando maiúsculas, acentos,
  gênero e abreviações óbvias ("engenheira" = "engenheiro", "plena" = "pleno",
  "sênior" = "senior", "eng. de software" = "engenheiro de software"),
  devolva o id desse item.
- Se o texto cita algo que NÃO está na lista, devolva exatamente como escrito
  (ex.: "Jurídico"). Nunca troque por um item parecido.
- Se o texto não cita, devolva nulo. Nunca deduza o time pelo cargo, o nível
  por datas, nem qualquer campo por suposição.

As respostas do RH completam ou corrigem o pedido original. Quando uma resposta
contradiz o pedido ou uma resposta anterior, vale a mais recente. Datas de
início ou de último dia não importam.
"""


class ErroInterpretacao(Exception):
    """Nenhum modelo devolveu um pedido estruturado válido."""


def criar_agente(modelo: str) -> LlmAgent:
    return LlmAgent(
        name=NOME_AGENTE,
        model=modelo,
        description="Lê o pedido do RH e devolve tipo, pessoa, time, cargo e nível.",
        instruction=INSTRUCAO,
        output_schema=PedidoExtraido,
        output_key="pedido_extraido",
        include_contents="none",
        generate_content_config=types.GenerateContentConfig(temperature=0),
    )


def montar_mensagem(texto: str, respostas: list[dict[str, str]], catalogo: Catalogo) -> str:
    """Mensagem ao agente: a lista do diretório, o pedido original e as respostas do RH."""
    times = "\n".join(f"- {t['id']} ({t['nome']})" for t in catalogo.times)
    cargos = "\n".join(f"- {c['id']} ({c['nome']})" for c in catalogo.cargos)
    niveis = "\n".join(f"- {n}" for n in catalogo.niveis)
    partes = [
        "Diretório da Nimbus (consultado pelo servidor MCP):",
        f"Times:\n{times}",
        f"Cargos:\n{cargos}",
        f"Níveis:\n{niveis}",
        "",
        f"Pedido do RH:\n{texto.strip()}",
    ]
    for i, item in enumerate(respostas, start=1):
        partes.append(f"\nPergunta {i} ao RH: {item['pergunta']}\nResposta {i} do RH: {item['resposta']}")
    return "\n".join(partes)


def _texto_final(eventos: list[Any]) -> str:
    textos = []
    for evento in eventos:
        if evento.author == NOME_AGENTE and evento.content and evento.content.parts:
            textos += [p.text for p in evento.content.parts if getattr(p, "text", None) and not getattr(p, "thought", False)]
    return "".join(textos[-1:]).strip()


async def _rodar(modelo: str, mensagem: str) -> PedidoExtraido:
    runner = InMemoryRunner(agent=criar_agente(modelo), app_name="leitor_de_pedidos")
    sessao = await runner.session_service.create_session(app_name="leitor_de_pedidos", user_id="rh")
    conteudo = types.Content(role="user", parts=[types.Part(text=mensagem)])

    async def coletar() -> list[Any]:
        return [e async for e in runner.run_async(user_id="rh", session_id=sessao.id, new_message=conteudo)]

    # Uma chamada pendurada não pode segurar o pedido (e a API) para sempre:
    # o tempo esgotado conta como falha do modelo (repete e depois usa o reserva).
    eventos = await asyncio.wait_for(coletar(), timeout=TEMPO_LIMITE_MODELO)
    texto = _texto_final(eventos)
    if not texto:
        raise ErroInterpretacao(f"{modelo} devolveu resposta vazia")
    return PedidoExtraido.model_validate_json(texto)


def modelos_configurados() -> list[str]:
    modelos = [m for m in (config.modelo, config.modelo_fallback) if m]
    if not modelos:
        raise ErroInterpretacao("defina ESTEIRA_MODELO no .env")
    return list(dict.fromkeys(modelos))


async def interpretar(texto: str, respostas: list[dict[str, str]], catalogo: Catalogo) -> PedidoExtraido:
    """Lê o pedido com o modelo principal; em falha ou resposta inválida, tenta de novo e depois o reserva.

    Levanta ErroInterpretacao se nenhum modelo devolver um pedido válido; o
    workflow nunca segue com dado inventado.
    """
    mensagem = montar_mensagem(texto, respostas, catalogo)
    erros = []
    for modelo in modelos_configurados():
        for tentativa in (1, 2):
            try:
                pedido = await _rodar(modelo, mensagem)
                logger.info("pedido extraído por %s: %s", modelo, pedido.model_dump())
                return pedido
            except (ErroInterpretacao, ValidationError, ValueError) as erro:
                erros.append(f"{modelo} (tentativa {tentativa}): {erro}")
                logger.warning("resposta inválida de %s: %s", modelo, erro)
            except Exception as erro:  # cota, modelo sobrecarregado (503) etc.
                erros.append(f"{modelo} (tentativa {tentativa}): {type(erro).__name__}: {erro}")
                logger.warning("falha ao chamar %s: %s", modelo, erro)
                if tentativa == 1:
                    await asyncio.sleep(ESPERA_ANTES_DE_REPETIR)  # sobrecarga costuma passar rápido
                    continue
                break  # segunda falha: passa para o modelo reserva
    raise ErroInterpretacao("; ".join(erros))

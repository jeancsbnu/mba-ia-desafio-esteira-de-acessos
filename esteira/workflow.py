"""O workflow da esteira de acessos (grafo do Google ADK).

    START -> receber -> interpretar_pedido (agente) -> conferir_pedido (código + MCP)
      conferir_pedido --perguntar--> perguntar_rh (RequestInput) -> registrar_resposta -> interpretar_pedido
      conferir_pedido --admissao---> planejar_admissao (política em código)
          -> provisionar_email | provisionar_github | provisionar_chat | provisionar_nuvem   (paralelo)
          -> aprovacao_gestor (RequestInput, só com sensíveis) -> provisionar_sensiveis
          -> juncao_admissao (JoinNode) -> concluir
      conferir_pedido --desligamento--> planejar_desligamento (inventário, só leituras)
          -> revogar_email | revogar_github | revogar_chat | revogar_nuvem                 (paralelo)
          -> juncao_desligamento (JoinNode) -> concluir

Onde fica cada garantia:
- G1: `planejar_admissao` chama `politica.calcular_plano`; o modelo nunca vê acesso.
- G2: só `provisionar_sensiveis` cria sensíveis, e só com `{"aprovado": true}` vindo
  do `RequestInput` de `aprovacao_gestor`. A pausa trava só esse ramo; os quatro
  ramos dos não sensíveis terminam antes. A sessão fica no `DatabaseSessionService`,
  então a espera sobrevive a um reinício da API.
- G3: os nós de sistema usam `ClienteSistemas`, que reconcilia antes de escrever.
- G4: os quatro sistemas são ramos paralelos do grafo, unidos por `JoinNode`.
- G5: `planejar_desligamento` + `revogar_*`, com repetição até o acesso sumir.

O estado da sessão guarda o pedido, o plano e, por sistema, o que já foi criado ou
revogado (chaves separadas por ramo, sem disputa entre ramos paralelos).
"""

import uuid
from typing import Any

from google.adk.apps import App, ResumabilityConfig
from google.adk.events import RequestInput
from google.adk.workflow import FunctionNode, JoinNode, RetryConfig, Workflow

from esteira.agente import ErroInterpretacao, interpretar
from esteira.conferencia import conferir
from esteira.config import config
from esteira.diretorio import Diretorio, ErroDiretorio
from esteira.modelos import SISTEMAS, Acesso, PedidoExtraido, PedidoValidado, PlanoAcessos, Sistema
from esteira.plugin import PluginTrilha
from esteira.politica import alvos_de_revogacao, calcular_plano
from esteira.sistemas import ClienteSistemas, ErroSistema, ResultadoAcesso
from esteira.trilha import trilha

NOME_APP = "esteira"

# O cliente já repete cada chamada até 8 vezes; esta é a rede de segurança do nó
# inteiro (seguro porque todo nó de sistema reconcilia antes de escrever).
REPETICAO_NO = RetryConfig(max_attempts=3, initial_delay=2.0, max_delay=10.0, exceptions=[ErroSistema])

# Leitura e conferência não têm efeito nos sistemas, então repetir é sempre seguro.
# Cobre sobrecarga passageira do modelo (depois do principal e do reserva) e do diretório MCP.
REPETICAO_LEITURA = RetryConfig(
    max_attempts=2, initial_delay=5.0, max_delay=10.0, exceptions=[ErroInterpretacao, ErroDiretorio]
)
REPETICAO_DIRETORIO = RetryConfig(max_attempts=3, initial_delay=2.0, max_delay=10.0, exceptions=[ErroDiretorio])


# Utilidades


def _anotar(ctx: Any, etapa: str, detalhe: Any = None) -> None:
    trilha.registrar(ctx.state["pedido_id"], etapa, detalhe)


def _cliente(ctx: Any) -> ClienteSistemas:
    pedido_id = ctx.state["pedido_id"]
    return ClienteSistemas(
        config.sistemas_url,
        ao_registrar=lambda chamada: trilha.registrar(pedido_id, "chamada_sistema", chamada),
    )


def _resumo(resultados: list[ResultadoAcesso]) -> list[dict[str, Any]]:
    return [{"acesso": r.identificador, "resultado": r.resultado, "tentativas": r.tentativas} for r in resultados]


def acessos_do_estado(estado: dict[str, Any]) -> dict[str, list[str]]:
    """Monta `criados` e `revogados` a partir do que cada ramo já concluiu."""
    criados = [a for chave in [*(f"criados_{s}" for s in SISTEMAS), "criados_sensiveis"] for a in estado.get(chave, [])]
    revogados = [a for chave in (f"revogados_{s}" for s in SISTEMAS) for a in estado.get(chave, [])]
    return {"criados": criados, "revogados": revogados}


def _novo_id_pendencia() -> str:
    return f"pend-{uuid.uuid4().hex[:12]}"


# Leitura e conferência do pedido


async def receber(ctx, node_input: str) -> None:
    ctx.state["texto"] = node_input
    ctx.state["respostas"] = []
    _anotar(ctx, "pedido_recebido", {"texto": node_input})


async def interpretar_pedido(ctx) -> dict[str, Any]:
    """O único nó com modelo: transforma o texto (e as respostas do RH) em PedidoExtraido."""
    async with Diretorio() as diretorio:
        catalogo = await diretorio.catalogo()
    extraido = await interpretar(ctx.state["texto"], ctx.state.get("respostas", []), catalogo)
    ctx.state["pedido_extraido"] = extraido.model_dump()
    _anotar(ctx, "pedido_extraido", extraido.model_dump())
    return extraido.model_dump()


async def conferir_pedido(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    """Confere no diretório (MCP) e decide a rota: perguntar ao RH, admitir ou desligar."""
    extraido = PedidoExtraido.model_validate(node_input)
    # Só o que o RH escreveu (pedido + respostas), sem as perguntas, que listam os itens válidos.
    fonte = "\n".join([ctx.state["texto"], *(r["resposta"] for r in ctx.state.get("respostas", []))])
    async with Diretorio() as diretorio:
        conferencia = await conferir(extraido, diretorio, fonte)

    if not conferencia.ok:
        pendencia = {"pendencia_id": _novo_id_pendencia(), "mensagem": conferencia.mensagem}
        ctx.state["pergunta_atual"] = conferencia.mensagem
        _anotar(ctx, "pergunta_rh", pendencia)
        ctx.route = "perguntar"
        return pendencia

    pedido = conferencia.pedido
    ctx.state["pedido"] = pedido.model_dump()
    ctx.state["pedido_resumo"] = pedido.resumo()
    _anotar(ctx, "pedido_validado", pedido.model_dump())
    ctx.route = pedido.tipo
    return pedido.model_dump()


async def perguntar_rh(ctx, node_input: dict[str, Any]):
    """Pausa o fluxo até o RH responder pela API. A resposta vira a saída deste nó."""
    yield RequestInput(
        interrupt_id=node_input["pendencia_id"],
        message=node_input["mensagem"],
        payload={"tipo": "dado_faltante"},
    )


async def registrar_resposta(ctx, node_input: Any) -> None:
    texto = node_input.get("texto") if isinstance(node_input, dict) else str(node_input)
    item = {"pergunta": ctx.state.get("pergunta_atual", ""), "resposta": str(texto or "")}
    ctx.state["respostas"] = [*ctx.state.get("respostas", []), item]
    _anotar(ctx, "resposta_rh", item)


# Admissão


async def planejar_admissao(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    """Garantia 1: a lista de acessos sai da política, em código."""
    pedido = PedidoValidado.model_validate(node_input)
    plano = calcular_plano(pedido.email, pedido.time, pedido.nivel)
    ctx.state["plano"] = plano.model_dump()
    _anotar(ctx, "politica_aplicada", {
        "email": plano.email,
        "nao_sensiveis": [a.identificador for a in plano.nao_sensiveis],
        "sensiveis": [a.identificador for a in plano.sensiveis],
    })
    return plano.model_dump()


def _no_provisionar(sistema: Sistema) -> FunctionNode:
    async def provisionar(ctx, node_input: dict[str, Any]) -> list[dict[str, Any]]:
        plano = PlanoAcessos.model_validate(node_input)
        acessos = plano.do_sistema(sistema, sensiveis=False)
        async with _cliente(ctx) as cliente:
            resultados = await cliente.provisionar(plano.email, acessos)
        # Todos os acessos do plano, inclusive os `ja_existia`: admitir quem já tem acesso está
        # fora do escopo, então `ja_existia` só aparece quando este nó é repetido depois de criar
        # parte dos acessos na tentativa anterior, e esses também foram criados por este pedido.
        ctx.state[f"criados_{sistema}"] = [a.identificador for a in acessos]
        _anotar(ctx, "acessos_criados", {"sistema": sistema, "resultados": _resumo(resultados)})
        return _resumo(resultados)

    return FunctionNode(func=provisionar, name=f"provisionar_{sistema}", retry_config=REPETICAO_NO)


async def aprovacao_gestor(ctx, node_input: dict[str, Any]):
    """Garantia 2: sensíveis esperam o gestor do time. Sem sensíveis, segue direto."""
    plano = PlanoAcessos.model_validate(node_input)
    if not plano.sensiveis:
        yield {"aprovado": None}
        return
    pedido = PedidoValidado.model_validate(ctx.state["pedido"])
    sensiveis = [a.identificador for a in plano.sensiveis]
    gestor = pedido.gestor.model_dump() if pedido.gestor else None
    pendencia_id = _novo_id_pendencia()
    mensagem = (
        f"{pedido.gestor.nome if pedido.gestor else 'O gestor'}, gestor(a) do time {pedido.time}, "
        f"aprova os acessos sensíveis de {pedido.pessoa} ({', '.join(sensiveis)})?"
    )
    _anotar(ctx, "aprovacao_solicitada", {"pendencia_id": pendencia_id, "gestor": gestor, "acessos_sensiveis": sensiveis})
    yield RequestInput(
        interrupt_id=pendencia_id,
        message=mensagem,
        payload={"tipo": "aprovacao", "gestor": gestor, "acessos_sensiveis": sensiveis},
    )


async def provisionar_sensiveis(ctx, node_input: Any) -> dict[str, Any]:
    aprovado = node_input.get("aprovado") if isinstance(node_input, dict) else None
    if aprovado is None:  # o plano não tinha sensíveis
        ctx.state["criados_sensiveis"] = []
        return {"decisao": None}

    aprovado = aprovado is True
    pedido = PedidoValidado.model_validate(ctx.state["pedido"])
    decisao = {"aprovado": aprovado, "gestor": pedido.gestor.model_dump() if pedido.gestor else None}
    ctx.state["decisao_gestor"] = decisao
    _anotar(ctx, "decisao_gestor", decisao)
    if not aprovado:
        ctx.state["criados_sensiveis"] = []
        return {"decisao": decisao, "resultados": []}

    plano = PlanoAcessos.model_validate(ctx.state["plano"])
    async with _cliente(ctx) as cliente:
        resultados = await cliente.provisionar(plano.email, plano.sensiveis)
    ctx.state["criados_sensiveis"] = [a.identificador for a in plano.sensiveis]
    _anotar(ctx, "acessos_criados", {"sistema": "sensiveis", "resultados": _resumo(resultados)})
    return {"decisao": decisao, "resultados": _resumo(resultados)}


# Desligamento


async def planejar_desligamento(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    """Inventário do que a pessoa tem hoje (só leituras), antes de revogar."""
    pedido = PedidoValidado.model_validate(node_input)
    alvos = alvos_de_revogacao()
    async with _cliente(ctx) as cliente:
        atuais = await cliente.inventario(pedido.email, alvos["github"], alvos["chat"])
    ctx.state["inventario"] = [a.model_dump() for a in atuais]
    _anotar(ctx, "inventario", {"email": pedido.email, "acessos": [a.identificador for a in atuais]})
    return {"email": pedido.email, "alvos": alvos}


def _no_revogar(sistema: Sistema) -> FunctionNode:
    async def revogar(ctx, node_input: dict[str, Any]) -> list[dict[str, Any]]:
        email, alvos = node_input["email"], node_input["alvos"]
        async with _cliente(ctx) as cliente:
            if sistema == "email":
                resultados = await cliente.revogar_conta(email)
            elif sistema == "github":
                resultados = await cliente.revogar_github(email, alvos["github"])
            elif sistema == "chat":
                resultados = await cliente.revogar_chat(email, alvos["chat"])
            else:
                resultados = await cliente.revogar_nuvem(email)
        inventario = [Acesso.model_validate(a) for a in ctx.state.get("inventario", [])]
        ctx.state[f"revogados_{sistema}"] = [a.identificador for a in inventario if a.sistema == sistema]
        _anotar(ctx, "acessos_revogados", {"sistema": sistema, "resultados": _resumo(resultados)})
        return _resumo(resultados)

    return FunctionNode(func=revogar, name=f"revogar_{sistema}", retry_config=REPETICAO_NO)


# Fim


async def concluir(ctx, node_input: Any) -> dict[str, Any]:
    resultado = {
        "situacao": "concluido",
        "pedido": ctx.state.get("pedido_resumo"),
        "acessos": acessos_do_estado(ctx.state.to_dict() if hasattr(ctx.state, "to_dict") else dict(ctx.state)),
    }
    ctx.state["resultado"] = resultado
    _anotar(ctx, "concluido", resultado)
    return resultado


def criar_workflow() -> Workflow:
    interpretar_no = FunctionNode(func=interpretar_pedido, name="interpretar_pedido", retry_config=REPETICAO_LEITURA)
    conferir_no = FunctionNode(func=conferir_pedido, name="conferir_pedido", retry_config=REPETICAO_DIRETORIO)
    inventario_no = FunctionNode(func=planejar_desligamento, name="planejar_desligamento", retry_config=REPETICAO_NO)
    provisionar = [_no_provisionar(s) for s in SISTEMAS]
    revogar = [_no_revogar(s) for s in SISTEMAS]
    sensiveis = FunctionNode(func=provisionar_sensiveis, name="provisionar_sensiveis", retry_config=REPETICAO_NO)
    juncao_admissao = JoinNode(name="juncao_admissao")
    juncao_desligamento = JoinNode(name="juncao_desligamento")

    return Workflow(
        name="esteira_de_acessos",
        edges=[
            ("START", receber, interpretar_no, conferir_no),
            (conferir_no, {
                "perguntar": perguntar_rh,
                "admissao": planejar_admissao,
                "desligamento": inventario_no,
            }),
            (perguntar_rh, registrar_resposta, interpretar_no),
            # Admissão: quatro sistemas + aprovação em paralelo, depois a junção.
            (planejar_admissao, (*provisionar, aprovacao_gestor)),
            (aprovacao_gestor, sensiveis),
            *[(no, juncao_admissao) for no in (*provisionar, sensiveis)],
            (juncao_admissao, concluir),
            # Desligamento: quatro revogações em paralelo, depois a junção.
            (inventario_no, tuple(revogar)),
            *[(no, juncao_desligamento) for no in revogar],
            (juncao_desligamento, concluir),
        ],
    )


def criar_app() -> App:
    return App(
        name=NOME_APP,
        root_agent=criar_workflow(),
        plugins=[PluginTrilha()],
        resumability_config=ResumabilityConfig(is_resumable=True),
    )

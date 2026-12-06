"""Serviço da esteira: abre pedidos, responde pendências e consulta, rodando o workflow pelo Runner.

Cada chamada roda o workflow até ele concluir ou pausar esperando uma resposta
humana, e só então devolve. A situação é decidida a partir da sessão persistida
no `DatabaseSessionService`:

- erro no workflow -> `falhou` (com o motivo na trilha);
- um `adk_request_input` sem resposta na sessão -> `aguardando_resposta`;
- `resultado` no estado -> `concluido`.

A pendência em aberto fica no repositório de pedidos. Só ela pode ser
respondida; qualquer outro id (inclusive uma resposta repetida) é `409` e não
chama o Runner.
"""

import asyncio
import logging
import uuid
from typing import Any

from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService
from google.genai import types

from esteira.config import config
from esteira.modelos import FUNCAO_PEDIDO_DE_RESPOSTA
from esteira.repositorio import RegistroPedido, repositorio
from esteira.trilha import trilha
from esteira.workflow import NOME_APP, acessos_do_estado, criar_app

logger = logging.getLogger("esteira.servico")

USUARIO = "rh"
CAMPOS_PEDIDO = ("tipo", "pessoa", "time", "cargo", "nivel")


class PedidoNaoEncontrado(Exception):
    """404: o pedido não existe."""


class PendenciaInexistente(Exception):
    """409: não existe pendência com esse id nesse pedido."""


class RespostaInvalida(Exception):
    """422: a resposta não tem o formato que a pendência pede."""


def _normalizar_resposta(tipo: str, resposta: dict[str, Any]) -> dict[str, Any]:
    if tipo == "aprovacao":
        aprovado = resposta.get("aprovado")
        if not isinstance(aprovado, bool):
            raise RespostaInvalida('a pendência de aprovação espera {"aprovado": true} ou {"aprovado": false}')
        return {"aprovado": aprovado}
    texto = resposta.get("texto")
    if not isinstance(texto, str) or not texto.strip():
        raise RespostaInvalida('a pendência de dado faltante espera {"texto": "..."}')
    return {"texto": texto.strip()}


def _pendencia_em_aberto(eventos: list[Any]) -> dict[str, Any] | None:
    """O último `adk_request_input` da sessão que ainda não recebeu resposta."""
    respondidas = {
        resposta.id
        for evento in eventos
        for resposta in (evento.get_function_responses() or [])
        if resposta.name == FUNCAO_PEDIDO_DE_RESPOSTA
    }
    for evento in reversed(eventos):
        for chamada in evento.get_function_calls() or []:
            if chamada.name == FUNCAO_PEDIDO_DE_RESPOSTA and chamada.id not in respondidas:
                args = dict(chamada.args or {})
                payload = dict(args.get("payload") or {})
                pendencia = {"id": chamada.id, "tipo": payload.get("tipo", "dado_faltante"), "mensagem": args.get("message")}
                if pendencia["tipo"] == "aprovacao":
                    pendencia["gestor"] = payload.get("gestor")
                    pendencia["acessos_sensiveis"] = payload.get("acessos_sensiveis")
                return {"pendencia": pendencia, "invocation_id": evento.invocation_id}
    return None


def _pedido_do_estado(estado: dict[str, Any]) -> dict[str, Any] | None:
    """O pedido validado; enquanto há pergunta ao RH, o que o agente leu até aqui."""
    if estado.get("pedido_resumo"):
        return estado["pedido_resumo"]
    extraido = estado.get("pedido_extraido")
    return {campo: extraido.get(campo) for campo in CAMPOS_PEDIDO} if extraido else None


def resposta_do_pedido(registro: RegistroPedido) -> dict[str, Any]:
    """O objeto de cinco campos do contrato."""
    pendencia = None
    if registro.pendencia:
        pendencia = {chave: valor for chave, valor in registro.pendencia.items() if valor is not None}
    return {
        "pedido_id": registro.pedido_id,
        "situacao": registro.situacao,
        "pendencia": pendencia,
        "pedido": registro.pedido,
        "acessos": registro.acessos,
    }


class Esteira:
    def __init__(self) -> None:
        config.caminho_banco.parent.mkdir(parents=True, exist_ok=True)
        self._sessoes = DatabaseSessionService(db_url=config.url_sessoes)
        self._runner = Runner(app=criar_app(), session_service=self._sessoes)
        self._trava = asyncio.Lock()  # um pedido por vez: respostas repetidas não correm em paralelo
        for pedido_id in repositorio.marcar_interrompidos():
            trilha.registrar(pedido_id, "falhou", {"erro": "API reiniciada durante o processamento"})

    async def abrir(self, texto: str) -> RegistroPedido:
        async with self._trava:
            pedido_id = str(uuid.uuid4())
            sessao = await self._sessoes.create_session(
                app_name=NOME_APP, user_id=USUARIO, state={"pedido_id": pedido_id}
            )
            registro = RegistroPedido(pedido_id=pedido_id, session_id=sessao.id, texto=texto, situacao="processando")
            repositorio.salvar(registro)
            conteudo = types.Content(role="user", parts=[types.Part(text=texto)])
            return await self._executar(registro, conteudo, invocation_id=None)

    async def responder(self, pedido_id: str, pendencia_id: str, resposta: dict[str, Any]) -> RegistroPedido:
        async with self._trava:
            registro = self.consultar(pedido_id)
            pendencia = registro.pendencia
            if registro.situacao != "aguardando_resposta" or not pendencia or pendencia.get("id") != pendencia_id:
                raise PendenciaInexistente(f"não existe pendência {pendencia_id!r} em aberto no pedido {pedido_id}")
            normalizada = _normalizar_resposta(pendencia["tipo"], resposta)
            trilha.registrar(pedido_id, "resposta_recebida", {
                "pendencia_id": pendencia_id, "tipo": pendencia["tipo"], "resposta": normalizada,
            })
            parte = types.Part(
                function_response=types.FunctionResponse(
                    id=pendencia_id, name=FUNCAO_PEDIDO_DE_RESPOSTA, response=normalizada
                )
            )
            conteudo = types.Content(role="user", parts=[parte])
            return await self._executar(registro, conteudo, invocation_id=registro.invocation_id)

    def consultar(self, pedido_id: str) -> RegistroPedido:
        registro = repositorio.obter(pedido_id)
        if registro is None:
            raise PedidoNaoEncontrado(pedido_id)
        return registro

    def trilha(self, pedido_id: str) -> list[dict[str, Any]]:
        self.consultar(pedido_id)
        return trilha.listar(pedido_id)

    async def _executar(
        self, registro: RegistroPedido, conteudo: types.Content, invocation_id: str | None
    ) -> RegistroPedido:
        # A pendência sai do registro antes de rodar: uma segunda resposta igual já encontra 409.
        registro.situacao, registro.pendencia, registro.invocation_id = "processando", None, None
        repositorio.salvar(registro)

        erro = None
        try:
            async for _ in self._runner.run_async(
                user_id=USUARIO, session_id=registro.session_id, invocation_id=invocation_id, new_message=conteudo
            ):
                pass
        except Exception as excecao:  # erro de nó que esgotou as tentativas, modelo, diretório...
            erro = f"{type(excecao).__name__}: {excecao}"
            logger.exception("pedido %s falhou", registro.pedido_id)

        sessao = await self._sessoes.get_session(app_name=NOME_APP, user_id=USUARIO, session_id=registro.session_id)
        estado = dict(sessao.state) if sessao else {}
        aberta = _pendencia_em_aberto(sessao.events if sessao else [])
        registro.pedido = _pedido_do_estado(estado)
        registro.acessos = acessos_do_estado(estado)

        if erro is None and aberta:
            registro.situacao = "aguardando_resposta"
            registro.pendencia, registro.invocation_id = aberta["pendencia"], aberta["invocation_id"]
        elif erro is None and "resultado" in estado:
            registro.situacao = "concluido"
        else:
            registro.situacao = "falhou"
            registro.erro = erro or "o fluxo terminou sem conclusão e sem pendência"
            trilha.registrar(registro.pedido_id, "falhou", {"erro": registro.erro})

        repositorio.salvar(registro)
        return registro

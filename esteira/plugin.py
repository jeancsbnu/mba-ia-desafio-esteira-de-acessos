"""Plugin do ADK que completa a trilha de auditoria com o ciclo de vida de cada execução.

Os nós do workflow gravam o conteúdo de negócio (pedido extraído, perguntas,
decisão do gestor, cada chamada aos sistemas). O plugin enxerga o que acontece
em volta deles: o início e o fim de cada execução do Runner, cada pausa para
resposta humana e qualquer erro de nó. A saída do agente não chega ao plugin
como saída de nó, por isso o pedido estruturado é gravado pelos próprios nós.
"""

from typing import Any

from google.adk.plugins import BasePlugin

from esteira.modelos import FUNCAO_PEDIDO_DE_RESPOSTA
from esteira.trilha import trilha


def _pedido_id(contexto: Any) -> str | None:
    return contexto.session.state.get("pedido_id")


class PluginTrilha(BasePlugin):
    def __init__(self) -> None:
        super().__init__(name="trilha_de_auditoria")

    async def before_run_callback(self, *, invocation_context: Any) -> None:
        pedido_id = _pedido_id(invocation_context)
        if pedido_id:
            trilha.registrar(pedido_id, "execucao_iniciada", {"invocation_id": invocation_context.invocation_id})
        return None

    async def on_event_callback(self, *, invocation_context: Any, event: Any) -> None:
        pedido_id = _pedido_id(invocation_context)
        if not pedido_id:
            return None
        for chamada in event.get_function_calls() or []:
            if chamada.name == FUNCAO_PEDIDO_DE_RESPOSTA:
                trilha.registrar(pedido_id, "execucao_pausada", {
                    "pendencia_id": chamada.id,
                    "mensagem": (chamada.args or {}).get("message"),
                })
        if event.error_code or event.error_message:
            trilha.registrar(pedido_id, "erro_no_workflow", {
                "codigo": event.error_code,
                "mensagem": event.error_message,
            })
        return None

    async def after_run_callback(self, *, invocation_context: Any) -> None:
        pedido_id = _pedido_id(invocation_context)
        if pedido_id:
            trilha.registrar(pedido_id, "execucao_encerrada", {"invocation_id": invocation_context.invocation_id})
        return None

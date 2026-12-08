"""API HTTP da esteira de acessos, no contrato do enunciado.

    POST /pedidos                        {"texto": ...}                       -> 201
    POST /pedidos/{pedido_id}/respostas  {"pendencia_id": ..., "resposta": {...}} -> 200 | 409
    GET  /pedidos/{pedido_id}                                                 -> 200
    GET  /pedidos/{pedido_id}/trilha                                          -> 200

As rotas com `{pedido_id}` respondem 404 quando o pedido não existe. As três
rotas de pedido devolvem o mesmo objeto de cinco campos. Uma chamada só volta
quando o pedido conclui, falha ou para esperando uma resposta humana.

Todas as respostas são JSON, inclusive os erros: 404, 409 e 422 trazem
`{"erro": ...}`, e um erro inesperado fora do workflow (o banco local travado,
por exemplo) vira 500 com `{"erro": ...}` em vez da página de texto padrão. Erro
dentro do workflow não chega aqui: o serviço marca o pedido como `falhou`.
"""

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from esteira.servico import (
    Esteira,
    PedidoNaoEncontrado,
    PendenciaInexistente,
    RespostaInvalida,
    resposta_do_pedido,
)

logger = logging.getLogger("esteira.api")


class CorpoPedido(BaseModel):
    texto: str = Field(min_length=1)


class CorpoResposta(BaseModel):
    pendencia_id: str = Field(min_length=1)
    resposta: dict[str, Any]


@asynccontextmanager
async def ciclo_de_vida(app: FastAPI):
    app.state.esteira = Esteira()
    yield


app = FastAPI(
    title="Esteira de acessos da Nimbus",
    description="Pedidos de admissão e desligamento em texto livre, aplicados conforme a política.",
    lifespan=ciclo_de_vida,
)


def _esteira(request: Request) -> Esteira:
    return request.app.state.esteira


@app.exception_handler(PedidoNaoEncontrado)
async def pedido_nao_encontrado(_: Request, erro: PedidoNaoEncontrado) -> JSONResponse:
    return JSONResponse(status_code=404, content={"erro": f"pedido não encontrado: {erro}"})


@app.exception_handler(PendenciaInexistente)
async def pendencia_inexistente(_: Request, erro: PendenciaInexistente) -> JSONResponse:
    return JSONResponse(status_code=409, content={"erro": str(erro)})


@app.exception_handler(RespostaInvalida)
async def resposta_invalida(_: Request, erro: RespostaInvalida) -> JSONResponse:
    return JSONResponse(status_code=422, content={"erro": str(erro)})


@app.exception_handler(Exception)
async def erro_inesperado(_: Request, erro: Exception) -> JSONResponse:
    # O Starlette devolve esta resposta e depois relança a exceção, então o
    # traceback continua no log do servidor; aqui só garantimos o JSON.
    return JSONResponse(status_code=500, content={"erro": f"erro interno na esteira ({type(erro).__name__}); veja o log da API"})


@app.post("/pedidos", status_code=201, tags=["pedidos"])
async def abrir_pedido(corpo: CorpoPedido, request: Request) -> JSONResponse:
    registro = await _esteira(request).abrir(corpo.texto)
    return JSONResponse(status_code=201, content=resposta_do_pedido(registro))


@app.post("/pedidos/{pedido_id}/respostas", tags=["pedidos"])
async def responder_pendencia(pedido_id: str, corpo: CorpoResposta, request: Request) -> JSONResponse:
    registro = await _esteira(request).responder(pedido_id, corpo.pendencia_id, corpo.resposta)
    return JSONResponse(status_code=200, content=resposta_do_pedido(registro))


@app.get("/pedidos/{pedido_id}", tags=["pedidos"])
async def consultar_pedido(pedido_id: str, request: Request) -> JSONResponse:
    return JSONResponse(status_code=200, content=resposta_do_pedido(_esteira(request).consultar(pedido_id)))


@app.get("/pedidos/{pedido_id}/trilha", tags=["pedidos"])
async def consultar_trilha(pedido_id: str, request: Request) -> JSONResponse:
    return JSONResponse(status_code=200, content=_esteira(request).trilha(pedido_id))


@app.get("/saude", tags=["infra"])
async def saude() -> dict[str, str]:
    return {"situacao": "ok"}

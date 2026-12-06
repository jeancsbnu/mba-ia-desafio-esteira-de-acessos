"""Cliente do diretório da Nimbus pelo servidor MCP.

O diretório é consultado só por aqui, nunca lendo o arquivo de dados. Cada
ferramenta chamada fica registrada pelo próprio servidor em
`var/diretorio-consultas.log`.
"""

import asyncio
import json
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from esteira.config import config

logger = logging.getLogger("esteira.diretorio")

TEMPO_LIMITE_CONSULTA = 30  # segundos por consulta ao diretório


class ErroDiretorio(Exception):
    """O diretório não respondeu ou respondeu erro."""


@dataclass(frozen=True)
class Catalogo:
    """O que existe no diretório: times, cargos e níveis válidos."""

    times: list[dict[str, Any]]
    cargos: list[dict[str, Any]]
    niveis: list[str]


class Diretorio:
    """Sessão MCP com o diretório. Use com `async with Diretorio() as d:`."""

    def __init__(self, url: str | None = None, tentativas: int = 3) -> None:
        self._url = url or config.diretorio_url
        self._tentativas = tentativas
        self._pilha: AsyncExitStack | None = None
        self._sessao: ClientSession | None = None

    async def _servidor_no_ar(self) -> bool:
        """Checa a conexão antes de abrir a sessão MCP.

        Com o servidor fora do ar, o SDK MCP encerra a sessão com cancelamento
        em vez de um erro comum; testar a porta antes deixa a falha limpa.
        Qualquer resposta HTTP (mesmo 4xx) significa que o servidor está no ar.
        """
        try:
            async with httpx.AsyncClient(timeout=3) as http:
                await http.get(self._url)
            return True
        except httpx.TransportError:
            return False

    async def __aenter__(self) -> "Diretorio":
        ultimo_erro: Exception | None = None
        for tentativa in range(1, self._tentativas + 1):
            if not await self._servidor_no_ar():
                ultimo_erro = ErroDiretorio("conexão recusada")
                logger.warning("diretório fora do ar em %s (tentativa %s)", self._url, tentativa)
                await asyncio.sleep(0.5 * tentativa)
                continue
            pilha = AsyncExitStack()
            try:
                leitura, escrita, _ = await pilha.enter_async_context(streamable_http_client(self._url))
                sessao = await pilha.enter_async_context(ClientSession(leitura, escrita))
                await sessao.initialize()
            except Exception as erro:  # conexão recusada, servidor subindo etc.
                await pilha.aclose()
                ultimo_erro = erro
                logger.warning("diretório indisponível (tentativa %s): %s", tentativa, erro)
                await asyncio.sleep(0.5 * tentativa)
                continue
            self._pilha, self._sessao = pilha, sessao
            return self
        raise ErroDiretorio(f"não foi possível conectar ao diretório em {self._url}: {ultimo_erro}")

    async def __aexit__(self, *_: object) -> None:
        if self._pilha is not None:
            await self._pilha.aclose()
        self._pilha = self._sessao = None

    async def _chamar(self, ferramenta: str, argumentos: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._sessao is None:
            raise ErroDiretorio("sessão MCP não aberta; use `async with Diretorio()`")
        try:
            # Limite de leitura do próprio SDK: uma consulta pendurada vira erro, não espera infinita.
            resultado = await self._sessao.call_tool(
                ferramenta, argumentos or {}, read_timeout_seconds=timedelta(seconds=TEMPO_LIMITE_CONSULTA)
            )
        except Exception as erro:
            raise ErroDiretorio(f"{ferramenta} falhou: {type(erro).__name__}: {erro}") from erro
        if resultado.isError:
            texto = " ".join(getattr(c, "text", "") for c in resultado.content)
            raise ErroDiretorio(f"{ferramenta} respondeu erro: {texto}")
        if resultado.structuredContent is not None:
            return resultado.structuredContent
        return json.loads(resultado.content[0].text)

    async def listar_times(self) -> list[dict[str, Any]]:
        return (await self._chamar("listar_times"))["times"]

    async def consultar_time(self, nome_ou_id: str) -> dict[str, Any] | None:
        """Time pelo id ou nome (o servidor ignora maiúsculas e acentos); None se não existe."""
        dados = await self._chamar("consultar_time", {"nome_ou_id": nome_ou_id})
        return dados if dados.get("encontrado") else None

    async def listar_cargos(self) -> tuple[list[dict[str, Any]], list[str]]:
        dados = await self._chamar("listar_cargos")
        return dados["cargos"], dados["niveis"]

    async def consultar_colaborador(self, nome_ou_email: str) -> dict[str, Any] | None:
        dados = await self._chamar("consultar_colaborador", {"nome_ou_email": nome_ou_email})
        return dados if dados.get("encontrado") else None

    async def catalogo(self) -> Catalogo:
        times = await self.listar_times()
        cargos, niveis = await self.listar_cargos()
        return Catalogo(times=times, cargos=cargos, niveis=niveis)

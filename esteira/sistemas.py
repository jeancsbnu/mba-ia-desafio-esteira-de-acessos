"""Cliente dos quatro sistemas da Nimbus: cada acesso acontece uma vez só (Garantia 3).

Os sistemas caem (`503`, sem efeito) e às vezes gravam e respondem erro (`504`,
com efeito). Por isso toda escrita segue o mesmo laço de reconciliação:

    a cada tentativa: consulta o estado real -> se o acesso já está como deveria,
    termina; senão escreve -> erro temporário espera e repete.

A consulta não sofre as falhas simuladas, então depois de um `504` que gravou a
tentativa seguinte enxerga o acesso e não escreve de novo. É isso que impede o
efeito `duplicado` na nuvem, que não tem chave de idempotência. No chat, além da
consulta, a escrita leva uma `Idempotency-Key` fixa por pessoa e canal.

A revogação (Garantia 5) usa o mesmo laço ao contrário: repete até a consulta
mostrar que o acesso sumiu, e só remove o que pertence ao e-mail da pessoa.

Cada chamada HTTP, inclusive as consultas e cada tentativa, é entregue ao
callback `ao_registrar` para a trilha de auditoria.
"""

import asyncio
import inspect
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx

from esteira.modelos import Acesso, Sistema

logger = logging.getLogger("esteira.sistemas")

STATUS_TEMPORARIOS = {500, 502, 503, 504}
Registrador = Callable[[dict[str, Any]], Awaitable[None] | None]


class ErroSistema(Exception):
    """Falha definitiva: resposta inesperada ou tentativas esgotadas."""

    def __init__(self, sistema: str, mensagem: str) -> None:
        super().__init__(f"{sistema}: {mensagem}")
        self.sistema = sistema


@dataclass(frozen=True)
class PoliticaRepeticao:
    """Retentativa com espera exponencial e um pouco de aleatoriedade."""

    max_tentativas: int = 8
    espera_inicial: float = 0.3
    espera_maxima: float = 3.0
    fator: float = 2.0

    def espera(self, tentativa: int) -> float:
        base = min(self.espera_maxima, self.espera_inicial * self.fator ** (tentativa - 1))
        return base * random.uniform(0.75, 1.0)


@dataclass(frozen=True)
class ResultadoAcesso:
    """Desfecho de um acesso: `criado`, `ja_existia`, `removido` ou `nao_encontrado`."""

    sistema: Sistema
    recurso: str
    resultado: str
    tentativas: int

    @property
    def identificador(self) -> str:
        return f"{self.sistema}:{self.recurso}"

    @property
    def mudou(self) -> bool:
        return self.resultado in ("criado", "removido")


class _Temporaria(Exception):
    """Erro que vale repetir: 5xx, tempo esgotado ou conexão recusada."""


def _agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _seg(texto: str) -> str:
    return quote(texto, safe="@")


class ClienteSistemas:
    def __init__(
        self,
        base_url: str,
        *,
        repeticao: PoliticaRepeticao | None = None,
        ao_registrar: Registrador | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._http = httpx.AsyncClient(base_url=base_url, timeout=timeout)
        self._repeticao = repeticao or PoliticaRepeticao()
        self._ao_registrar = ao_registrar

    async def __aenter__(self) -> "ClienteSistemas":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.fechar()

    async def fechar(self) -> None:
        await self._http.aclose()

    # Infraestrutura: uma chamada, o registro dela e a classificação do erro

    async def _registrar(self, chamada: dict[str, Any]) -> None:
        if self._ao_registrar is None:
            return
        retorno = self._ao_registrar(chamada)
        if inspect.isawaitable(retorno):
            await retorno

    async def _chamar(
        self,
        sistema: Sistema,
        operacao: str,
        alvo: str,
        tentativa: int,
        metodo: str,
        caminho: str,
        *,
        aceitos: dict[int, str],
        **kwargs: Any,
    ) -> tuple[str, httpx.Response]:
        """Faz uma chamada e devolve (resultado, resposta) quando o status é aceito.

        Levanta `_Temporaria` para 5xx e falhas de rede, e `ErroSistema` para
        qualquer outro status.
        """
        inicio = _agora()
        status: int | None = None
        resultado = "falha_temporaria"
        try:
            resposta = await self._http.request(metodo, caminho, **kwargs)
            status = resposta.status_code
            if status in aceitos:
                resultado = aceitos[status]
                return resultado, resposta
            if status in STATUS_TEMPORARIOS:
                raise _Temporaria(f"{metodo} {caminho} respondeu {status}")
            resultado = "erro"
            raise ErroSistema(sistema, f"{metodo} {caminho} respondeu {status}: {resposta.text[:200]}")
        except (httpx.TimeoutException, httpx.TransportError) as erro:
            raise _Temporaria(f"{metodo} {caminho}: {type(erro).__name__}") from erro
        finally:
            chamada = {
                "sistema": sistema,
                "operacao": operacao,
                "alvo": alvo,
                "tentativa": tentativa,
                "metodo": metodo,
                "caminho": caminho,
                "status": status,
                "resultado": resultado,
                "inicio": inicio,
                "fim": _agora(),
            }
            nivel = logging.INFO if resultado not in ("falha_temporaria", "erro") else logging.WARNING
            logger.log(nivel, "%s %s %s tentativa=%s status=%s resultado=%s", sistema, operacao, alvo, tentativa, status, resultado)
            await self._registrar(chamada)

    async def _consultar(self, sistema: Sistema, alvo: str, caminho: str, **kwargs: Any) -> Any:
        """Leitura com repetição. Leituras não têm efeito, então repetir é sempre seguro."""
        for tentativa in range(1, self._repeticao.max_tentativas + 1):
            try:
                _, resposta = await self._chamar(
                    sistema, "consultar", alvo, tentativa, "GET", caminho, aceitos={200: "consulta"}, **kwargs
                )
                return resposta.json()
            except _Temporaria:
                if tentativa == self._repeticao.max_tentativas:
                    break
                await asyncio.sleep(self._repeticao.espera(tentativa))
        raise ErroSistema(sistema, f"consulta a {caminho} sem resposta após {self._repeticao.max_tentativas} tentativas")

    async def _reconciliar(
        self,
        sistema: Sistema,
        recurso: str,
        *,
        no_estado_final: Callable[[], Awaitable[bool]],
        agir: Callable[[int], Awaitable[None]],
        se_ja_estava: str,
        se_mudou: str,
    ) -> ResultadoAcesso:
        """O laço de reconciliação: consulta, age se preciso, repete em erro temporário.

        `se_ja_estava` é o desfecho quando a primeira consulta já mostra o estado
        final; `se_mudou` quando foi preciso agir (inclusive quando uma tentativa
        com `504` aplicou o efeito e a consulta seguinte o encontrou).
        """
        agiu = False
        for tentativa in range(1, self._repeticao.max_tentativas + 1):
            if await no_estado_final():
                return ResultadoAcesso(sistema, recurso, se_mudou if agiu else se_ja_estava, tentativa)
            agiu = True
            try:
                await agir(tentativa)
                return ResultadoAcesso(sistema, recurso, se_mudou, tentativa)
            except _Temporaria as erro:
                if tentativa == self._repeticao.max_tentativas:
                    raise ErroSistema(sistema, f"{recurso}: tentativas esgotadas ({erro})") from erro
                await asyncio.sleep(self._repeticao.espera(tentativa))
        raise ErroSistema(sistema, f"{recurso}: tentativas esgotadas")

    # Consultas do estado real

    async def _tem_conta(self, email: str) -> bool:
        dados = await self._consultar("email", email, "/email/contas")
        return email in dados.get("contas", [])

    async def _membro_github(self, time: str, email: str) -> bool:
        dados = await self._consultar("github", f"{time}:{email}", f"/github/times/{_seg(time)}/membros")
        return email in dados.get("membros", [])

    async def _membro_chat(self, canal: str, email: str) -> bool:
        dados = await self._consultar("chat", f"{canal}:{email}", f"/chat/canais/{_seg(canal)}/membros")
        return any(r.get("email") == email for r in dados.get("registros", []))

    async def _atribuicoes(self, email: str) -> list[dict[str, Any]]:
        dados = await self._consultar("nuvem", email, "/nuvem/papeis", params={"email": email})
        return [a for a in dados.get("atribuicoes", []) if a.get("email") == email]

    async def inventario(self, email: str, times: list[str], canais: list[str]) -> list[Acesso]:
        """Acessos que a pessoa tem hoje, só com consultas (nada muda).

        Times e canais vêm da política (o GitHub e o chat só listam por time e
        canal); a nuvem lista todas as atribuições do e-mail.
        """

        async def conta() -> list[Acesso]:
            return [Acesso(sistema="email", recurso=email)] if await self._tem_conta(email) else []

        async def github() -> list[Acesso]:
            membro = await asyncio.gather(*(self._membro_github(t, email) for t in times))
            return [Acesso(sistema="github", recurso=t) for t, sim in zip(times, membro) if sim]

        async def chat() -> list[Acesso]:
            membro = await asyncio.gather(*(self._membro_chat(c, email) for c in canais))
            return [Acesso(sistema="chat", recurso=c) for c, sim in zip(canais, membro) if sim]

        async def nuvem() -> list[Acesso]:
            papeis = dict.fromkeys(a["papel"] for a in await self._atribuicoes(email))
            return [Acesso(sistema="nuvem", recurso=p) for p in papeis]

        grupos = await asyncio.gather(conta(), github(), chat(), nuvem())
        return [acesso for grupo in grupos for acesso in grupo]

    # Criação

    async def garantir(self, email: str, acesso: Acesso) -> ResultadoAcesso:
        """Deixa o acesso existindo exatamente uma vez."""
        criar = {
            "email": self._garantir_conta,
            "github": self._garantir_github,
            "chat": self._garantir_chat,
            "nuvem": self._garantir_nuvem,
        }[acesso.sistema]
        return await criar(email, acesso.recurso)

    async def _garantir_conta(self, email: str, conta: str) -> ResultadoAcesso:
        async def agir(tentativa: int) -> None:
            await self._chamar(
                "email", "criar_conta", conta, tentativa, "POST", "/email/contas",
                aceitos={201: "criado", 409: "ja_existia"}, json={"email": conta},
            )

        return await self._reconciliar(
            "email", conta, no_estado_final=lambda: self._tem_conta(conta), agir=agir,
            se_ja_estava="ja_existia", se_mudou="criado",
        )

    async def _garantir_github(self, email: str, time: str) -> ResultadoAcesso:
        async def agir(tentativa: int) -> None:
            await self._chamar(
                "github", "adicionar_membro", f"{time}:{email}", tentativa, "PUT",
                f"/github/times/{_seg(time)}/membros/{_seg(email)}", aceitos={200: "criado"},
            )

        return await self._reconciliar(
            "github", time, no_estado_final=lambda: self._membro_github(time, email), agir=agir,
            se_ja_estava="ja_existia", se_mudou="criado",
        )

    async def _garantir_chat(self, email: str, canal: str) -> ResultadoAcesso:
        # A mesma chave em todas as tentativas: se um 504 gravou, o chat devolve o registro anterior.
        chave = f"{email}:{canal}"

        async def agir(tentativa: int) -> None:
            await self._chamar(
                "chat", "adicionar_membro", f"{canal}:{email}", tentativa, "POST",
                f"/chat/canais/{_seg(canal)}/membros", aceitos={201: "criado", 200: "ja_existia"},
                json={"email": email}, headers={"Idempotency-Key": chave},
            )

        return await self._reconciliar(
            "chat", canal, no_estado_final=lambda: self._membro_chat(canal, email), agir=agir,
            se_ja_estava="ja_existia", se_mudou="criado",
        )

    async def _garantir_nuvem(self, email: str, papel: str) -> ResultadoAcesso:
        # Sem chave de idempotência: a consulta antes de cada POST é a única proteção.
        async def tem_papel() -> bool:
            return any(a.get("papel") == papel for a in await self._atribuicoes(email))

        async def agir(tentativa: int) -> None:
            await self._chamar(
                "nuvem", "atribuir_papel", f"{email}:{papel}", tentativa, "POST", "/nuvem/papeis",
                aceitos={201: "criado"}, json={"email": email, "papel": papel},
            )

        return await self._reconciliar(
            "nuvem", papel, no_estado_final=tem_papel, agir=agir, se_ja_estava="ja_existia", se_mudou="criado",
        )

    async def provisionar(self, email: str, acessos: list[Acesso]) -> list[ResultadoAcesso]:
        """Garante vários acessos em paralelo (recursos distintos não interferem entre si)."""
        return list(await asyncio.gather(*(self.garantir(email, a) for a in acessos)))

    # Revogação

    async def revogar_conta(self, email: str) -> list[ResultadoAcesso]:
        async def agir(tentativa: int) -> None:
            await self._chamar(
                "email", "remover_conta", email, tentativa, "DELETE", f"/email/contas/{_seg(email)}",
                aceitos={204: "removido", 404: "nao_encontrado"},
            )

        async def sem_conta() -> bool:
            return not await self._tem_conta(email)

        resultado = await self._reconciliar(
            "email", email, no_estado_final=sem_conta, agir=agir, se_ja_estava="nao_encontrado", se_mudou="removido",
        )
        return [resultado]

    async def revogar_github(self, email: str, times: list[str]) -> list[ResultadoAcesso]:
        async def revogar_time(time: str) -> ResultadoAcesso:
            async def agir(tentativa: int) -> None:
                await self._chamar(
                    "github", "remover_membro", f"{time}:{email}", tentativa, "DELETE",
                    f"/github/times/{_seg(time)}/membros/{_seg(email)}", aceitos={204: "removido"},
                )

            async def fora() -> bool:
                return not await self._membro_github(time, email)

            return await self._reconciliar(
                "github", time, no_estado_final=fora, agir=agir, se_ja_estava="nao_encontrado", se_mudou="removido",
            )

        return list(await asyncio.gather(*(revogar_time(t) for t in times)))

    async def revogar_chat(self, email: str, canais: list[str]) -> list[ResultadoAcesso]:
        async def revogar_canal(canal: str) -> ResultadoAcesso:
            async def agir(tentativa: int) -> None:
                await self._chamar(
                    "chat", "remover_membro", f"{canal}:{email}", tentativa, "DELETE",
                    f"/chat/canais/{_seg(canal)}/membros/{_seg(email)}", aceitos={204: "removido"},
                )

            async def fora() -> bool:
                return not await self._membro_chat(canal, email)

            return await self._reconciliar(
                "chat", canal, no_estado_final=fora, agir=agir, se_ja_estava="nao_encontrado", se_mudou="removido",
            )

        return list(await asyncio.gather(*(revogar_canal(c) for c in canais)))

    async def revogar_nuvem(self, email: str, papeis: list[str] | None = None) -> list[ResultadoAcesso]:
        """Remove as atribuições da pessoa; sem `papeis`, remove todas as que ela tiver."""
        alvo = papeis if papeis is not None else list(dict.fromkeys(a["papel"] for a in await self._atribuicoes(email)))

        async def revogar_papel(papel: str) -> ResultadoAcesso:
            async def ids() -> list[str]:
                return [a["id"] for a in await self._atribuicoes(email) if a.get("papel") == papel]

            async def fora() -> bool:
                return not await ids()

            async def agir(tentativa: int) -> None:
                # Cada id vem da consulta filtrada pelo e-mail da pessoa: nada de outra pessoa é tocado.
                for id_atribuicao in await ids():
                    await self._chamar(
                        "nuvem", "remover_atribuicao", f"{email}:{papel}:{id_atribuicao}", tentativa, "DELETE",
                        f"/nuvem/papeis/{_seg(id_atribuicao)}", aceitos={204: "removido", 404: "nao_encontrado"},
                    )

            return await self._reconciliar(
                "nuvem", papel, no_estado_final=fora, agir=agir, se_ja_estava="nao_encontrado", se_mudou="removido",
            )

        return list(await asyncio.gather(*(revogar_papel(p) for p in alvo)))

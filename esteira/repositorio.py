"""Pedidos da esteira em SQLite (`var/esteira.db`), para sobreviver ao reinício da API.

Guarda, por pedido, a sessão do ADK, a situação, a pendência em aberto (com o
`invocation_id` necessário para retomar), o pedido estruturado e os acessos.
A pendência em aberto é o que decide o `409`: só ela pode ser respondida.
"""

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from esteira.config import config
from esteira.trilha import agora

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS pedidos (
    pedido_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    texto TEXT NOT NULL,
    situacao TEXT NOT NULL,
    pendencia TEXT,
    invocation_id TEXT,
    pedido TEXT,
    acessos TEXT NOT NULL,
    erro TEXT,
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);
"""


@dataclass
class RegistroPedido:
    pedido_id: str
    session_id: str
    texto: str
    situacao: str
    pendencia: dict[str, Any] | None = None
    invocation_id: str | None = None
    pedido: dict[str, Any] | None = None
    acessos: dict[str, list[str]] = field(default_factory=lambda: {"criados": [], "revogados": []})
    erro: str | None = None


def _json(valor: Any) -> str | None:
    return None if valor is None else json.dumps(valor, ensure_ascii=False, default=str)


def _ler(texto: str | None) -> Any:
    return None if texto is None else json.loads(texto)


class Repositorio:
    def __init__(self, caminho: Path) -> None:
        self._caminho = caminho
        self._trava = threading.Lock()
        self._pronto = False

    def _conectar(self) -> sqlite3.Connection:
        if not self._pronto:
            self._caminho.parent.mkdir(parents=True, exist_ok=True)
        conexao = sqlite3.connect(self._caminho, timeout=30)
        if not self._pronto:
            conexao.execute("PRAGMA journal_mode=WAL")
            conexao.executescript(_ESQUEMA)
            self._pronto = True
        return conexao

    def salvar(self, registro: RegistroPedido) -> None:
        momento = agora()
        with self._trava:
            conexao = self._conectar()
            try:
                with conexao:
                    conexao.execute(
                        """
                        INSERT INTO pedidos (pedido_id, session_id, texto, situacao, pendencia, invocation_id,
                                             pedido, acessos, erro, criado_em, atualizado_em)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (pedido_id) DO UPDATE SET
                            situacao = excluded.situacao, pendencia = excluded.pendencia,
                            invocation_id = excluded.invocation_id, pedido = excluded.pedido,
                            acessos = excluded.acessos, erro = excluded.erro, atualizado_em = excluded.atualizado_em
                        """,
                        (
                            registro.pedido_id, registro.session_id, registro.texto, registro.situacao,
                            _json(registro.pendencia), registro.invocation_id, _json(registro.pedido),
                            _json(registro.acessos), registro.erro, momento, momento,
                        ),
                    )
            finally:
                conexao.close()

    def marcar_interrompidos(self) -> list[str]:
        """Na subida da API: pedido que ficou `processando` (API parou no meio) vira `falhou`.

        Reinício durante a criação de acessos está fora do escopo; isto só evita
        um pedido preso numa situação que o contrato não tem.
        """
        with self._trava:
            conexao = self._conectar()
            try:
                with conexao:
                    ids = [i for (i,) in conexao.execute("SELECT pedido_id FROM pedidos WHERE situacao = 'processando'")]
                    conexao.execute(
                        "UPDATE pedidos SET situacao = 'falhou', erro = 'API reiniciada durante o processamento', "
                        "atualizado_em = ? WHERE situacao = 'processando'",
                        (agora(),),
                    )
            finally:
                conexao.close()
        return ids

    def obter(self, pedido_id: str) -> RegistroPedido | None:
        with self._trava:
            conexao = self._conectar()
            try:
                linha = conexao.execute(
                    "SELECT pedido_id, session_id, texto, situacao, pendencia, invocation_id, pedido, acessos, erro "
                    "FROM pedidos WHERE pedido_id = ?",
                    (pedido_id,),
                ).fetchone()
            finally:
                conexao.close()
        if linha is None:
            return None
        pid, sid, texto, situacao, pendencia, invocation_id, pedido, acessos, erro = linha
        return RegistroPedido(
            pedido_id=pid, session_id=sid, texto=texto, situacao=situacao, pendencia=_ler(pendencia),
            invocation_id=invocation_id, pedido=_ler(pedido), acessos=_ler(acessos), erro=erro,
        )


repositorio = Repositorio(config.caminho_banco)

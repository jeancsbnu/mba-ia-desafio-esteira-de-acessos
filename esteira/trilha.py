"""Trilha de auditoria por pedido, gravada em SQLite (`var/esteira.db`).

Cada item tem horário, etapa e detalhe, em ordem de gravação. Os nós do
workflow gravam aqui o pedido extraído, as perguntas e respostas, o plano da
política, a decisão do gestor e cada chamada aos sistemas. Como fica em disco,
a trilha continua disponível depois de reiniciar a API.
"""

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from esteira.config import config

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS trilha (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id TEXT NOT NULL,
    horario TEXT NOT NULL,
    etapa TEXT NOT NULL,
    detalhe TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trilha_por_pedido ON trilha (pedido_id, seq);
"""


def agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Trilha:
    def __init__(self, caminho: Path) -> None:
        self._caminho = caminho
        self._trava = threading.Lock()
        self._pronta = False

    def _conectar(self) -> sqlite3.Connection:
        conexao = sqlite3.connect(self._caminho, timeout=30)
        if not self._pronta:
            self._caminho.parent.mkdir(parents=True, exist_ok=True)
            conexao.execute("PRAGMA journal_mode=WAL")
            conexao.executescript(_ESQUEMA)
            self._pronta = True
        return conexao

    def registrar(self, pedido_id: str, etapa: str, detalhe: Any = None) -> None:
        texto = json.dumps(detalhe if detalhe is not None else {}, ensure_ascii=False, default=str)
        with self._trava:
            conexao = self._conectar()
            try:
                with conexao:
                    conexao.execute(
                        "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
                        (pedido_id, agora(), etapa, texto),
                    )
            finally:
                conexao.close()

    def listar(self, pedido_id: str) -> list[dict[str, Any]]:
        with self._trava:
            conexao = self._conectar()
            try:
                linhas = conexao.execute(
                    "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,)
                ).fetchall()
            finally:
                conexao.close()
        return [{"horario": h, "etapa": e, "detalhe": json.loads(d)} for h, e, d in linhas]


trilha = Trilha(config.caminho_banco)

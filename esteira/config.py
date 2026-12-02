"""Configuração da esteira, lida do ambiente e do `.env` na raiz do projeto."""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"
PASTA_VAR = RAIZ / "var"

# Modelos medidos com a chave do AI Studio: os dois acertaram todos os textos do
# avaliador. Valem quando o .env não define ESTEIRA_MODELO / ESTEIRA_MODELO_FALLBACK.
MODELO_PADRAO = "gemini-2.5-flash"
MODELO_RESERVA_PADRAO = "gemini-3.5-flash-lite"

load_dotenv(RAIZ / ".env")


def _env(nome: str, padrao: str | None = None) -> str | None:
    """Lê uma variável de ambiente; vazia conta como ausente."""
    valor = os.environ.get(nome, "").strip()
    return valor or padrao


def _sqlite_async(caminho: Path) -> str:
    return f"sqlite+aiosqlite:///{caminho.as_posix()}"


@dataclass(frozen=True)
class Config:
    sistemas_url: str
    diretorio_url: str
    modelo: str | None
    modelo_fallback: str | None
    host: str
    porta: int
    url_sessoes: str
    caminho_banco: Path


def carregar() -> Config:
    """Monta a configuração a partir das variáveis de ambiente, com padrões locais."""
    return Config(
        sistemas_url=_env("NIMBUS_SISTEMAS_URL", "http://localhost:8100").rstrip("/"),
        diretorio_url=_env("NIMBUS_DIRETORIO_URL", "http://localhost:8765/mcp"),
        modelo=_env("ESTEIRA_MODELO", MODELO_PADRAO),
        modelo_fallback=_env("ESTEIRA_MODELO_FALLBACK", MODELO_RESERVA_PADRAO),
        host=_env("ESTEIRA_HOST", "127.0.0.1"),
        porta=int(_env("ESTEIRA_PORTA", "8000")),
        url_sessoes=_sqlite_async(PASTA_VAR / "sessoes.db"),
        caminho_banco=PASTA_VAR / "esteira.db",
    )


config = carregar()

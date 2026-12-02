"""Regra 3: o e-mail corporativo é primeiro nome + último sobrenome."""

import re
import unicodedata

DOMINIO = "nimbus.dev"


def sem_acentos(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def _parte(texto: str) -> str:
    """Minúsculas, sem acento e só letras e dígitos (tira apóstrofo, hífen e afins)."""
    return re.sub(r"[^a-z0-9]", "", sem_acentos(texto).casefold())


def email_corporativo(nome_completo: str) -> str:
    """Monta `primeiro.ultimo@nimbus.dev` a partir do nome completo.

    Levanta ValueError quando não há ao menos um nome e um sobrenome.
    """
    partes = [p for p in (_parte(t) for t in nome_completo.split()) if p]
    if len(partes) < 2:
        raise ValueError(f"nome sem sobrenome: {nome_completo!r}")
    return f"{partes[0]}.{partes[-1]}@{DOMINIO}"

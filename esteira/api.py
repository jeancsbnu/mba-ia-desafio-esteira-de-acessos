"""API HTTP da esteira de acessos.

As rotas do contrato (`/pedidos`, respostas, consulta e trilha) entram junto com
o workflow. Por enquanto a aplicação só confirma que está no ar.
"""

from fastapi import FastAPI

app = FastAPI(
    title="Esteira de acessos da Nimbus",
    description="Pedidos de admissão e desligamento em texto livre, aplicados conforme a política.",
)


@app.get("/saude", tags=["infra"])
async def saude() -> dict[str, str]:
    return {"situacao": "ok"}

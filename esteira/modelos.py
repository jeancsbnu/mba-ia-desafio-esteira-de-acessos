"""Modelos de dados da esteira: o pedido, o plano de acessos, a pendência e a resposta da API."""

from typing import Any, Literal

from pydantic import BaseModel, Field

TipoPedido = Literal["admissao", "desligamento"]
Sistema = Literal["email", "github", "chat", "nuvem"]
Situacao = Literal["aguardando_resposta", "concluido", "falhou"]
TipoPendencia = Literal["dado_faltante", "aprovacao"]

SISTEMAS: tuple[Sistema, ...] = ("email", "github", "chat", "nuvem")


class PedidoExtraido(BaseModel):
    """O que o agente leu do texto do RH. Campo ausente fica nulo, nunca inventado."""

    tipo: TipoPedido | None = Field(
        default=None,
        description="admissao ou desligamento; nulo se o texto não deixa claro",
    )
    pessoa: str | None = Field(
        default=None,
        description="nome completo da pessoa como escrito no texto; nulo se ausente",
    )
    time: str | None = Field(
        default=None,
        description="time como escrito no texto (ex.: 'Risco', 'Jurídico'); nulo se ausente",
    )
    cargo: str | None = Field(
        default=None,
        description="cargo como escrito no texto; nulo se ausente",
    )
    nivel: str | None = Field(
        default=None,
        description="nível como escrito no texto (júnior, pleno, sênior); nulo se ausente",
    )


class Gestor(BaseModel):
    id: str
    nome: str
    email: str


class PedidoValidado(BaseModel):
    """Pedido conferido no diretório: só ids que existem."""

    tipo: TipoPedido
    pessoa: str
    email: str
    time: str | None = None
    cargo: str | None = None
    nivel: str | None = None
    gestor: Gestor | None = None

    def resumo(self) -> dict[str, Any]:
        """Formato do campo `pedido` no contrato da API."""
        return {
            "tipo": self.tipo,
            "pessoa": self.pessoa,
            "time": self.time,
            "cargo": self.cargo,
            "nivel": self.nivel,
        }


class Acesso(BaseModel):
    """Um acesso em um sistema. `recurso` é o e-mail, o time, o canal ou o papel."""

    sistema: Sistema
    recurso: str
    sensivel: bool = False

    @property
    def identificador(self) -> str:
        return f"{self.sistema}:{self.recurso}"


class PlanoAcessos(BaseModel):
    """Acessos que a política dá a uma pessoa, calculados em código."""

    email: str
    time: str
    nivel: str
    acessos: list[Acesso]

    @property
    def nao_sensiveis(self) -> list[Acesso]:
        return [a for a in self.acessos if not a.sensivel]

    @property
    def sensiveis(self) -> list[Acesso]:
        return [a for a in self.acessos if a.sensivel]

    def do_sistema(self, sistema: Sistema, *, sensiveis: bool | None = None) -> list[Acesso]:
        """Acessos de um sistema; `sensiveis` filtra (None devolve todos)."""
        return [
            a
            for a in self.acessos
            if a.sistema == sistema and (sensiveis is None or a.sensivel == sensiveis)
        ]


class Pendencia(BaseModel):
    id: str
    tipo: TipoPendencia
    mensagem: str
    gestor: Gestor | None = None
    acessos_sensiveis: list[str] | None = None


class Acessos(BaseModel):
    criados: list[str] = Field(default_factory=list)
    revogados: list[str] = Field(default_factory=list)


class RespostaPedido(BaseModel):
    """O objeto de cinco campos que as rotas de pedido devolvem."""

    pedido_id: str
    situacao: Situacao
    pendencia: Pendencia | None = None
    pedido: dict[str, Any] | None = None
    acessos: Acessos = Field(default_factory=Acessos)

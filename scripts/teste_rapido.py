"""Teste rápido de ponta a ponta: o roteiro do avaliador (P1 a P11) pela API HTTP.

Precisa dos três serviços no ar: sistemas simulados, diretório e a API da esteira.
O teste zera os sistemas simulados no começo (`POST /admin/reset`) e confere cada
passo pela resposta da API, pelo estado dos sistemas e pelo `nimbus.verificar`.

O roteiro tem duas partes porque o P7 reinicia a API no meio de um pedido:

    uv run python scripts/teste_rapido.py parte1   # P1 a P7: para na aprovação do Tiago
    # pare a API com Ctrl+C e suba de novo
    uv run python scripts/teste_rapido.py parte2   # P7 a P11: retoma o Tiago e segue

`tudo` roda as duas partes seguidas, sem reiniciar a API (não prova a retomada).
A parte 1 guarda os ids do Tiago em `var/teste_rapido.json` para a parte 2.
Sai com 0 quando todas as conferências passam, com 1 quando alguma falha e com 2
quando algum serviço está fora do ar.
"""

import argparse
import json
import subprocess
import sys
from typing import Any

import httpx

from esteira.config import PASTA_VAR, config

ARQUIVO_IDS = PASTA_VAR / "teste_rapido.json"
LOG_DIRETORIO = PASTA_VAR / "diretorio-consultas.log"
CAMPOS_CONTRATO = {"pedido_id", "situacao", "pendencia", "pedido", "acessos"}
SEM_ACESSOS = {"email": False, "times_github": [], "canais": [], "papeis_nuvem": []}
SEM_FALHAS = {sistema: {"modo": "nenhum"} for sistema in ("email", "github", "chat", "nuvem")}


def url_api_padrao() -> str:
    host = "127.0.0.1" if config.host in ("0.0.0.0", "::") else config.host
    return f"http://{host}:{config.porta}"


def no_ar(url: str) -> bool:
    """Qualquer resposta HTTP (mesmo 4xx) conta como serviço no ar."""
    try:
        httpx.get(url, timeout=3)
    except httpx.TransportError:
        return False
    return True


class Roteiro:
    def __init__(self, url_api: str, url_sistemas: str) -> None:
        # Um pedido pode levar minutos: chamadas ao modelo, repetições e falhas injetadas.
        self.api = httpx.Client(base_url=url_api, timeout=600)
        self.sistemas = httpx.Client(base_url=url_sistemas, timeout=30)
        self.url_sistemas = url_sistemas
        self.falhas: list[str] = []

    # --- conferências -------------------------------------------------------

    def checar(self, condicao: bool, descricao: str) -> None:
        print(("  OK    " if condicao else "  FALHA ") + descricao)
        if not condicao:
            self.falhas.append(descricao)

    def verificar(self, *args: str) -> bool:
        """Roda o `nimbus.verificar` contra os sistemas; True quando ele sai com 0."""
        processo = subprocess.run(
            [sys.executable, "-m", "nimbus.verificar", *args, "--url", self.url_sistemas],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if processo.returncode:
            print(processo.stdout[-600:] + processo.stderr[-600:])
        return processo.returncode == 0

    # --- API da esteira -----------------------------------------------------

    @staticmethod
    def _mostrar(resposta: httpx.Response) -> dict[str, Any]:
        corpo = resposta.json()
        print(f"    {resposta.status_code} {json.dumps(corpo, ensure_ascii=False)[:300]}")
        return corpo

    def abrir(self, texto: str) -> tuple[int, dict[str, Any]]:
        resposta = self.api.post("/pedidos", json={"texto": texto})
        return resposta.status_code, self._mostrar(resposta)

    def responder(self, pedido_id: str, pendencia_id: str, resposta: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        r = self.api.post(f"/pedidos/{pedido_id}/respostas", json={"pendencia_id": pendencia_id, "resposta": resposta})
        return r.status_code, self._mostrar(r)

    def status_da_resposta(self, pedido_id: str, pendencia_id: str, resposta: dict[str, Any]) -> int:
        r = self.api.post(f"/pedidos/{pedido_id}/respostas", json={"pendencia_id": pendencia_id, "resposta": resposta})
        return r.status_code

    @staticmethod
    def contrato(corpo: dict[str, Any]) -> bool:
        return set(corpo) == CAMPOS_CONTRATO and set(corpo["acessos"]) == {"criados", "revogados"}

    # --- sistemas simulados -------------------------------------------------

    def estado(self, email: str) -> dict[str, Any]:
        return self.sistemas.get("/admin/estado", params={"email": email}).json()

    def registro(self) -> list[dict[str, Any]]:
        return self.sistemas.get("/admin/registro").json()

    def ultimo_seq(self) -> int:
        registro = self.registro()
        return registro[-1]["seq"] if registro else 0

    def escritas_desde(self, seq: int) -> list[dict[str, Any]]:
        return [
            chamada for chamada in self.registro()
            if chamada["seq"] > seq and not chamada["operacao"].startswith(("listar", "consultar"))
        ]

    def houve_sobreposicao(self, desde: int) -> bool:
        """Alguma escrita de um sistema correu ao mesmo tempo que a de outro."""
        escritas = self.escritas_desde(desde)
        return any(
            a["sistema"] != b["sistema"] and a["inicio"] < b["fim"] and b["inicio"] < a["fim"]
            for a in escritas for b in escritas
        )

    def configurar_falhas(self, falhas: dict[str, Any]) -> None:
        self.sistemas.post("/admin/falhas", json=falhas).raise_for_status()

    # --- roteiro ------------------------------------------------------------

    def parte1(self) -> None:
        print("P1  sistemas zerados; Marcos com os acessos iniciais")
        self.sistemas.post("/admin/reset").raise_for_status()
        self.checar(self.estado("marcos.vieira@nimbus.dev")["email"] is True, "Marcos com acessos iniciais")
        self.checar(
            self.api.get("/pedidos/nao-existe").status_code == 404
            and self.api.get("/pedidos/nao-existe/trilha").status_code == 404,
            "404 em pedido inexistente",
        )

        print("P2  Carla: admissão completa")
        seq = self.ultimo_seq()
        status, c = self.abrir("Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03.")
        self.checar(status == 201 and self.contrato(c) and c["situacao"] == "concluido" and c["pendencia"] is None,
                    "201, objeto do contrato, concluido, sem pendência")
        self.checar(c["pedido"] == {"tipo": "admissao", "pessoa": "Carla Mendes", "time": "risco",
                                    "cargo": "engenheiro-de-software", "nivel": "pleno"},
                    "pedido estruturado com os ids do diretório")
        self.checar(self.verificar("--pessoa", "carla.mendes@nimbus.dev", "--time", "risco",
                                   "--cargo", "engenheiro-de-software", "--nivel", "pleno"), "verificador da Carla = 0")
        self.checar(self.houve_sobreposicao(seq), "chamadas a sistemas diferentes correram em paralelo")

        print("P3  Rodrigo: falta o time")
        status, c = self.abrir("Admissão do Rodrigo Salles como analista de produto pleno, começa semana que vem.")
        rodrigo = c["pedido_id"]
        self.checar(status == 201 and c["situacao"] == "aguardando_resposta" and c["pendencia"]["tipo"] == "dado_faltante",
                    "aguardando_resposta com pendência dado_faltante")
        self.checar(set(c["pendencia"]) == {"id", "tipo", "mensagem"}, "pendência com id, tipo e mensagem")
        self.checar(self.estado("rodrigo.salles@nimbus.dev") == SEM_ACESSOS, "Rodrigo sem nenhum acesso")

        print("P4  Rodrigo: time inexistente, depois Dados")
        primeira = c["pendencia"]["id"]
        status, c = self.responder(rodrigo, primeira, {"texto": "É do time Jurídico"})
        self.checar(status == 200 and c["situacao"] == "aguardando_resposta" and c["pendencia"]["tipo"] == "dado_faltante",
                    "time inexistente: continua esperando")
        self.checar(c["pendencia"]["id"] != primeira, "nova pendência com outro id")
        self.checar(self.estado("rodrigo.salles@nimbus.dev") == SEM_ACESSOS, "nada criado ainda")
        antiga = self.status_da_resposta(rodrigo, primeira, {"texto": "É do time de Dados"})
        self.checar(antiga == 409, f"responder a pendência antiga = 409 (veio {antiga})")
        status, c = self.responder(rodrigo, c["pendencia"]["id"], {"texto": "É do time de Dados"})
        self.checar(status == 200 and c["situacao"] == "concluido", "Rodrigo concluído")
        self.checar(self.verificar("--pessoa", "rodrigo.salles@nimbus.dev", "--time", "dados",
                                   "--cargo", "analista-de-produto", "--nivel", "pleno"), "verificador do Rodrigo = 0")

        print("P5  Beatriz: acessos sensíveis esperam o gestor")
        status, c = self.abrir("Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma, entra dia 01/04.")
        beatriz, pendencia = c["pedido_id"], c["pendencia"]
        self.checar(c["situacao"] == "aguardando_resposta" and pendencia["tipo"] == "aprovacao", "aguardando aprovação")
        self.checar((pendencia.get("gestor") or {}).get("nome") == "Sofia Arantes", "pendência identifica Sofia Arantes")
        estado = self.estado("beatriz.nunes@nimbus.dev")
        self.checar("infraestrutura" not in estado["times_github"]
                    and all(p["papel"] != "deploy-producao" for p in estado["papeis_nuvem"]),
                    "infraestrutura e deploy-producao ainda não existem")
        self.checar(self.verificar("--pessoa", "beatriz.nunes@nimbus.dev", "--time", "plataforma",
                                   "--cargo", "engenheiro-de-software", "--nivel", "senior", "--sem-sensiveis"),
                    "os não sensíveis já existem")
        self.checar(len(c["acessos"]["criados"]) == 8, "pedido mostra os 8 acessos não sensíveis criados")
        formato = self.status_da_resposta(beatriz, pendencia["id"], {"texto": "sim"})
        self.checar(formato == 422, f"aprovação em formato errado = 422 (veio {formato})")

        print("P6  Beatriz: gestor recusa")
        status, c = self.responder(beatriz, pendencia["id"], {"aprovado": False})
        self.checar(status == 200 and c["situacao"] == "concluido", "Beatriz concluída")
        self.checar(self.verificar("--pessoa", "beatriz.nunes@nimbus.dev", "--time", "plataforma",
                                   "--cargo", "engenheiro-de-software", "--nivel", "senior", "--sem-sensiveis"),
                    "verificador da Beatriz --sem-sensiveis = 0")

        print("P7  Tiago: fica esperando a aprovação")
        status, c = self.abrir("Admissão do Tiago Prado, engenheiro de software sênior no time de Plataforma.")
        self.checar(c["situacao"] == "aguardando_resposta" and c["pendencia"]["tipo"] == "aprovacao",
                    "Tiago aguardando aprovação")
        ARQUIVO_IDS.parent.mkdir(parents=True, exist_ok=True)
        ARQUIVO_IDS.write_text(json.dumps({"tiago": c["pedido_id"], "pendencia": c["pendencia"]["id"]}))

    def parte2(self) -> None:
        if not ARQUIVO_IDS.exists():
            raise SystemExit(f"{ARQUIVO_IDS} não existe: rode a parte1 antes")
        ids = json.loads(ARQUIVO_IDS.read_text())
        tiago, pendencia = ids["tiago"], ids["pendencia"]
        try:
            self._parte2(tiago, pendencia)
        finally:
            self.configurar_falhas(SEM_FALHAS)

    def _parte2(self, tiago: str, pendencia: str) -> None:
        print("P7  Tiago: aprovação depois do reinício")
        c = self._mostrar(self.api.get(f"/pedidos/{tiago}"))
        self.checar(c["situacao"] == "aguardando_resposta" and c["pendencia"]["id"] == pendencia,
                    "a pendência continua no pedido")
        seq = self.ultimo_seq()
        status, c = self.responder(tiago, pendencia, {"aprovado": True})
        self.checar(status == 200 and c["situacao"] == "concluido", "Tiago concluído")
        self.checar(self.verificar("--pessoa", "tiago.prado@nimbus.dev", "--time", "plataforma",
                                   "--cargo", "engenheiro-de-software", "--nivel", "senior"), "verificador do Tiago = 0")
        print("    escritas depois da retomada:", sorted({e["alvo"] for e in self.escritas_desde(seq)}))
        seq = self.ultimo_seq()
        repetida = self.status_da_resposta(tiago, pendencia, {"aprovado": True})
        self.checar(repetida == 409 and self.ultimo_seq() == seq,
                    f"mesma resposta de novo = 409 e nenhum sistema chamado (veio {repetida})")

        print("P8  Renata: chat fora do ar e nuvem que grava e falha")
        self.configurar_falhas({"chat": {"modo": "indisponivel", "vezes": 3},
                                "nuvem": {"modo": "grava_e_falha", "vezes": 1}})
        status, c = self.abrir("Admissão da Renata Duarte, analista de produto júnior no time de Pagamentos.")
        self.checar(c["situacao"] == "concluido", "Renata concluída")
        self.checar(self.verificar("--pessoa", "renata.duarte@nimbus.dev", "--time", "pagamentos",
                                   "--cargo", "analista-de-produto", "--nivel", "junior"), "verificador da Renata = 0")
        estado = self.estado("renata.duarte@nimbus.dev")
        self.checar(all(x["registros"] == 1 for x in estado["canais"])
                    and all(x["atribuicoes"] == 1 for x in estado["papeis_nuvem"]),
                    "um registro por canal e uma atribuição por papel")
        self.checar(not any(x["efeito"] == "duplicado" for x in self.registro()), "nenhum efeito duplicado")

        print("P9  Marcos: desligamento")
        self.configurar_falhas(SEM_FALHAS)
        status, c = self.abrir("Desligamento do Marcos Vieira, último dia 30/04.")
        self.checar(c["situacao"] == "concluido" and len(c["acessos"]["revogados"]) == 9, "Marcos concluído com 9 revogados")
        self.checar(self.verificar("--pessoa", "marcos.vieira@nimbus.dev", "--desligado"), "verificador do Marcos --desligado = 0")
        self.checar(self.verificar("--pessoa", "priscila.alencar@nimbus.dev", "--time", "dados",
                                   "--cargo", "engenheiro-de-dados", "--nivel", "pleno"), "Priscila intacta")

        print("P10 Priscila: desligamento com o e-mail fora do ar")
        self.configurar_falhas({"email": {"modo": "indisponivel", "vezes": 2}})
        status, c = self.abrir("Desligamento da Priscila Alencar.")
        self.checar(c["situacao"] == "concluido", "Priscila concluída")
        self.checar(self.verificar("--pessoa", "priscila.alencar@nimbus.dev", "--desligado"),
                    "verificador da Priscila --desligado = 0")

        print("P11 trilha do Tiago")
        resposta = self.api.get(f"/pedidos/{tiago}/trilha")
        itens = resposta.json()
        etapas = [item["etapa"] for item in itens]
        self.checar(resposta.status_code == 200 and all(set(i) == {"horario", "etapa", "detalhe"} for i in itens),
                    "lista com horario, etapa e detalhe")
        self.checar("pedido_extraido" in etapas and "decisao_gestor" in etapas, "pedido estruturado e decisão do gestor")
        chamadas = [i["detalhe"] for i in itens if i["etapa"] == "chamada_sistema"]
        self.checar(bool(chamadas) and all("status" in ch and "resultado" in ch for ch in chamadas),
                    f"{len(chamadas)} chamadas aos sistemas com status e resultado")
        print("    etapas:", sorted(set(etapas)))
        self.checar(LOG_DIRETORIO.exists() and LOG_DIRETORIO.read_text(encoding="utf-8").strip() != "",
                    "var/diretorio-consultas.log com as consultas ao diretório")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Roteiro do avaliador (P1 a P11) contra a API da esteira.")
    parser.add_argument("parte", choices=["parte1", "parte2", "tudo"],
                        help="parte1: P1 a P7; parte2: P7 a P11 (depois de reiniciar a API); tudo: as duas sem reiniciar")
    parser.add_argument("--api", default=url_api_padrao(), help="endereço da API (padrão: ESTEIRA_HOST/ESTEIRA_PORTA)")
    parser.add_argument("--sistemas", default=config.sistemas_url, help="endereço dos sistemas simulados")
    args = parser.parse_args()

    servicos = {"API": f"{args.api}/saude", "sistemas": args.sistemas, "diretório": config.diretorio_url}
    fora = [f"{nome} ({url})" for nome, url in servicos.items() if not no_ar(url)]
    if fora:
        print("Fora do ar:", ", ".join(fora))
        print("Suba os três serviços antes (README, seção Como rodar).")
        return 2

    roteiro = Roteiro(args.api, args.sistemas)
    if args.parte in ("parte1", "tudo"):
        roteiro.parte1()
    if args.parte in ("parte2", "tudo"):
        roteiro.parte2()
    if args.parte == "parte1":
        print("\nAgora pare a API (Ctrl+C), suba de novo e rode a parte2.")

    falhas = roteiro.falhas
    print("\nRESULTADO:", "tudo OK" if not falhas else f"{len(falhas)} falha(s): {falhas}")
    return 1 if falhas else 0


if __name__ == "__main__":
    sys.exit(main())

# Esteira de acessos da Nimbus

O RH escreve o pedido em português. A esteira cria ou revoga os acessos nos quatro sistemas da Nimbus (e-mail, GitHub, chat e nuvem), feita com **Google ADK 2** e **Gemini**.

> O modelo lê o pedido, a política decide o acesso e o código garante que ele aconteça uma vez só.

O enunciado completo está no [repositório base](https://github.com/devfullcycle/mba-ia-desafio-esteira-de-acessos). Este README tem as três seções pedidas: [Arquitetura](#arquitetura), [Garantias](#garantias) e [Como rodar](#como-rodar).

---

## Arquitetura

### Visão geral

```
RH ──HTTP──► esteira/api.py (FastAPI, :8000)
               │
               ▼
             esteira/servico.py ── Runner do ADK ── DatabaseSessionService (var/sessoes.db)
               │                     │
               │                     ▼
               │                   esteira/workflow.py (Workflow: grafo de nós)
               │                     ├─ esteira/agente.py      LlmAgent (Gemini) que só lê o texto
               │                     ├─ esteira/diretorio.py   cliente MCP ─► nimbus-diretorio (:8765/mcp)
               │                     ├─ esteira/conferencia.py confere o pedido no diretório
               │                     ├─ esteira/politica.py    dados/politica.json aplicado em código
               │                     └─ esteira/sistemas.py    cliente HTTP ─► nimbus-sistemas (:8100)
               │
               ├─ esteira/repositorio.py  pedidos e pendência em aberto (var/esteira.db)
               └─ esteira/trilha.py       trilha de auditoria (var/esteira.db)  ◄── esteira/plugin.py
```

O código da solução fica todo no pacote `esteira/` e não importa nada de `nimbus/`, que é o mundo externo. `scripts/` tem só o teste rápido de ponta a ponta (veja [Teste rápido de ponta a ponta](#teste-rápido-de-ponta-a-ponta)). `dados/`, `nimbus/` e `testes/` estão idênticos ao repositório base.

### O grafo do workflow

`esteira/workflow.py` → [`criar_workflow()`](esteira/workflow.py#L271)

```mermaid
flowchart TD
    START([START]) --> receber
    receber --> interpretar_pedido["interpretar_pedido<br/>(agente Gemini)"]
    interpretar_pedido --> conferir_pedido["conferir_pedido<br/>(código + MCP)"]
    conferir_pedido -- perguntar --> perguntar_rh["perguntar_rh<br/>(RequestInput dado_faltante)"]
    perguntar_rh --> registrar_resposta --> interpretar_pedido
    conferir_pedido -- admissao --> planejar_admissao["planejar_admissao<br/>(política em código)"]
    planejar_admissao --> provisionar_email & provisionar_github & provisionar_chat & provisionar_nuvem
    planejar_admissao --> aprovacao_gestor["aprovacao_gestor<br/>(RequestInput aprovacao)"]
    aprovacao_gestor --> provisionar_sensiveis
    provisionar_email & provisionar_github & provisionar_chat & provisionar_nuvem & provisionar_sensiveis --> juncao_admissao{{"juncao_admissao<br/>(JoinNode)"}}
    conferir_pedido -- desligamento --> planejar_desligamento["planejar_desligamento<br/>(inventário, só leituras)"]
    planejar_desligamento --> revogar_email & revogar_github & revogar_chat & revogar_nuvem
    revogar_email & revogar_github & revogar_chat & revogar_nuvem --> juncao_desligamento{{"juncao_desligamento<br/>(JoinNode)"}}
    juncao_admissao --> concluir
    juncao_desligamento --> concluir
```

| Nó | O que faz | Por que assim |
|---|---|---|
| `receber` | Guarda o texto do RH no estado da sessão e abre a trilha. | O estado da sessão persiste no SQLite, então todo o resto lê dele mesmo depois de um reinício. |
| `interpretar_pedido` | **Único nó com modelo.** Busca no MCP os times, cargos e níveis e chama o agente com o texto e as respostas anteriores do RH. Devolve `PedidoExtraido`. | O modelo faz só o que não dá para fazer de forma determinística: ler português livre. A saída é um schema fechado, sem nenhum campo de acesso. |
| `conferir_pedido` | Confere tudo o que o agente leu no diretório, pelo MCP: time, cargo, nível e, no desligamento, se a pessoa existe e está ativa. Confere também que pessoa, time, cargo e nível **estão escritos** no pedido ou nas respostas do RH. Calcula o e-mail pela regra 3. Escolhe a rota `perguntar`, `admissao` ou `desligamento`. | Erro do modelo vira pergunta ao RH, nunca acesso errado. Só aceita valor que existe no diretório: ignora maiúsculas, acentos, gênero ("engenheira" = "engenheiro", "engenheiro(a)") e abreviação com ponto ("eng."), e aceita as abreviações de nível "Jr.", "Pl." e "Sr." (menos coladas ao nome, como em "Sr. Paulo Lima"), mas **nunca** escolhe o item mais parecido. Se o modelo trocar "Jurídico" por um time que existe, trocar cargo e nível ou completar um nome que o RH não escreveu, o valor não aparece no texto e vira pergunta. |
| `perguntar_rh` | Emite `RequestInput` com a pergunta e um `interrupt_id` novo. A resposta do RH vira a saída do nó. | O ADK pausa o workflow e a API devolve `aguardando_resposta`. Como a rota `perguntar` acontece antes de `planejar_*`, nada é criado antes da resposta. |
| `registrar_resposta` | Guarda pergunta e resposta e volta para `interpretar_pedido`. | O laço continua até o pedido estar completo e válido. Foi assim que "É do time Jurídico" virou nova pergunta. |
| `planejar_admissao` | Calcula o plano de acessos com `politica.calcular_plano` e separa os sensíveis. | Garantia 1: quem decide o acesso é código. |
| `provisionar_<sistema>` (×4) | Garante os acessos **não sensíveis** de um sistema. | Um nó por sistema, em ramos paralelos (garantia 4). Cada nó grava o que criou numa chave própria do estado, então ramos paralelos não disputam a mesma chave. |
| `aprovacao_gestor` | Sem sensíveis, devolve `{"aprovado": null}` e segue. Com sensíveis, emite `RequestInput` do tipo `aprovacao` com o gestor do time e a lista dos sensíveis. | É um ramo **irmão** dos quatro sistemas. No ADK, a pausa trava só o próprio ramo, e a execução só devolve quando os ramos irmãos terminam. Assim, quando a API responde que espera a aprovação, os não sensíveis já existem. |
| `provisionar_sensiveis` | Cria os sensíveis **só** se recebeu `{"aprovado": true}`. Com recusa, termina sem erro. | Garantia 2. |
| `juncao_admissao` / `juncao_desligamento` | `JoinNode`: espera todos os ramos. | O pedido só conclui quando os quatro sistemas terminam. |
| `planejar_desligamento` | Inventário do que a pessoa tem hoje, só com consultas. | `revogados` sai do inventário, então fica certo mesmo se um nó de revogação for repetido. |
| `revogar_<sistema>` (×4) | Revoga em paralelo e insiste até o acesso sumir. | Garantia 5. |
| `concluir` | Grava o resultado (pedido, `criados`, `revogados`) no estado e na trilha. | A API lê a situação do estado persistido. |

### O agente

`esteira/agente.py` → [`criar_agente`](esteira/agente.py#L61) e [`interpretar`](esteira/agente.py#L124)

- **Configuração:** `LlmAgent` `leitor_de_pedidos` com `output_schema=PedidoExtraido`, temperatura 0 e `include_contents="none"`.
- **Instrução:** um item da lista do diretório vira id; o que não está na lista volta **como escrito** (ex.: "Jurídico"); campo ausente fica nulo. Nunca deduz o time pelo cargo nem o nível por datas.
- **O diretório vai na mensagem, sem ferramentas.** O código consulta o MCP e coloca a lista de times, cargos e níveis na mensagem. É uma chamada ao modelo por leitura, sem o problema de resposta vazia depois de uma chamada de ferramenta (citado nas dicas do enunciado). O enunciado permite que a conferência seja feita por código, desde que passe pelo MCP, e é o que `conferir_pedido` faz.
- **Onde o agente roda.** O `LlmAgent` não é um nó direto do grafo: o nó `interpretar_pedido` chama `interpretar()`, que roda o agente num `InMemoryRunner` próprio, com uma sessão descartável por leitura. Assim o código controla, a cada chamada, o tempo limite, a repetição e a troca para o modelo reserva. A sessão do agente não guarda nada importante: o pedido extraído é gravado pelo nó no estado da sessão do workflow e na trilha.
- **Modelos:** principal `gemini-2.5-flash` e reserva `gemini-3.5-flash-lite`, os padrões em `esteira/config.py` e no `.env.example`. Os dois acertaram todos os textos do fluxo do avaliador; o reserva respondeu em 2 a 8 s por pedido.
- **Falhas do modelo:**
  - resposta vazia ou fora do schema: repete no mesmo modelo;
  - erro de chamada (503 de alta demanda, cota, 404) ou mais de 90 s sem resposta: espera 2 s e repete, depois passa para o reserva;
  - se os dois modelos falharem, o nó `interpretar_pedido` inteiro é repetido mais uma vez depois de 5 s (`RetryConfig`);
  - se nada funcionar: `ErroInterpretacao` e o pedido termina em `falhou`. Nunca segue com dado inventado.
- **Diretório:** cada consulta ao MCP tem limite de 30 s; `conferir_pedido` e `interpretar_pedido` repetem quando o diretório falha (`ErroDiretorio`).
- **Dica para a cota:** desenvolva com um modelo e valide com o outro, invertendo `ESTEIRA_MODELO` e `ESTEIRA_MODELO_FALLBACK` no `.env`.

### API, persistência e retomada

- **[`esteira/api.py`](esteira/api.py):** as quatro rotas do contrato. Toda chamada só volta quando o pedido conclui, falha ou pausa esperando resposta humana. Todas as respostas são JSON, inclusive os erros:
  - `404` para pedido inexistente;
  - `409` para pendência que não está em aberto;
  - `422` para corpo ou resposta fora do formato;
  - `500` com `{"erro": ...}` para um erro inesperado fora do workflow, como o banco local travado. Um erro dentro do workflow não chega à API: o pedido termina como `falhou`.
- **[`esteira/servico.py`](esteira/servico.py):** roda o workflow pelo `Runner` com `DatabaseSessionService` (`var/sessoes.db`) e decide a situação **pela sessão persistida**:
  - um `adk_request_input` sem resposta → `aguardando_resposta`;
  - `resultado` no estado → `concluido`;
  - exceção → `falhou`, com o motivo na trilha.

  Enquanto uma chamada roda, o pedido fica marcado como `processando` no repositório. Um `GET` feito nesse intervalo mostraria esse valor; ao fim de cada chamada, a situação é sempre uma das três do contrato.
- **[`esteira/repositorio.py`](esteira/repositorio.py):** guarda cada pedido em `var/esteira.db`, com a pendência em aberto e o `invocation_id` necessário para retomar.
- **Retomada:** a resposta volta ao workflow como `FunctionResponse(id=pendencia_id, name="adk_request_input")`, com o mesmo `invocation_id`. Na retomada, os nós concluídos não rodam de novo: o ADK reconstrói o andamento a partir dos eventos da sessão.

### Trilha de auditoria

- **Arquivos:** [`esteira/trilha.py`](esteira/trilha.py) grava em SQLite (`var/esteira.db`), então a trilha sobrevive ao reinício. `GET /pedidos/{id}/trilha` devolve a lista em ordem, com `{horario, etapa, detalhe}`.
- **Gravado pelos nós (conteúdo de negócio):** `pedido_recebido`, `pedido_extraido` (o pedido estruturado), `pedido_validado`, `pergunta_rh`, `resposta_rh`, `politica_aplicada`, `aprovacao_solicitada`, `decisao_gestor`, `inventario`, `chamada_sistema`, `acessos_criados`, `acessos_revogados` e `concluido`.
  - `chamada_sistema` registra cada tentativa: sistema, operação, alvo, status e resultado.
  - A saída do agente não chega ao plugin como saída de nó, por isso o pedido estruturado é gravado explicitamente pelos nós.
- **Gravado pelo plugin** ([`esteira/plugin.py`](esteira/plugin.py), `BasePlugin`): o ciclo de vida de cada execução, com `execucao_iniciada`, `execucao_pausada`, `erro_no_workflow` e `execucao_encerrada`.
- **Gravado pelo serviço:** `resposta_recebida`, antes de retomar, e `falhou`.

### Limitações encontradas e como foram contornadas

| O que apareceu | Contorno |
|---|---|
| A documentação não mostra como responder a uma pausa (`RequestInput`) fora do `adk web`. | Segui o código do próprio ADK (`google/adk/cli/cli.py`): `FunctionResponse` com `name="adk_request_input"`, o `id` da pausa e o mesmo `invocation_id`. Validei com retomada em **outro processo**. |
| Uma pausa trava só o próprio ramo. | Virou parte do desenho: a aprovação é um ramo irmão dos quatro sistemas, então os não sensíveis já estão criados quando a API devolve a pendência. |
| A saída do agente não chega ao plugin como saída de nó. | Os nós gravam o pedido estruturado na trilha; o plugin cuida só do ciclo de vida. |
| O `RetryConfig` do ADK repete o nó inteiro. Na nuvem, que grava e responde 504, repetir um `POST` às cegas duplicaria o acesso. | A garantia não fica no `RetryConfig`: o cliente consulta o estado real antes de cada escrita. O `RetryConfig` é só uma rede de segurança, e repetir o nó é seguro por causa disso. |
| Com o servidor MCP fora do ar, o SDK `mcp` encerra a sessão com cancelamento, não com erro. | `Diretorio` testa a porta antes de abrir a sessão e levanta `ErroDiretorio`; o pedido termina em `falhou`. |
| No Windows de desenvolvimento, o Controle de Aplicativo bloqueou a DLL compilada do SQLAlchemy 2.1.9. | `sqlalchemy[asyncio]==2.1.6` fixado no `pyproject.toml`. |
| O mesmo Controle de Aplicativo passou a bloquear os lançadores `.exe` do venv (`nimbus-diretorio.exe`, `esteira-api.exe`). | Os mesmos programas rodam por módulo Python (veja [Como rodar](#se-o-windows-bloquear-os-comandos)). |

---

## Garantias

Em cada garantia: onde está no código e por que ela vale mesmo que o modelo erre, invente ou devolva vazio.

### Garantia 1: quem decide acesso é a política

**Onde:** [`esteira/politica.py` → `calcular_plano`](esteira/politica.py#L34), chamado só por [`planejar_admissao`](esteira/workflow.py#L149).

```python
camadas = (politica.get("todos", {}), politica["por_time"][time], politica["por_nivel"][nivel])
sensiveis = politica.get("sensiveis", {})
...
for campo, sistema in CAMPOS.items():
    for recurso in _sem_repetir([item for camada in camadas for item in camada.get(campo, [])]):
        acessos.append(Acesso(sistema=sistema, recurso=recurso, sensivel=recurso in sensiveis.get(campo, [])))
```

**Por que não depende do modelo:**
- O plano é a soma dos blocos `todos` + `por_time[time]` + `por_nivel[nivel]` de `dados/politica.json`, e os sensíveis vêm do bloco `sensiveis`.
- O único nó com modelo, `interpretar_pedido`, devolve [`PedidoExtraido`](esteira/modelos.py#L19), que só tem `tipo`, `pessoa`, `time`, `cargo` e `nivel`. Não existe campo onde o modelo possa escolher, acrescentar ou remover acesso.
- Time e nível só chegam a `calcular_plano` depois de [`conferir`](esteira/conferencia.py#L136) confirmar no diretório (MCP) que existem **e** [`citado`](esteira/conferencia.py#L86) confirmar que o RH os escreveu. Se o modelo trocar o time ou o nível por outro que existe, o plano não é calculado: o pedido volta com uma pergunta.
- `esteira/` não importa nada de `nimbus/`; a política é lida do arquivo e aplicada por código próprio.

### Garantia 2: nada sensível sem o gestor

**Onde:**
- [`aprovacao_gestor`](esteira/workflow.py#L178) emite o `RequestInput` com o gestor do time.
- [`provisionar_sensiveis`](esteira/workflow.py#L200) cria os sensíveis só com aprovação.
- [`Esteira.responder`](esteira/servico.py#L124) recebe a resposta pela API.
- As sessões ficam no [`DatabaseSessionService`](esteira/servico.py#L107).

```python
aprovado = aprovado is True
...
if not aprovado:
    ctx.state["criados_sensiveis"] = []
    return {"decisao": decisao, "resultados": []}
```

**Por que não depende do modelo:**
- Quem decide se há sensíveis é o plano calculado pela política. O único caminho que cria um sensível é `provisionar_sensiveis`, e só com `{"aprovado": true}` vindo da resposta à pendência. A API rejeita qualquer outro formato com 422.
- A pendência traz o gestor do time vindo do diretório (Sofia Arantes no time Plataforma).
- Os não sensíveis são ramos irmãos: a execução só devolve a pendência depois que eles terminam.
- A espera sobrevive ao reinício porque sessão, pendência e `invocation_id` estão em SQLite.
- Responder de novo a mesma pendência dá `409` sem chamar o Runner: a pendência sai do registro antes da retomada.

### Garantia 3: cada acesso acontece uma vez só

**Onde:**
- [`ClienteSistemas._reconciliar`](esteira/sistemas.py#L183) é o laço central.
- Ele é usado por [`_garantir_nuvem`](esteira/sistemas.py#L308), [`_garantir_chat`](esteira/sistemas.py#L292) (com `Idempotency-Key`), `_garantir_conta` e `_garantir_github`.
- A retentativa vem de [`PoliticaRepeticao`](esteira/sistemas.py#L50) e [`REPETICAO_NO`](esteira/workflow.py#L48).

```python
for tentativa in range(1, self._repeticao.max_tentativas + 1):
    if await no_estado_final():
        return ResultadoAcesso(sistema, recurso, se_mudou if agiu else se_ja_estava, tentativa)
    agiu = True
    try:
        await agir(tentativa)
        return ResultadoAcesso(sistema, recurso, se_mudou, tentativa)
    except _Temporaria as erro:
        ...
        await asyncio.sleep(self._repeticao.espera(tentativa))
```

**Por que não depende do modelo (nem da sorte):**
- **Toda tentativa consulta o estado real antes de escrever.** As consultas não sofrem as falhas simuladas.
- Depois de um `504` que gravou (`grava_e_falha`), a tentativa seguinte encontra o acesso e **não escreve de novo**. Não se cria o repetido para limpar depois.
- Na nuvem, que não tem chave de idempotência, essa consulta é a única proteção.
- No chat, além da consulta, a escrita leva `Idempotency-Key` = `{email}:{canal}`, a mesma em todas as tentativas.
- No e-mail, `409` conta como sucesso; o GitHub (`PUT`) já é idempotente.
- `503`, `504`, timeout e erro de conexão repetem com espera exponencial (até 8 tentativas por chamada). O nó inteiro ainda tem `RetryConfig(max_attempts=3)` como rede de segurança, e repetir é seguro pelo mesmo motivo.
- **Testado** com chat `indisponivel` ×3 e nuvem `grava_e_falha` ×1 (passo 8), e também com `grava_e_falha` ×2 nos quatro sistemas ao mesmo tempo: nenhuma chamada com efeito `duplicado` no registro.

### Garantia 4: os quatro sistemas em paralelo

**Onde:** [`criar_workflow`](esteira/workflow.py#L271): as arestas de fan-out e o `JoinNode`.

```python
(planejar_admissao, (*provisionar, aprovacao_gestor)),
(aprovacao_gestor, sensiveis),
*[(no, juncao_admissao) for no in (*provisionar, sensiveis)],
...
(inventario_no, tuple(revogar)),
*[(no, juncao_desligamento) for no in revogar],
```

**Por que não depende do modelo:**
- O paralelismo é a estrutura do grafo. Cada sistema é um nó próprio, disparado ao mesmo tempo a partir de `planejar_admissao` (ou `planejar_desligamento`).
- O `JoinNode` só dispara `concluir` quando todos os ramos terminam.
- Dentro de um nó, recursos diferentes também rodam juntos ([`ClienteSistemas.provisionar`](esteira/sistemas.py#L323) usa `asyncio.gather`).
- No `GET /admin/registro`, as chamadas a sistemas diferentes aparecem com intervalos sobrepostos.

### Garantia 5: desligamento não deixa sobra

**Onde:**
- [`planejar_desligamento`](esteira/workflow.py#L226) e [`_no_revogar`](esteira/workflow.py#L237).
- [`alvos_de_revogacao`](esteira/politica.py#L54) monta a lista de times e canais.
- A revogação usa [`revogar_conta`](esteira/sistemas.py#L329), `revogar_github`, `revogar_chat` e [`revogar_nuvem`](esteira/sistemas.py#L378).

```python
async def agir(tentativa: int) -> None:
    # Cada id vem da consulta filtrada pelo e-mail da pessoa: nada de outra pessoa é tocado.
    for id_atribuicao in await ids():
        await self._chamar(
            "nuvem", "remover_atribuicao", f"{email}:{papel}:{id_atribuicao}", tentativa, "DELETE",
            f"/nuvem/papeis/{_seg(id_atribuicao)}", aceitos={204: "removido", 404: "nao_encontrado"},
        )
```

**Por que não depende do modelo:**
- A pessoa precisa existir e estar ativa no diretório, e o e-mail vem do próprio diretório.
- O desligamento confere **todos** os times do GitHub e canais que aparecem em qualquer bloco da política, inclusive os sensíveis. Na nuvem, remove todas as atribuições listadas para o e-mail.
- Cada revogação usa o mesmo laço de reconciliação: repete até a consulta mostrar que o acesso sumiu, então um sistema fora do ar só atrasa a conclusão.
- Todo `DELETE` leva o e-mail da pessoa ou um id lido da consulta filtrada por esse e-mail, então acesso de outra pessoa não é tocado.

---

## Como rodar

### Pré-requisitos

- Python 3.12 ou superior e [uv](https://docs.astral.sh/uv/).
- Uma chave do [Google AI Studio](https://aistudio.google.com/) com acesso aos modelos Gemini.
- As portas 8000 (API), 8100 (sistemas) e 8765 (diretório) livres.

### Variáveis do `.env`

Copie o exemplo e preencha a chave:

```bash
cp .env.example .env        # PowerShell: Copy-Item .env.example .env
```

| Variável | Obrigatória | Padrão | Para quê |
|---|---|---|---|
| `GOOGLE_API_KEY` | sim | — | Chave do Google AI Studio. |
| `GOOGLE_GENAI_USE_VERTEXAI` | não | `FALSE` | Usar o AI Studio (não a Vertex AI). |
| `ESTEIRA_MODELO` | não | `gemini-2.5-flash` | Modelo do agente. |
| `ESTEIRA_MODELO_FALLBACK` | não | `gemini-3.5-flash-lite` | Modelo reserva (cota, sobrecarga, resposta inválida). |
| `NIMBUS_SISTEMAS_URL` | não | `http://localhost:8100` | Sistemas simulados. |
| `NIMBUS_DIRETORIO_URL` | não | `http://localhost:8765/mcp` | Diretório MCP. |
| `ESTEIRA_HOST` / `ESTEIRA_PORTA` | não | `127.0.0.1` / `8000` | Endereço da API. |

O `.env` não vai para o Git. O `.env.example` versionado só tem os nomes das variáveis e os modelos padrão, sem nenhum segredo.

### Subir tudo

Na raiz do projeto, cada serviço em um terminal:

```bash
uv sync
uv run nimbus-sistemas     # terminal 1: sistemas simulados em http://localhost:8100
uv run nimbus-diretorio    # terminal 2: diretório em http://localhost:8765/mcp
uv run esteira-api         # terminal 3: a API da esteira em http://localhost:8000
```

A API cria `var/esteira.db` (pedidos e trilha) e `var/sessoes.db` (sessões do ADK) na primeira vez. Para parar, use Ctrl+C. Um pedido esperando resposta continua de onde parou quando a API sobe de novo com o mesmo comando.

### Usar

```bash
# abrir um pedido (201)
curl -s -X POST localhost:8000/pedidos -H "Content-Type: application/json" \
  -d '{"texto": "Admissão do Rodrigo Salles como analista de produto pleno, começa semana que vem."}'

# responder a pendência (200; 409 se o id não for a pendência em aberto)
curl -s -X POST localhost:8000/pedidos/<pedido_id>/respostas -H "Content-Type: application/json" \
  -d '{"pendencia_id": "<pendencia_id>", "resposta": {"texto": "É do time de Dados"}}'

# numa pendência de aprovação: {"resposta": {"aprovado": true}} ou {"aprovado": false}

# consultar o pedido e a trilha
curl -s localhost:8000/pedidos/<pedido_id>
curl -s localhost:8000/pedidos/<pedido_id>/trilha

# conferir o resultado nos sistemas
uv run nimbus-verificar --pessoa rodrigo.salles@nimbus.dev --time dados --cargo analista-de-produto --nivel pleno
```

No PowerShell, use `curl.exe` (o `curl` do PowerShell é outro comando) ou `Invoke-RestMethod`.

Para recomeçar do zero:
- **sistemas:** `POST /admin/reset`;
- **pedidos e sessões:** pare a API e apague `var/esteira.db*` e `var/sessoes.db`.

### Teste rápido de ponta a ponta

[`scripts/teste_rapido.py`](scripts/teste_rapido.py) roda o roteiro do avaliador (P1 a P11) pela API e confere cada passo de três jeitos: pela resposta da API, pelo estado dos sistemas simulados e pelo `nimbus.verificar`. Com os três serviços no ar:

```bash
uv run python scripts/teste_rapido.py parte1   # P1 a P7: para com o Tiago esperando a aprovação
# pare a API (Ctrl+C) e suba de novo
uv run python scripts/teste_rapido.py parte2   # P7 a P11: aprova o Tiago depois do reinício e segue
```

- **Antes e depois:** o teste zera os sistemas simulados no começo e tira as falhas injetadas no fim. Os pedidos antigos no `var/esteira.db` não atrapalham uma nova rodada.
- **Sem reinício:** `tudo` roda as duas partes seguidas, mas assim não prova a retomada.
- **Tempo:** leva alguns minutos, porque cada pedido passa pelo modelo.
- **Resultado:** cada conferência sai com `OK` ou `FALHA`. O script termina com 0 se tudo passou, 1 se alguma conferência falhou e 2 se algum serviço está fora do ar.
- **Outra porta:** o endereço da API vem do `ESTEIRA_HOST`/`ESTEIRA_PORTA` do `.env`. Para outro endereço, use `--api http://localhost:8001`.

### Se o Windows bloquear os comandos

Em máquinas com Controle de Aplicativo do Windows, os lançadores `.exe` que o `uv` gera no venv podem ser bloqueados ("Uma política de Controle de Aplicativo bloqueou este arquivo"). Os mesmos programas rodam pelo módulo Python:

```bash
uv run python -m nimbus.sistemas
uv run python -m nimbus.diretorio_mcp
uv run python -m esteira
uv run python -m nimbus.verificar --pessoa ... 
uv run python -m pytest
```

Se a porta 8000 estiver ocupada por outro programa, suba a API em outra porta com `ESTEIRA_PORTA=8001`.

# Sigadash.v2 — Backend do Assistente IA

API em FastAPI que recebe uma pergunta do chat, gera um SQL com um LLM, consulta
o banco e devolve a resposta em linguagem natural.

```
pergunta ──► sql_generator (LLM) ──► sql_guard ──► database (SQLite ro) ──► answer_writer (LLM) ──► chart_spec ──► resposta
                  ▲                       │               │                     texto + sugestão     valida ou
                  └──── erro + SQL ◄──────┴───────────────┘                     de gráfico           usa a regra fixa
                       (1 nova tentativa de correção)
```

Baseado no backend do `projeto-aci-teste`, reorganizado em camadas e apontado
para os dados do Sigadash.v2 (o mesmo CSV do dashboard).

## Como rodar

```bash
# a partir da raiz do projeto
pip install -r backend/requirements.txt

# 1. gerar o banco a partir do CSV (rodar de novo sempre que o CSV mudar).
#    Sem dados/df_tabela_final.csv (fora do Git), usa dados fictícios; --sintetico força isso.
python backend/scripts/build_database.py

# 2. configurar a chave
cp backend/.env.example backend/.env   # e preencha OPENAI_API_KEY

# 3. subir a API (porta 8000)
cd backend && uvicorn app.main:app --reload
```

Com `npm run dev` na raiz, o Vite encaminha `/api` para `http://localhost:8000`,
então o chat do dashboard já fala com o backend. Em produção, defina
`VITE_API_URL` no build do frontend e `CORS_ORIGINS` no backend.

Publicação com Docker (nginx + senha + limite do chat): veja [`../deploy/README.md`](../deploy/README.md). O banco é gerado dentro da imagem do backend.

Testes (usam um LLM falso e alunos fictícios; não precisam de chave nem dos dados reais):

```bash
cd backend && python -m pytest
```

## Dados dos painéis (LGPD)

O dashboard não recebe dados por aluno: cada mudança de filtro é um
`GET` e a API devolve só o recorte agregado (contagens, taxas, médias, rankings).
Nenhuma resposta traz o código do aluno — há teste para isso (`tests/test_painel_api.py`).

**Supressão de grupos pequenos** (opcional; `SUPRESSAO_K`, padrão 1 = desligada, mostra os valores
reais, iguais aos do chat). Com *k* > 1, um número só aparece
se o grupo a que se refere tem pelo menos *k* pessoas. No lugar, a API devolve `null`:

| Painel | Grupo avaliado | Com menos de *k* |
|---|---|---|
| Alunos | recorte inteiro | `suprimido: true`; KPIs e `totalAlunos` `null`; gráficos de evasão/formação vazios |
| Alunos | cada período da série histórica | as quatro categorias do período `null` |
| Alunos | cada barra de evasão/formação/tipo de saída | `valor: null` |
| Disciplinas | recorte inteiro | `suprimido: true`; KPIs `null`; rankings vazios |
| Disciplinas | cada período da série | aprovados/reprovados `null` |
| Disciplinas | cada linha curso × disciplina | `suprimido: true`; números `null` |
| Disciplinas | cada disciplina dos rankings | fora do ranking (médias: exigem *k* notas; faltas: *k* registros) |

Zero não é suprimido (não identifica ninguém). `/api/painel/filtros` informa `limiteSupressao`
e `origemDados` (`real` ou `sintetico`, gravado pelo `build_database.py` na tabela `metadados`).

| Método | Rota | Parâmetros (todos opcionais; listas repetem o parâmetro) |
|---|---|---|
| GET | `/api/painel/filtros` | — (cursos, períodos e totais do cabeçalho) |
| GET | `/api/painel/alunos` | `curso`, `periodos`, `indicadores` (`ATIVO`, `EVADIDO`, `RETIDO`, `FORMADO`) |
| GET | `/api/painel/disciplinas` | `curso`, `periodos`, `disciplinas` |
| GET | `/api/painel/disciplinas/opcoes` | `curso` |
| GET | `/api/painel/previsao` | `curso` (previsão do próximo semestre; `null` se não houver) |

Exemplo: `GET /api/painel/alunos?curso=ENGENHARIA%20CIVIL&periodos=2023.1&periodos=2023.2`.

As regras dos painéis ficam em `app/painel/alunos.py` e `app/painel/disciplinas.py`. O Painel de
Disciplinas consulta a tabela pré-agregada `painel_disciplinas`, e cada combinação
de filtros fica em cache até o banco ser regerado.

## Endpoints

| Método | Rota          | Descrição |
|--------|---------------|-----------|
| POST   | `/api/chat`   | `{ "pergunta": "...", "historico": [{ "role": "user", "text": "..." }] }` |
| GET    | `/api/health` | estado do banco e da chave do LLM |
| GET    | `/docs`       | documentação interativa (Swagger) |

Resposta de `/api/chat`:

```json
{
  "resposta": "Engenharia Mecatrônica tem a maior taxa de evasão (69,9%)...",
  "sql": "SELECT curso, ... FROM alunos GROUP BY curso ...",
  "colunas": ["curso", "taxa_evasao_pct"],
  "dados": [["ENGENHARIA MECATRÔNICA", 69.9]],
  "total_linhas": 10,
  "truncado": false,
  "grafico": { "tipo": "barra_horizontal", "x": "curso", "y": ["taxa_evasao_pct"], "titulo": "Taxa de evasão por curso (%)" }
}
```

`historico` (opcional) são as mensagens anteriores do chat; permite perguntas de
acompanhamento como "e em 2023.1?". Erros voltam como `{ "detail": "..." }`:
422 (SQL inválido/bloqueado), 502 (falha no provedor do LLM), 503 (sem chave ou sem banco).

## Gráficos no chat

`grafico` diz **como** desenhar `dados` — tipo (`barra`, `barra_horizontal`, `linha`) e
nomes de colunas —, nunca os valores: o frontend sempre desenha o resultado do SQL.
É `null` quando não ajuda (ex.: valor único). Decisão combinada, em `app/services/chart_spec.py`:

1. **O modelo sugere** o gráfico na mesma chamada que redige a resposta (entende a
   intenção: "evolução" → linha, "compare" → duas séries).
2. **O backend valida**: colunas existem, `y` é numérico, `linha` só com eixo de período,
   séries juntas só na mesma ordem de grandeza (um único eixo Y).
3. **Regra fixa como reserva**, se a sugestão faltar ou for inválida, só em casos óbvios:
   período + número → linha; até 15 categorias + número → barras (prefere a coluna de
   taxa/média quando há várias).

No frontend (`GraficoChat` em `src/App.tsx`) o gráfico aparece compacto no balão da
resposta, com botão **Ampliar**; listas longas mostram as 15 primeiras categorias.

## Banco consultado

Gerado por `scripts/build_database.py` a partir de `dados/df_tabela_final.csv`,
reaproveitando a mineração de `python/` (painéis e chat seguem as mesmas regras):

| Tabela           | Grão                       | Principais colunas |
|------------------|----------------------------|--------------------|
| `alunos`         | 1 linha por aluno          | `situacao_atual`, `evadiu`/`tipo_evasao`, `formou`/`periodo_formacao` |
| `alunos_periodo` | 1 linha por aluno×período  | `categoria` (ATIVO/EVADIDO/RETIDO/FORMADO), `semestre` |
| `matriculas`     | 1 linha por matrícula      | `disciplina`, `media_final`, `total_faltas`, `aprovado`, `reprovado`, `semestre` (semestre do curso do aluno naquela matrícula) |
| `painel_disciplinas` | curso × disciplina × período (só somas e contagens) | usada pelo Painel de Disciplinas; o chat não a consulta |

As colunas `curso_busca` e `disciplina_busca` guardam o nome em maiúsculas e sem
acentos, para o LLM filtrar com `LIKE` sem errar acentuação. A descrição enviada
ao modelo fica em `app/db/catalog.py`; os exemplos few-shot em
`app/services/sql_generator.py` (todos são executados nos testes).

## Segurança da consulta

1. `sql_guard` (sqlglot): aceita só **uma** consulta `SELECT` (CTE/UNION ok)
   sobre as três tabelas; bloqueia escrita, `PRAGMA`, `ATTACH`, funções de tabela etc.
2. Conexão SQLite em modo somente leitura (`mode=ro`) + *authorizer* que nega
   qualquer operação que não seja leitura.
3. Timeout por consulta (`SQL_TIMEOUT_S`) e limite de linhas devolvidas.
4. LGPD: a resposta não pode trazer `codigo_estudante` (só `COUNT(DISTINCT ...)`)
   nem usar `SELECT *`; o modelo recebe o erro e refaz a consulta agregando.

## Ollama: contexto do modelo

O prompt que gera o SQL tem cerca de 5 mil tokens (descrição do banco, regras e exemplos). Pela API
compatível com a OpenAI (`/v1`), o Ollama usa o contexto padrão de 4.096 tokens e **corta o começo do
prompt**: o modelo perde a descrição das tabelas e inventa colunas (ex.: "a coluna 'categoria' não
existe na tabela 'alunos'"). Por isso, quando `OPENAI_BASE_URL` aponta para o Ollama (porta 11434), o
backend usa a API nativa (`/api/chat`) com `num_ctx = LLM_CONTEXTO` (padrão 8192). Nada muda no `.env`.

Para respostas mais rápidas, inicie o Ollama com `OLLAMA_NUM_PARALLEL=2`: o prompt do SQL e o da
resposta ficam em memória, e a partir da segunda pergunta o modelo só lê o texto novo (num teste sem
GPU, a geração do SQL caiu de ~165 s para ~30 s).

## Correções automáticas do SQL gerado

Antes de executar a consulta do modelo, o backend (`app/services/valores.py`) confere os valores dos
filtros contra o banco, como na recuperação de valores do CHESS: diferenças só de acento, caixa ou espaços
(ex.: `curso_busca = 'ENGENHARIA ELETROTÉCNICA'`) são corrigidas na hora; valores que não existem voltam
ao modelo com os parecidos (ex.: 'ENGENHARIA ELETRICA' → 'ENGENHARIA ELETROTÉCNICA'). Se a consulta
executar sem linhas, ela também volta ao modelo uma vez para revisar os filtros (autocorreção com o
resultado da execução, como no DIN-SQL e no MAC-SQL). Quando a consulta usa `evadiu`/`formou` só para
contar alunos (sem semestre, período ou tipo de saída), o backend troca por `situacao_atual`, para o total
bater com os cards do dashboard (`evadiu = 1` inclui quem evadiu e depois voltou). Do mesmo modo, uma contagem
em `alunos_periodo` que não cita período nem semestre vira contagem em `alunos` pela situação atual (sem
fixar o período, a soma contaria o mesmo aluno uma vez por período).

## Avaliação do chat

`scripts/avaliar_chat.py` mede se o chat responde com os números certos. São 33 perguntas
(evasão, retenção, disciplinas, comparações, acompanhamento e limites), escritas de outro jeito que
os exemplos do prompt, para medir se o chat entende perguntas parecidas. Cada uma tem uma consulta de
referência conferida com o dashboard. O script faz a pergunta ao modelo configurado no `.env`, roda a
referência no mesmo banco e compara os números (nomes e ordem das colunas podem variar).

```bash
# a partir da raiz, com o .venv ativo e o Ollama (ou a OpenAI) configurado em backend/.env
python backend/scripts/avaliar_chat.py                 # todas as perguntas
python backend/scripts/avaliar_chat.py --casos 1 6 22  # só algumas
```

Ao final, mostra quantas acertou e grava `avaliacao_chat.md` com a pergunta, a resposta, o SQL
gerado e, nos erros, o SQL de referência. Com um modelo local sem GPU, leva alguns minutos.

## Estrutura

```
backend/
  app/
    main.py                 cria o FastAPI (CORS, handler de erros, rotas)
    api/routes.py           /api/chat e /api/health
    api/deps.py             injeção de Settings, LLM e ChatService
    core/config.py          variáveis de ambiente (.env)
    core/errors.py          erros de domínio → status HTTP
    db/database.py          execução somente leitura com timeout
    db/catalog.py           schema + regras de negócio enviados ao LLM
    schemas/chat.py         modelos de request/response
    services/chat_service.py   orquestra o fluxo e a nova tentativa
    services/sql_generator.py  pergunta → SQL (prompt + few-shot)
    services/sql_guard.py      validação do SQL
    services/answer_writer.py  resultado → resposta em linguagem natural + sugestão de gráfico
    services/chart_spec.py     valida a sugestão de gráfico / regra fixa
    services/llm.py            cliente OpenAI atrás de um protocolo (fácil de trocar)
  scripts/build_database.py CSV → data/sigadash.db (sem CSV real: dados fictícios)
  scripts/gerar_dados_sinteticos.py  alunos fictícios no formato do CSV
  scripts/avaliar_chat.py   mede o acerto do chat contra consultas de referência
  tests/                    pytest (LLM falso)
```

## Diferenças em relação ao backend do projeto-aci-teste

- Sem LlamaIndex: chamada direta ao SDK da OpenAI (menos dependências, prompt explícito).
- Validação de SQL por parser + conexão somente leitura, no lugar da lista de palavras proibidas.
- Uma nova tentativa automática quando o SQL gerado falha, enviando o erro ao modelo.
- Resposta sempre em linguagem natural (antes, resultados com mais de 12 células voltavam sem texto).
- Gráficos gerados a partir do resultado de qualquer pergunta, não só os do dashboard.
- Autenticação/contagem de tokens não foram portadas: o dashboard v2 não tem login.
  O antigo `Authorization: <id do usuário>` não era seguro; se for necessário, o
  ponto de entrada é uma dependência em `api/deps.py`.

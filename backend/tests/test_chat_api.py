import pytest

from app.core.config import Settings
from app.services.answer_writer import SEM_RESULTADOS
from app.services.chat_service import SEM_CONSULTA_VALIDA, FORA_DO_ESCOPO
from tests.conftest import FakeLLM


def test_fluxo_completo(make_client):
    llm = FakeLLM([
        {"relevante": True, "sql": "SELECT curso, COUNT(*) AS total FROM alunos GROUP BY curso"},
        "Há alunos de Engenharia Mecânica na amostra.",
    ])
    r = make_client(llm).post("/api/chat", json={"pergunta": "Quantos alunos por curso?"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["resposta"] == "Há alunos de Engenharia Mecânica na amostra."
    assert body["colunas"] == ["curso", "total"]
    assert body["total_linhas"] == len(body["dados"]) > 0
    assert body["sql"].startswith("SELECT curso")
    # o resultado da consulta foi enviado ao LLM para redigir a resposta
    assert "ENGENHARIA" in llm.chamadas[1]["messages"][0]["content"]
    assert llm.chamadas[0]["json_mode"] is True


def test_historico_vai_para_o_gerador_de_sql(make_client):
    llm = FakeLLM([{"relevante": True, "sql": "SELECT 1 AS x"}, "ok"])
    make_client(llm).post(
        "/api/chat",
        json={
            "pergunta": "E em 2023.1?",
            "historico": [
                {"role": "user", "text": "Média de Cálculo 1 em 2022.2?"},
                {"role": "assistant", "text": "A média foi 5,2."},
            ],
        },
    )
    msgs = llm.chamadas[0]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[-1]["content"] == "E em 2023.1?"


def test_conversa_longa_nao_e_recusada(make_client):
    """Antes, mais de 20 mensagens no histórico (ou uma resposta muito longa) davam erro 422."""
    llm = FakeLLM([{"relevante": True, "sql": "SELECT 1 AS x"}, "ok"])
    historico = [{"role": "user" if i % 2 == 0 else "assistant", "text": f"msg {i}"} for i in range(40)]
    historico[-1]["text"] = "x" * 10_000
    r = make_client(llm).post("/api/chat", json={"pergunta": "E agora?", "historico": historico})
    assert r.status_code == 200, r.text
    msgs = llm.chamadas[0]["messages"]
    assert msgs[-1]["content"] == "E agora?"
    assert "msg 0" not in [m["content"] for m in msgs]  # só as mais recentes viram contexto
    assert all(len(m["content"]) <= 4000 for m in msgs)


def test_pergunta_fora_do_escopo(make_client):
    llm = FakeLLM([{"relevante": False, "sql": None}])
    r = make_client(llm).post("/api/chat", json={"pergunta": "Quem é mais engraçado, Chaves ou Quico?"})
    assert r.status_code == 200
    assert r.json()["resposta"] == FORA_DO_ESCOPO
    assert r.json()["sql"] is None


def test_pedido_destrutivo_e_bloqueado(make_client):
    llm = FakeLLM([{"relevante": True, "sql": "DROP TABLE alunos"}, {"relevante": True, "sql": "DELETE FROM alunos"}])
    r = make_client(llm).post("/api/chat", json={"pergunta": "Apague todas as tabelas"})
    assert r.status_code == 422
    assert "leitura" in r.json()["detail"]


def test_corrige_sql_apos_erro(make_client):
    llm = FakeLLM([
        {"relevante": True, "sql": "SELECT coluna_inexistente FROM alunos"},
        {"relevante": True, "sql": "SELECT COUNT(*) AS total FROM alunos"},
        "Existem alunos na base.",
    ])
    r = make_client(llm).post("/api/chat", json={"pergunta": "Quantos alunos existem?"})
    assert r.status_code == 200, r.text
    assert r.json()["colunas"] == ["total"]
    correcao = llm.chamadas[1]["messages"][-1]["content"]
    assert "coluna_inexistente" in correcao


def test_resultado_vazio_nao_chama_o_redator(make_client):
    """Período inexistente: o modelo é avisado (valor inexistente, depois consulta vazia) e, se insistir,
    o chat responde que não encontrou registros, sem chamar o redator."""
    sql = {"relevante": True, "sql": "SELECT AVG(media_final) AS m FROM matriculas WHERE periodo_letivo = '1900.1'"}
    llm = FakeLLM([sql, sql, sql])
    r = make_client(llm).post("/api/chat", json={"pergunta": "Média em 1900.1?"})
    assert r.json()["resposta"] == SEM_RESULTADOS
    assert len(llm.chamadas) == 3
    assert "não existem no banco" in llm.chamadas[1]["messages"][-1]["content"]
    assert "não retornou nenhuma linha" in llm.chamadas[2]["messages"][-1]["content"]


def test_sem_chave_openai_responde_503(make_client, db_path):
    sem_chave = Settings(_env_file=None, openai_api_key=None, database_path=db_path)
    r = make_client(None, sem_chave).post("/api/chat", json={"pergunta": "Quantos alunos?"})
    assert r.status_code == 503
    assert "OPENAI_API_KEY" in r.json()["detail"]


def test_pergunta_vazia_e_rejeitada(make_client):
    r = make_client(FakeLLM([])).post("/api/chat", json={"pergunta": ""})
    assert r.status_code == 422


def test_health(make_client):
    r = make_client(None).get("/api/health")
    assert r.json() == {"status": "ok", "banco": True, "llm_configurado": True}


def test_grafico_sugerido_pelo_modelo(make_client):
    llm = FakeLLM([
        {"relevante": True, "sql": "SELECT periodo_letivo, COUNT(*) AS matriculas FROM matriculas GROUP BY periodo_letivo"},
        {"resposta": "As matrículas variam por período.",
         "grafico": {"tipo": "barra", "x": "periodo_letivo", "y": ["matriculas"], "titulo": "Matrículas"}},
    ])
    body = make_client(llm).post("/api/chat", json={"pergunta": "Matrículas por período em barras"}).json()
    assert body["resposta"] == "As matrículas variam por período."
    assert body["grafico"] == {"tipo": "barra", "x": "periodo_letivo", "y": ["matriculas"], "serie": None, "titulo": "Matrículas"}
    assert llm.chamadas[1]["json_mode"] is True
    assert "periodo_letivo (temporal)" in llm.chamadas[1]["messages"][0]["content"]


def test_sugestao_invalida_cai_na_regra_fixa(make_client):
    llm = FakeLLM([
        {"relevante": True, "sql": "SELECT periodo_letivo, COUNT(*) AS matriculas FROM matriculas GROUP BY periodo_letivo"},
        {"resposta": "ok", "grafico": {"tipo": "barra", "x": "coluna_que_nao_existe", "y": ["matriculas"]}},
    ])
    body = make_client(llm).post("/api/chat", json={"pergunta": "Evolução das matrículas"}).json()
    assert body["grafico"]["tipo"] == "linha"
    assert body["grafico"]["x"] == "periodo_letivo"


def test_valor_unico_sem_grafico(make_client):
    llm = FakeLLM([
        {"relevante": True, "sql": "SELECT COUNT(*) AS total FROM alunos"},
        {"resposta": "Há alunos.", "grafico": {"tipo": "barra", "x": "total", "y": ["total"]}},
    ])
    body = make_client(llm).post("/api/chat", json={"pergunta": "Quantos alunos?"}).json()
    assert body["grafico"] is None


def test_variaveis_vazias_do_compose_viram_none(db_path):
    s = Settings(_env_file=None, openai_api_key="", openai_base_url="  ", database_path=db_path)
    assert s.openai_api_key is None and s.openai_base_url is None


def test_desistencia_na_correcao_nao_mostra_o_erro_tecnico(make_client):
    """Antes, o chat mostrava frases como "A coluna 'periodo_letivo' não existe na tabela 'alunos'"."""
    llm = FakeLLM([
        {"relevante": True, "sql": "SELECT periodo_letivo FROM alunos"},
        {"relevante": False, "sql": None, "motivo": "A coluna 'periodo_letivo' não existe na tabela 'alunos'."},
    ])
    r = make_client(llm).post("/api/chat", json={"pergunta": "Taxa de evasão por período?"})
    assert r.status_code == 200
    assert r.json()["resposta"] == SEM_CONSULTA_VALIDA


def test_redator_recebe_maior_e_menor_calculados(make_client):
    llm = FakeLLM([
        {"relevante": True, "sql": "SELECT curso, COUNT(*) AS total FROM alunos GROUP BY curso ORDER BY total"},
        "ok",
    ])
    make_client(llm).post("/api/chat", json={"pergunta": "Qual curso tem mais alunos?"})
    conteudo = llm.chamadas[1]["messages"][0]["content"]
    assert "Destaques (calculados sobre todas as linhas)" in conteudo
    assert "- total: maior = " in conteudo


@pytest.mark.parametrize("tipo, trecho", [("lgpd", "LGPD"), ("alteracao", "somente leitura"), ("causas", "motivos"), ("fora_do_escopo", "Sigadash")])
def test_recusa_usa_texto_fixo_pelo_tipo(make_client, tipo, trecho):
    llm = FakeLLM([{"relevante": False, "sql": None, "tipo": tipo}])
    r = make_client(llm).post("/api/chat", json={"pergunta": "qualquer coisa"})
    assert trecho in r.json()["resposta"] and r.json()["sql"] is None


# ── Valores dos filtros e consulta vazia ──────────────────────────────────────


@pytest.mark.parametrize(
    "filtro",
    [
        "curso_busca = 'ENGENHARIA ELETROTÉCNICA'",   # acento numa coluna *_busca (que não tem acento)
        "curso = 'Engenharia Eletrotecnica'",          # caixa e acento diferentes do nome gravado
        "curso_busca LIKE '%eletrotécnica%'",          # LIKE com acento e minúsculas
    ],
)
def test_filtro_com_grafia_diferente_e_corrigido_sem_nova_chamada(make_client, filtro):
    llm = FakeLLM([{"relevante": True, "sql": f"SELECT periodo_letivo, SUM(reprovado) AS reprovacoes FROM matriculas WHERE {filtro} GROUP BY periodo_letivo"}, "ok"])
    r = make_client(llm).post("/api/chat", json={"pergunta": "Reprovações de Eletrotécnica por período?"})
    assert r.status_code == 200 and r.json()["dados"], r.json()
    assert len(llm.chamadas) == 2  # 1 SQL + 1 redação: a correção não gastou chamada ao modelo


def test_valor_inexistente_volta_ao_modelo_com_sugestoes(make_client):
    llm = FakeLLM([
        {"relevante": True, "sql": "SELECT COUNT(*) AS n FROM alunos WHERE curso = 'ENGENHARIA ELETRICA'"},
        {"relevante": True, "sql": "SELECT COUNT(*) AS n FROM alunos WHERE curso = 'ENGENHARIA ELETROTÉCNICA'"},
        "ok",
    ])
    r = make_client(llm).post("/api/chat", json={"pergunta": "Quantos alunos tem Engenharia Elétrica?"})
    assert r.json()["dados"][0][0] > 0
    aviso = llm.chamadas[1]["messages"][-1]["content"]
    assert "'ENGENHARIA ELETRICA'" in aviso and "ENGENHARIA ELETROTÉCNICA" in aviso


def test_consulta_vazia_volta_ao_modelo_uma_vez(make_client):
    llm = FakeLLM([
        {"relevante": True, "sql": "SELECT curso, COUNT(*) AS n FROM alunos WHERE situacao_atual = 'EVADIDO' AND semestre_atual > 999 GROUP BY curso"},
        {"relevante": True, "sql": "SELECT curso, COUNT(*) AS n FROM alunos WHERE situacao_atual = 'EVADIDO' GROUP BY curso"},
        "ok",
    ])
    r = make_client(llm).post("/api/chat", json={"pergunta": "Quantos evadidos por curso?"})
    assert r.json()["dados"] and r.json()["dados"][0][1] > 0
    assert "não retornou nenhuma linha" in llm.chamadas[1]["messages"][-1]["content"]


@pytest.mark.parametrize(
    "sql",
    [
        # 1ª versão relatada: evadiu = 1 (evadiu alguma vez, inclusive quem voltou)
        "SELECT curso, COUNT(*) AS evadidos FROM alunos WHERE evadiu = 1 AND curso IN "
        "('ENGENHARIA COMPUTACÃO', 'ENGENHARIA CIVIL') GROUP BY curso ORDER BY evadidos DESC",
        # 2ª versão relatada: soma em alunos_periodo sem período (conta o aluno uma vez por período)
        "SELECT curso, SUM(categoria = 'EVADIDO') AS evadidos FROM alunos_periodo WHERE curso IN "
        "('ENGENHARIA COMPUTACÃO', 'ENGENHARIA CIVIL') GROUP BY curso ORDER BY evadidos DESC",
    ],
)
def test_evadidos_por_curso_batem_com_o_card_do_dashboard(make_client, db_path, sql):
    """Perguntas relatadas em que o total do chat não batia com o card do dashboard."""
    from app.painel.alunos import painel_alunos

    llm = FakeLLM([{"relevante": True, "sql": sql}, "ok"])
    body = make_client(llm).post("/api/chat", json={"pergunta": "Compare os evadidos de Computação e Civil"}).json()
    assert "situacao_atual" in body["sql"]
    for curso, evadidos in body["dados"]:
        card = next(k for k in painel_alunos(db_path, curso, [], [])["kpis"] if k["categoria"] == "EVADIDO")
        assert evadidos == card["total"], curso


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT tipo_evasao, COUNT(*) AS n FROM alunos WHERE evadiu = 1 GROUP BY tipo_evasao",
        "SELECT semestre_evasao, COUNT(*) AS n FROM alunos WHERE evadiu = 1 GROUP BY semestre_evasao",
    ],
)
def test_perguntas_sobre_o_evento_continuam_com_evadiu(make_client, sql):
    llm = FakeLLM([{"relevante": True, "sql": sql}, "ok"])
    body = make_client(llm).post("/api/chat", json={"pergunta": "x"}).json()
    assert "evadiu = 1" in body["sql"] and "situacao_atual" not in body["sql"]

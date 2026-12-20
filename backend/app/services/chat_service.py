"""Orquestra o fluxo do chat: pergunta → SQL → consulta → resposta em linguagem natural."""

from __future__ import annotations

import logging

from app.core.config import Settings
from app.core.errors import SQLExecutionError, UnsafeSQLError
from app.db.catalog import TABELAS_PERMITIDAS, descricao_banco
from app.db.database import QueryResult, execute_select
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.answer_writer import resultado_vazio, write_answer
from app.services.chart_spec import escolher_grafico
from app.services.llm import LLMClient, LLMMessage
from app.services.sql_generator import generate_sql
from app.services.sql_guard import validate_select
from app.services.valores import revisar_valores, usar_situacao_atual

log = logging.getLogger(__name__)

SEM_CONSULTA_VALIDA = (
    "Não consegui montar uma consulta válida para essa pergunta. Tente reformular, indicando por exemplo "
    "o curso, a disciplina ou o período letivo."
)

# Autocorreção com o resultado da execução (como no DIN-SQL/MAC-SQL): consulta vazia volta ao modelo uma vez.
CONSULTA_VAZIA = (
    "A consulta executou sem erro, mas não retornou nenhuma linha. Confira se os filtros (curso, disciplina, "
    "período, categoria) e as tabelas estão certos para a pergunta. Se o resultado vazio for o correto, "
    "devolva a mesma consulta."
)

FORA_DO_ESCOPO = (
    "Só consigo responder perguntas sobre os dados acadêmicos do Sigadash "
    "(alunos, cursos, disciplinas, notas, evasão e formação)."
)


class ChatService:
    def __init__(self, llm: LLMClient, settings: Settings) -> None:
        self._llm = llm
        self._settings = settings

    def _historico(self, req: ChatRequest) -> list[LLMMessage]:
        ultimos = req.historico[-self._settings.max_historico :] if self._settings.max_historico else []
        return [{"role": h.role, "content": h.text} for h in ultimos]

    def _consultar(self, req: ChatRequest) -> tuple[str, QueryResult] | str:
        """Gera e executa o SQL, reenviando o erro ao modelo para correção. Devolve texto se fora do escopo."""
        banco = descricao_banco(self._settings.database_path)
        historico = self._historico(req)
        erro_anterior: tuple[str, str] | None = None
        erros = 0
        revisou_valores = revisou_vazio = False  # cada revisão extra acontece no máximo uma vez

        while True:
            gerado = generate_sql(self._llm, banco, req.pergunta, historico, erro_anterior)
            if not gerado.relevante or not gerado.sql:
                if erro_anterior:
                    # Desistiu ao corrigir um SQL com erro: o "motivo" costuma ser o próprio erro técnico.
                    return SEM_CONSULTA_VALIDA
                return gerado.motivo or FORA_DO_ESCOPO
            try:
                sql = validate_select(gerado.sql, TABELAS_PERMITIDAS)
                sql, trocadas = usar_situacao_atual(sql)
                if trocadas:
                    log.info("situação atual em vez de evento: %s", "; ".join(trocadas))
                revisao = revisar_valores(sql, self._settings.database_path)
                if revisao.corrigidos:
                    log.info("valores corrigidos: %s", "; ".join(revisao.corrigidos))
                sql = revisao.sql
                if revisao.problemas and not revisou_valores:
                    revisou_valores = True
                    log.info("valores inexistentes: %s", "; ".join(revisao.problemas))
                    erro_anterior = (sql, revisao.mensagem())
                    continue
                resultado = execute_select(
                    self._settings.database_path,
                    sql,
                    self._settings.max_linhas_resposta,
                    self._settings.sql_timeout_s,
                )
            except (UnsafeSQLError, SQLExecutionError) as exc:
                erros += 1
                log.warning("tentativa com erro %d: %s | sql=%s", erros, exc, gerado.sql)
                if erros >= self._settings.max_tentativas_sql:
                    raise
                erro_anterior = (gerado.sql, str(exc))
                continue
            if resultado_vazio(resultado) and not revisou_vazio:
                revisou_vazio = True
                erro_anterior = (sql, CONSULTA_VAZIA)
                continue
            return sql, resultado

    def responder(self, req: ChatRequest) -> ChatResponse:
        consulta = self._consultar(req)
        if isinstance(consulta, str):
            return ChatResponse(resposta=consulta)

        sql, resultado = consulta
        redigida = write_answer(self._llm, req.pergunta, sql, resultado, self._settings.max_linhas_contexto)
        grafico = None
        if not resultado_vazio(resultado):
            # o modelo sugere; se a sugestão faltar ou não for desenhável, vale a regra fixa
            grafico, origem = escolher_grafico(redigida.grafico_sugerido, resultado.colunas, resultado.linhas)
            log.info("gráfico: %s (%s)", grafico.tipo if grafico else "nenhum", origem)
        return ChatResponse(
            resposta=redigida.texto,
            sql=sql,
            colunas=resultado.colunas,
            dados=resultado.linhas,
            total_linhas=len(resultado.linhas),
            truncado=resultado.truncado,
            grafico=grafico,
        )

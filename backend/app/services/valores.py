"""Confere os valores literais do SQL gerado contra os valores que existem no banco.

Modelos pequenos erram muito na grafia dos filtros: 'ENGENHARIA ELETROTÉCNICA' com acento na coluna
curso_busca (que não tem acentos), 'Engenharia Eletrotécnica' em minúsculas, 'ENGENHARIA ELETRICA'
(curso que não existe). A consulta roda sem erro e volta vazia ("Não encontrei registros").

Inspirado na recuperação de valores do CHESS (ligar os valores da pergunta aos valores reais do
banco): quando a diferença é só de acento, caixa ou espaços, o valor é corrigido aqui mesmo; quando o
valor não existe, a função devolve os valores mais parecidos para o modelo corrigir a consulta.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import sqlglot
from sqlglot import exp

from app.db.database import connect_readonly

CATEGORIAS = ("ATIVO", "EVADIDO", "RETIDO", "FORMADO")


def normalizar(texto: str) -> str:
    """MAIÚSCULAS, sem acentos e com espaços simples (o mesmo das colunas *_busca)."""
    sem_acento = "".join(c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c))
    return " ".join(sem_acento.upper().split())


@lru_cache(maxsize=4)
def _valores(path: Path, mtime: float) -> dict[str, list[str]]:  # mtime invalida o cache
    con = connect_readonly(path)
    try:
        def distintos(sql: str) -> list[str]:
            return [r[0] for r in con.execute(sql) if r[0] is not None]

        cursos = distintos("SELECT DISTINCT curso FROM alunos")
        disciplinas = distintos("SELECT DISTINCT disciplina FROM matriculas")
        periodos = sorted(set(distintos("SELECT DISTINCT periodo_letivo FROM alunos_periodo"))
                          | set(distintos("SELECT DISTINCT periodo_letivo FROM matriculas")))
        tipos = distintos("SELECT DISTINCT tipo_evasao FROM alunos")
    finally:
        con.close()
    return {
        "curso": cursos,
        "curso_busca": sorted({normalizar(c) for c in cursos}),
        "disciplina": disciplinas,
        "disciplina_busca": sorted({normalizar(d) for d in disciplinas}),
        "periodo_letivo": periodos,
        "tipo_evasao": tipos,
        "categoria": list(CATEGORIAS),
        "situacao_atual": list(CATEGORIAS),
    }


@dataclass
class Revisao:
    sql: str
    corrigidos: list[str] = field(default_factory=list)   # ex.: "curso_busca: 'ENG ELETROTÉCNICA' → 'ENG ELETROTECNICA'"
    problemas: list[str] = field(default_factory=list)    # valores que não existem, com sugestões

    def mensagem(self) -> str:
        return (
            "Estes valores usados nos filtros não existem no banco: "
            + "; ".join(self.problemas)
            + ". Corrija os filtros usando os valores existentes."
        )


def _parecidos(valor: str, opcoes: list[str], n: int = 3) -> list[str]:
    por_norm = {normalizar(o): o for o in opcoes}
    achados = difflib.get_close_matches(normalizar(valor), list(por_norm), n=n, cutoff=0.5)
    # e os que contêm o texto procurado (ex.: 'CIVIL' → 'ENGENHARIA CIVIL')
    contem = [k for k in por_norm if normalizar(valor) and normalizar(valor) in k][:n]
    return [por_norm[k] for k in dict.fromkeys(achados + contem)][:n]


def _like_regex(padrao: str) -> re.Pattern:
    partes = [".*" if c == "%" else "." if c == "_" else re.escape(c) for c in padrao]
    return re.compile("^" + "".join(partes) + "$", re.IGNORECASE | re.DOTALL)


def _coluna_e_literais(no: exp.Expression) -> tuple[exp.Column, list[exp.Literal]] | None:
    if isinstance(no, exp.In):
        col, lits = no.this, no.expressions
    else:
        col, lits = no.this, [no.expression]
        if isinstance(lits[0], exp.Column) and isinstance(col, exp.Literal):
            col, lits = lits[0], [col]
    if not isinstance(col, exp.Column) or not lits or not all(isinstance(l, exp.Literal) and l.is_string for l in lits):
        return None
    return col, lits


def revisar_valores(sql: str, path: Path) -> Revisao:
    """Corrige acento/caixa dos filtros e aponta valores inexistentes (com sugestões)."""
    valores = _valores(path, path.stat().st_mtime)
    try:
        root = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.ParseError:
        return Revisao(sql)

    rev = Revisao(sql)
    for no in root.find_all(exp.EQ, exp.Like, exp.In):
        par = _coluna_e_literais(no)
        if par is None:
            continue
        col, lits = par
        nome = col.name.lower()
        if nome not in valores:
            continue
        existentes = valores[nome]
        busca = nome.endswith("_busca")
        for lit in lits:
            original = lit.this
            if isinstance(no, exp.Like):
                padrao = normalizar(original) if busca else original
                if busca and padrao != original:
                    lit.replace(exp.Literal.string(padrao))
                    rev.corrigidos.append(f"{nome}: '{original}' → '{padrao}'")
                regex = _like_regex(padrao)
                if not any(regex.match(v) or regex.match(normalizar(v)) for v in existentes):
                    sugestoes = _parecidos(padrao.strip("%"), existentes)
                    rev.problemas.append(_problema(nome, original, sugestoes))
                continue
            if original in existentes:
                continue
            iguais = [v for v in existentes if normalizar(v) == normalizar(original)]
            if len(iguais) == 1:  # só acento, caixa ou espaços diferentes
                lit.replace(exp.Literal.string(iguais[0]))
                rev.corrigidos.append(f"{nome}: '{original}' → '{iguais[0]}'")
            else:
                rev.problemas.append(_problema(nome, original, _parecidos(original, existentes)))

    if rev.corrigidos:
        rev.sql = root.sql(dialect="sqlite")
    return rev


def _problema(coluna: str, valor: str, sugestoes: list[str]) -> str:
    texto = f"'{valor}' (coluna {coluna})"
    if sugestoes:
        texto += " — parecidos: " + ", ".join(f"'{s}'" for s in sugestoes)
    return texto


# ── Situação atual × "evadiu/formou alguma vez" ───────────────────────────────

# evadiu = 1 inclui quem evadiu e depois voltou (reintegração); os cards do dashboard contam a situação
# atual. Só quando a pergunta é sobre o evento (semestre, período ou tipo de saída/formatura) a coluna
# evadiu/formou é a certa.
_EVENTO = {
    "evadiu": ("EVADIDO", {"semestre_evasao", "periodo_evasao", "tipo_evasao"}),
    "formou": ("FORMADO", {"semestre_formacao", "periodo_formacao"}),
}


def usar_situacao_atual(sql: str) -> tuple[str, list[str]]:
    """Conta cada aluno uma vez, pela situação atual, quando a pergunta não fala de período (como os cards).

    - evadiu/formou só para contar ou filtrar alunos → situacao_atual = 'EVADIDO'/'FORMADO';
    - alunos_periodo sem nenhum período ou semestre → alunos (com situacao_atual no lugar de categoria):
      sem fixar o período, somar alunos_periodo conta o mesmo aluno uma vez por período.
    """
    try:
        root = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.ParseError:
        return sql, []
    usadas = {c.name.lower() for c in root.find_all(exp.Column)}
    trocadas = []

    tabelas = [t for t in root.find_all(exp.Table)]
    nomes = {t.name.lower() for t in tabelas}
    if nomes == {"alunos_periodo"} and not usadas & {"periodo_letivo", "semestre"}:
        for t in tabelas:
            t.set("this", exp.to_identifier("alunos"))
        for col in list(root.find_all(exp.Column)):
            if col.name.lower() == "categoria":
                col.set("this", exp.to_identifier("situacao_atual"))
        usadas = {c.name.lower() for c in root.find_all(exp.Column)}
        trocadas.append("alunos_periodo sem período → alunos (situação atual)")

    for coluna, (categoria, colunas_evento) in _EVENTO.items():
        if coluna not in usadas or usadas & colunas_evento:
            continue
        for col in list(root.find_all(exp.Column)):
            if col.name.lower() == coluna:
                situacao = exp.column("situacao_atual", table=col.table or None)
                col.replace(exp.Paren(this=exp.EQ(this=situacao, expression=exp.Literal.string(categoria))))
        trocadas.append(f"{coluna} → situacao_atual = '{categoria}'")
    return (root.sql(dialect="sqlite") if trocadas else sql), trocadas

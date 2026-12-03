import os
import re
import streamlit as st
import pandas as pd

# Tenta aproveitar a conexão e funções já existentes no db_supabase.py do projeto
try:
    import db_supabase as db_mod
    TEM_DB_SUPABASE = True
except Exception:
    db_mod = None
    TEM_DB_SUPABASE = False

# Drivers PostgreSQL disponíveis no ambiente (psycopg v3 ou psycopg2)
try:
    import psycopg
    TEM_PSYCOPG3 = True
except Exception:
    psycopg = None
    TEM_PSYCOPG3 = False

try:
    import psycopg2
    TEM_PSYCOPG2 = True
except Exception:
    psycopg2 = None
    TEM_PSYCOPG2 = False


st.set_page_config(
    page_title="Admin - Limpeza de Base de Testes",
    page_icon="🧹",
    layout="wide",
)


def _obter_db_url_secrets() -> str:
    """Busca a URL do PostgreSQL/Supabase nos secrets ou variáveis de ambiente."""
    if TEM_DB_SUPABASE:
        for attr in ("DATABASE_URL", "DB_URL", "POSTGRES_URL"):
            val = getattr(db_mod, attr, None)
            if isinstance(val, str) and val.strip():
                return val.strip()

    try:
        for chave in ("DATABASE_URL", "DB_URL", "POSTGRES_URL", "SUPABASE_DB_URL"):
            if chave in st.secrets and str(st.secrets[chave]).strip():
                return str(st.secrets[chave]).strip()
        if "supabase" in st.secrets and isinstance(st.secrets["supabase"], dict):
            for chave in ("db_url", "database_url", "DATABASE_URL", "url_db"):
                if chave in st.secrets["supabase"] and str(st.secrets["supabase"][chave]).strip():
                    return str(st.secrets["supabase"][chave]).strip()
    except Exception:
        pass

    for env_key in ("DATABASE_URL", "DB_URL", "POSTGRES_URL"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val

    return ""


def _abrir_conexao_pg(db_url_manual: str = ""):
    """Abre conexão PostgreSQL usando o helper do db_supabase ou psycopg/psycopg2."""
    if TEM_DB_SUPABASE and not db_url_manual.strip():
        for fn_name in ("_get_conn", "get_connection", "conectar_db", "_conectar"):
            fn = getattr(db_mod, fn_name, None)
            if callable(fn):
                try:
                    return fn()
                except Exception:
                    pass

    url = db_url_manual.strip() or _obter_db_url_secrets()
    if not url:
        raise RuntimeError(
            "URL de conexão PostgreSQL não encontrada. Configure DATABASE_URL em st.secrets ou informe no campo abaixo."
        )

    if TEM_PSYCOPG3:
        return psycopg.connect(url)
    if TEM_PSYCOPG2:
        return psycopg2.connect(url)

    raise RuntimeError("Nenhum driver PostgreSQL (psycopg ou psycopg2) disponível no ambiente.")


def _descobrir_coluna_nome_cliente(cur) -> str:
    """Detecta dinamicamente qual coluna guarda o nome da loja na tabela public.clientes."""
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'clientes'
        ORDER BY ordinal_position;
        """
    )
    cols = [r[0] for r in cur.fetchall()]
    candidatos = [
        "nome_loja",
        "nome",
        "razao_social",
        "nome_fantasia",
        "fantasia",
        "descricao",
        "cliente",
    ]
    for c in candidatos:
        if c in cols:
            return c
    for c in cols:
        if c not in ("id", "cnpj", "created_at", "updated_at", "ativo"):
            return c
    return "id"


def _listar_clientes_seguro(db_url_manual: str = "") -> list[dict]:
    """Lista os clientes usando db_supabase.listar_clientes ou consulta dinâmica ao banco."""
    if TEM_DB_SUPABASE and not db_url_manual.strip():
        fn_listar = getattr(db_mod, "listar_clientes", None)
        if callable(fn_listar):
            try:
                res = fn_listar()
                if isinstance(res, pd.DataFrame):
                    if res.empty:
                        return []
                    registros = []
                    for _, row in res.iterrows():
                        cid = int(row.get("id"))
                        nome = (
                            row.get("nome_loja")
                            or row.get("nome")
                            or row.get("razao_social")
                            or row.get("nome_fantasia")
                            or f"Cliente #{cid}"
                        )
                        cnpj = str(row.get("cnpj") or "-")
                        registros.append({"id": cid, "nome": str(nome), "cnpj": cnpj})
                    return registros
                elif isinstance(res, list):
                    registros = []
                    for item in res:
                        if isinstance(item, dict):
                            cid = int(item.get("id"))
                            nome = (
                                item.get("nome_loja")
                                or item.get("nome")
                                or item.get("razao_social")
                                or item.get("nome_fantasia")
                                or f"Cliente #{cid}"
                            )
                            cnpj = str(item.get("cnpj") or "-")
                            registros.append({"id": cid, "nome": str(nome), "cnpj": cnpj})
                    return registros
            except Exception:
                pass

    conn = _abrir_conexao_pg(db_url_manual)
    try:
        with conn.cursor() as cur:
            col_nome = _descobrir_coluna_nome_cliente(cur)
            cur.execute(
                f"SELECT id, COALESCE({col_nome}::text, 'Cliente #' || id::text), COALESCE(cnpj::text, '-') "
                f"FROM public.clientes ORDER BY id;"
            )
            rows = cur.fetchall()
            return [{"id": int(r[0]), "nome": str(r[1]), "cnpj": str(r[2])} for r in rows]
    finally:
        conn.close()


def _tabela_existe(cur, tabela: str) -> bool:
    cur.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = %s
        );
        """,
        (tabela,),
    )
    row = cur.fetchone()
    return bool(row and row[0])


def _tabela_tem_coluna(cur, tabela: str, coluna: str) -> bool:
    cur.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s AND column_name = %s
        );
        """,
        (tabela, coluna),
    )
    row = cur.fetchone()
    return bool(row and row[0])


def _diagnosticar_dados(cliente_ids: list[int], db_url_manual: str = "") -> dict[str, int]:
    """Conta quantos registros existem por tabela para os clientes selecionados."""
    tabelas_alvo = [
        "produtos",
        "movimentacoes_diarias",
        "xmls_processados",
        "fechamentos_ciclo",
        "fatores_conversao",
        "clientes",
    ]
    contagens = {t: 0 for t in tabelas_alvo}
    if not cliente_ids:
        return contagens

    conn = _abrir_conexao_pg(db_url_manual)
    try:
        with conn.cursor() as cur:
            for tabela in tabelas_alvo:
                if not _tabela_existe(cur, tabela):
                    continue
                if tabela == "clientes":
                    cur.execute(
                        "SELECT COUNT(*) FROM public.clientes WHERE id = ANY(%s);",
                        (cliente_ids,),
                    )
                    contagens[tabela] = int(cur.fetchone()[0])
                elif _tabela_tem_coluna(cur, tabela, "cliente_id"):
                    cur.execute(
                        f"SELECT COUNT(*) FROM public.{tabela} WHERE cliente_id = ANY(%s);",
                        (cliente_ids,),
                    )
                    contagens[tabela] = int(cur.fetchone()[0])
    finally:
        conn.close()

    return contagens


def _executar_limpeza_banco(
    cliente_ids: list[int],
    excluir_clientes: bool,
    db_url_manual: str = "",
) -> dict[str, int]:
    """Executa a exclusão em transação única (tudo ou nada) para os clientes escolhidos."""
    if not cliente_ids:
        return {}

    tabelas_dependentes = [
        "movimentacoes_diarias",
        "xmls_processados",
        "fechamentos_ciclo",
        "fatores_conversao",
        "produtos",
    ]
    removidos = {}

    conn = _abrir_conexao_pg(db_url_manual)
    try:
        with conn.cursor() as cur:
            for tabela in tabelas_dependentes:
                if _tabela_existe(cur, tabela) and _tabela_tem_coluna(cur, tabela, "cliente_id"):
                    cur.execute(
                        f"DELETE FROM public.{tabela} WHERE cliente_id = ANY(%s);",
                        (cliente_ids,),
                    )
                    removidos[tabela] = int(cur.rowcount or 0)

            if excluir_clientes and _tabela_existe(cur, "clientes"):
                cur.execute(
                    "DELETE FROM public.clientes WHERE id = ANY(%s);",
                    (cliente_ids,),
                )
                removidos["clientes"] = int(cur.rowcount or 0)

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return removidos


def main():
    st.title("🧹 Administração — Limpeza de Base de Testes (Supabase)")
    st.caption(
        "Ferramenta auxiliar para reiniciar ciclos de homologação por cliente ou limpar toda a base."
    )

    with st.expander("🔌 Configuração de Conexão (Opcional — usa Secrets automaticamente)", expanded=False):
        db_url_manual = st.text_input(
            "String de conexão PostgreSQL (deixe em branco para usar st.secrets / db_supabase.py):",
            type="password",
            placeholder="postgresql://postgres:senha@host:6543/postgres",
        )

    try:
        clientes = _listar_clientes_seguro(db_url_manual)
    except Exception as e:
        st.error(f"Erro ao conectar ou listar clientes no Supabase: {e}")
        st.stop()

    if not clientes:
        st.info("Nenhum cliente cadastrado na tabela `public.clientes` no momento.")
        st.stop()

    st.divider()
    st.subheader("1. Selecione os Clientes para Limpeza")

    selecionar_todos = st.checkbox(
        "Selecionar TODOS os clientes (Limpeza Geral da Base)",
        value=False,
    )

    opcoes_map = {
        f"[{c['id']}] {c['nome']} (CNPJ: {c['cnpj']})": c["id"] for c in clientes
    }

    if selecionar_todos:
        cliente_ids_escolhidos = [c["id"] for c in clientes]
        st.warning(f"Todos os **{len(cliente_ids_escolhidos)} cliente(s)** da base estão selecionados.")
    else:
        labels_escolhidos = st.multiselect(
            "Escolha um ou mais clientes específicos:",
            options=list(opcoes_map.keys()),
            placeholder="Selecione uma ou mais lojas...",
        )
        cliente_ids_escolhidos = [opcoes_map[lbl] for lbl in labels_escolhidos]

    if not cliente_ids_escolhidos:
        st.info("Selecione pelo menos um cliente acima para visualizar o diagnóstico de registros.")
        st.stop()

    st.divider()
    st.subheader("2. Diagnóstico Atual no Banco de Dados")

    try:
        contagens = _diagnosticar_dados(cliente_ids_escolhidos, db_url_manual)
    except Exception as e:
        st.error(f"Erro ao consultar registros das tabelas: {e}")
        st.stop()

    cols_metricas = st.columns(6)
    nomes_amigaveis = [
        ("produtos", "Produtos (SKUs)"),
        ("movimentacoes_diarias", "Movimentações"),
        ("xmls_processados", "XMLs Processados"),
        ("fechamentos_ciclo", "Ciclos Fechados"),
        ("fatores_conversao", "Fatores Conv."),
        ("clientes", "Clientes"),
    ]
    for col_ui, (chave_tab, titulo) in zip(cols_metricas, nomes_amigaveis):
        col_ui.metric(titulo, contagens.get(chave_tab, 0))

    st.divider()
    st.subheader("3. Escolha o Modo de Limpeza")

    modo = st.radio(
        "O que deseja remover para os clientes selecionados?",
        options=[
            "Zerar apenas dados operacionais (Recomendado — mantém o cadastro do cliente)",
            "Excluir TUDO (Apaga dados operacionais E o cadastro do cliente)",
        ],
        index=0,
    )
    excluir_clientes = modo.startswith("Excluir TUDO")
    palavra_chave = "DELETAR TUDO" if excluir_clientes else "LIMPAR"

    st.divider()
    st.subheader("4. Confirmação de Segurança")

    if excluir_clientes:
        st.error(
            "⚠️ **ATENÇÃO:** Esta ação excluirá permanentemente todos os produtos, XMLs, movimentações, "
            "histórico de ciclos **E o cadastro da(s) loja(s)** selecionada(s)."
        )
    else:
        st.warning(
            "⚠️ Esta ação apagará todos os produtos, saldos, XMLs, movimentações e ciclos fechados "
            "da(s) loja(s) selecionada(s), mantendo o cadastro da loja pronto para recomeçar na Etapa 1."
        )

    ciente = st.checkbox(
        f"Confirmo que desejo executar a limpeza para {len(cliente_ids_escolhidos)} cliente(s).",
        value=False,
    )
    texto_confirmacao = st.text_input(
        f"Digite `{palavra_chave}` em maiúsculo para habilitar o botão de exclusão:",
        value="",
    )

    habilitar_botao = ciente and (texto_confirmacao.strip() == palavra_chave)

    if st.button(
        "🗑️ Executar Limpeza no Banco",
        type="primary",
        disabled=not habilitar_botao,
    ):
        try:
            removidos = _executar_limpeza_banco(
                cliente_ids=cliente_ids_escolhidos,
                excluir_clientes=excluir_clientes,
                db_url_manual=db_url_manual,
            )
            st.success("✅ Limpeza concluída com sucesso em transação única!")
            resumo_str = " | ".join([f"{k}: {v} removido(s)" for k, v in removidos.items()])
            st.info(f"Resumo da operação: {resumo_str}")
            st.rerun()
        except Exception as e:
            st.error(f"Falha ao executar limpeza (rollback realizado, nada foi alterado): {e}")


if __name__ == "__main__":
    main()

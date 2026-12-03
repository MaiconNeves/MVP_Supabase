import os
import streamlit as st

try:
    import psycopg
except ImportError:
    psycopg = None

try:
    import psycopg2
except ImportError:
    psycopg2 = None

try:
    import db_supabase
except ImportError:
    db_supabase = None


st.set_page_config(
    page_title="Admin - Limpeza de Base de Testes",
    page_icon="🧹",
    layout="centered",
)


def _obter_db_url():
    if "DATABASE_URL" in st.secrets:
        return st.secrets["DATABASE_URL"]
    if "supabase" in st.secrets and "db_url" in st.secrets["supabase"]:
        return st.secrets["supabase"]["db_url"]
    if "postgres" in st.secrets and "url" in st.secrets["postgres"]:
        return st.secrets["postgres"]["url"]
    return os.environ.get("DATABASE_URL", "")


def _conectar(db_url):
    if psycopg is not None:
        return "psycopg", psycopg.connect(db_url)
    if psycopg2 is not None:
        return "psycopg2", psycopg2.connect(db_url)
    raise RuntimeError("Nenhum driver PostgreSQL (psycopg ou psycopg2) está instalado.")


def _tabela_existe(cur, nome_tabela):
    cur.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.tables
            WHERE table_schema = 'public'
              AND table_name = %s
        );
        """,
        (nome_tabela,),
    )
    row = cur.fetchone()
    return bool(row[0]) if row else False


def _detectar_coluna_nome_cliente(cur):
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'clientes'
          AND column_name IN ('nome_loja', 'nome', 'razao_social', 'nome_fantasia', 'fantasia', 'descricao')
        ORDER BY CASE column_name
            WHEN 'nome_loja' THEN 1
            WHEN 'nome' THEN 2
            WHEN 'razao_social' THEN 3
            WHEN 'nome_fantasia' THEN 4
            WHEN 'fantasia' THEN 5
            ELSE 6
        END
        LIMIT 1;
        """
    )
    row = cur.fetchone()
    return row[0] if row else None


def _listar_clientes(db_url):
    if db_supabase is not None and hasattr(db_supabase, "listar_clientes"):
        try:
            lista = db_supabase.listar_clientes()
            if lista:
                resultado = []
                for item in lista:
                    if isinstance(item, dict):
                        cid = str(item.get("id", ""))
                        nome = (
                            item.get("nome_loja")
                            or item.get("nome")
                            or item.get("razao_social")
                            or item.get("nome_fantasia")
                            or f"Cliente {cid[:8]}"
                        )
                        cnpj = item.get("cnpj") or "-"
                        resultado.append({"id": cid, "nome": str(nome), "cnpj": str(cnpj)})
                if resultado:
                    return resultado
        except Exception:
            pass

    _, conn = _conectar(db_url)
    try:
        with conn.cursor() as cur:
            if not _tabela_existe(cur, "clientes"):
                return []
            col_nome = _detectar_coluna_nome_cliente(cur)
            if col_nome:
                cur.execute(
                    f"SELECT id::text, COALESCE({col_nome}::text, 'Sem Nome'), COALESCE(cnpj::text, '-') "
                    f"FROM public.clientes ORDER BY {col_nome};"
                )
            else:
                cur.execute(
                    "SELECT id::text, 'Cliente ' || LEFT(id::text, 8), COALESCE(cnpj::text, '-') "
                    "FROM public.clientes ORDER BY id;"
                )
            rows = cur.fetchall()
            return [{"id": str(r[0]), "nome": str(r[1]), "cnpj": str(r[2])} for r in rows]
    finally:
        conn.close()


def _contar_registros(db_url, ids_clientes):
    ids_str = [str(cid) for cid in ids_clientes]
    tabelas = [
        "produtos",
        "movimentacoes_diarias",
        "xmls_processados",
        "fechamentos_ciclo",
        "fatores_conversao",
    ]
    contagens = {}
    _, conn = _conectar(db_url)
    try:
        with conn.cursor() as cur:
            for tab in tabelas:
                if _tabela_existe(cur, tab):
                    cur.execute(
                        f"SELECT COUNT(*) FROM public.{tab} WHERE cliente_id::text = ANY(%s::text[]);",
                        (ids_str,),
                    )
                    contagens[tab] = int(cur.fetchone()[0])
                else:
                    contagens[tab] = 0

            if _tabela_existe(cur, "clientes"):
                cur.execute(
                    "SELECT COUNT(*) FROM public.clientes WHERE id::text = ANY(%s::text[]);",
                    (ids_str,),
                )
                contagens["clientes"] = int(cur.fetchone()[0])
            else:
                contagens["clientes"] = 0
    finally:
        conn.close()

    return contagens


def _executar_limpeza(db_url, ids_clientes, excluir_cadastro_cliente=False):
    ids_str = [str(cid) for cid in ids_clientes]
    tabelas_filhas = [
        "movimentacoes_diarias",
        "xmls_processados",
        "fechamentos_ciclo",
        "fatores_conversao",
        "produtos",
    ]
    removidos = {}
    _, conn = _conectar(db_url)
    try:
        with conn.cursor() as cur:
            for tab in tabelas_filhas:
                if _tabela_existe(cur, tab):
                    cur.execute(
                        f"DELETE FROM public.{tab} WHERE cliente_id::text = ANY(%s::text[]);",
                        (ids_str,),
                    )
                    removidos[tab] = cur.rowcount

            if excluir_cadastro_cliente and _tabela_existe(cur, "clientes"):
                cur.execute(
                    "DELETE FROM public.clientes WHERE id::text = ANY(%s::text[]);",
                    (ids_str,),
                )
                removidos["clientes"] = cur.rowcount

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return removidos


def main():
    st.title("🧹 Limpeza de Base de Testes (Supabase)")
    st.caption(
        "Utilitário administrativo para zerar movimentações, produtos ou cadastros por cliente."
    )

    db_url = _obter_db_url()
    if not db_url:
        st.warning("DATABASE_URL não encontrada nos Secrets. Informe abaixo para conectar:")
        db_url = st.text_input("URL de Conexão PostgreSQL / Supabase", type="password")
        if not db_url:
            st.stop()

    try:
        clientes = _listar_clientes(db_url)
    except Exception as e:
        st.error(f"Erro ao conectar ou listar clientes no Supabase: {e}")
        st.stop()

    if not clientes:
        st.info("Nenhum cliente cadastrado na tabela public.clientes.")
        st.stop()

    st.subheader("1. Selecione os Clientes")
    todos_clientes = st.checkbox(
        f"Selecionar TODOS os clientes ({len(clientes)} cadastrado(s))",
        value=False,
    )

    opcoes_map = {f"{c['nome']} | CNPJ: {c['cnpj']} (ID: {c['id'][:8]}...)": c["id"] for c in clientes}

    if todos_clientes:
        ids_selecionados = [c["id"] for c in clientes]
        st.info(f"Todos os **{len(ids_selecionados)}** clientes estão selecionados.")
    else:
        labels_selecionados = st.multiselect(
            "Escolha um ou mais clientes:",
            options=list(opcoes_map.keys()),
        )
        ids_selecionados = [opcoes_map[lbl] for lbl in labels_selecionados]

    if not ids_selecionados:
        st.warning("Selecione pelo menos um cliente acima para visualizar os registros.")
        st.stop()

    st.subheader("2. Diagnóstico Atual no Banco")
    try:
        contagens = _contar_registros(db_url, ids_selecionados)
    except Exception as e:
        st.error(f"Erro ao consultar registros das tabelas: {e}")
        st.stop()

    col1, col2, col3 = st.columns(3)
    col1.metric("Produtos", contagens.get("produtos", 0))
    col2.metric("Movimentações Diárias", contagens.get("movimentacoes_diarias", 0))
    col3.metric("XMLs Processados", contagens.get("xmls_processados", 0))

    col4, col5, col6 = st.columns(3)
    col4.metric("Fechamentos de Ciclo", contagens.get("fechamentos_ciclo", 0))
    col5.metric("Fatores Conversão", contagens.get("fatores_conversao", 0))
    col6.metric("Cadastros de Clientes", contagens.get("clientes", 0))

    st.subheader("3. Modo de Limpeza")
    modo = st.radio(
        "Escolha o que deseja apagar para os clientes selecionados:",
        options=[
            "Zerar apenas dados operacionais (mantém cadastro do cliente)",
            "Excluir TUDO (inclusive o cadastro do cliente)",
        ],
        index=0,
    )
    excluir_cliente = modo.startswith("Excluir TUDO")
    palavra_chave = "DELETAR TUDO" if excluir_cliente else "LIMPAR"

    st.subheader("4. Confirmação de Segurança")
    confirmar_check = st.checkbox(
        "Estou ciente de que esta ação apaga permanentemente os registros selecionados no Supabase."
    )
    texto_digitado = st.text_input(
        f"Digite '{palavra_chave}' para liberar o botão de exclusão:"
    ).strip()

    habilitar_botao = confirmar_check and (texto_digitado == palavra_chave)

    if st.button(
        "🗑️ Executar Limpeza no Banco",
        type="primary",
        disabled=not habilitar_botao,
    ):
        try:
            with st.spinner("Executando limpeza transacional no Supabase..."):
                removidos = _executar_limpeza(
                    db_url,
                    ids_selecionados,
                    excluir_cadastro_cliente=excluir_cliente,
                )
            st.success("Limpeza concluída com sucesso!")
            resumo_txt = ", ".join(f"{k}: {v}" for k, v in removidos.items())
            st.caption(f"Registros removidos -> {resumo_txt}")
            if st.button("🔄 Atualizar Diagnóstico"):
                st.rerun()
        except Exception as e:
            st.error(f"Falha ao executar limpeza (rollback aplicado): {e}")


if __name__ == "__main__":
    main()

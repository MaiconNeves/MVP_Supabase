import os
import traceback
import streamlit as st
import pandas as pd

st.set_page_config(
    page_title="Admin - Limpeza de Base de Testes",
    page_icon="🧹",
    layout="centered",
)


def _obter_clientes_e_driver():
    """Reaproveita o driver já instalado no ambiente (db_supabase / psycopg / supabase REST)."""
    # 1. Tenta usar db_supabase do proprio projeto
    try:
        import db_supabase as db
        if hasattr(db, "get_conn"):
            return "db_supabase_pg", db
        if hasattr(db, "supabase"):
            return "db_supabase_rest", db
    except Exception:
        pass

    # 2. Tenta psycopg (v3)
    try:
        import psycopg
        return "psycopg3", psycopg
    except ImportError:
        pass

    # 3. Tenta psycopg2
    try:
        import psycopg2
        return "psycopg2", psycopg2
    except ImportError:
        pass

    # 4. Tenta supabase-py (REST API)
    try:
        from supabase import create_client
        return "supabase_rest", create_client
    except ImportError:
        pass

    return None, None


def _get_db_url():
    for key in ("DATABASE_URL", "SUPABASE_DB_URL", "POSTGRES_URL"):
        try:
            if key in st.secrets:
                return st.secrets[key]
        except Exception:
            pass
        if os.getenv(key):
            return os.getenv(key)
    try:
        if "supabase" in st.secrets and isinstance(st.secrets["supabase"], dict):
            for subkey in ("db_url", "database_url", "DATABASE_URL"):
                if subkey in st.secrets["supabase"]:
                    return st.secrets["supabase"][subkey]
    except Exception:
        pass
    return ""


def _get_supabase_rest_client(create_client_fn):
    url = ""
    key = ""
    try:
        if "SUPABASE_URL" in st.secrets:
            url = st.secrets["SUPABASE_URL"]
        if "SUPABASE_KEY" in st.secrets:
            key = st.secrets["SUPABASE_KEY"]
        if not url and "supabase" in st.secrets:
            url = st.secrets["supabase"].get("url", "") or st.secrets["supabase"].get("SUPABASE_URL", "")
            key = (
                st.secrets["supabase"].get("key", "")
                or st.secrets["supabase"].get("service_role_key", "")
                or st.secrets["supabase"].get("SUPABASE_KEY", "")
            )
    except Exception:
        pass

    url = url or os.getenv("SUPABASE_URL", "")
    key = key or os.getenv("SUPABASE_KEY", "")
    if not url or not key:
        raise RuntimeError("Credenciais SUPABASE_URL / SUPABASE_KEY não encontradas nos Secrets.")
    return create_client_fn(url, key)


def _abrir_conexao_pg(driver_tipo, driver_obj, db_url_manual=""):
    if driver_tipo == "db_supabase_pg":
        return driver_obj.get_conn()
    db_url = db_url_manual.strip() or _get_db_url()
    if not db_url:
        raise RuntimeError("DATABASE_URL não configurada nos Secrets.")
    return driver_obj.connect(db_url)


def _listar_clientes(driver_tipo, driver_obj, db_url_manual=""):
    if driver_tipo == "db_supabase_rest":
        res = driver_obj.supabase.table("clientes").select("id, nome, cnpj").order("id").execute()
        return res.data or []
    if driver_tipo == "supabase_rest":
        client = _get_supabase_rest_client(driver_obj)
        res = client.table("clientes").select("id, nome, cnpj").order("id").execute()
        return res.data or []

    conn = _abrir_conexao_pg(driver_tipo, driver_obj, db_url_manual)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, nome, cnpj FROM public.clientes ORDER BY id;")
            rows = cur.fetchall()
            return [{"id": r[0], "nome": r[1], "cnpj": r[2]} for r in rows]
    finally:
        conn.close()


def _diagnosticar_tabelas(driver_tipo, driver_obj, cliente_ids, db_url_manual=""):
    tabelas_alvo = [
        "produtos",
        "movimentacoes_diarias",
        "xmls_processados",
        "fechamentos_ciclo",
        "fatores_conversao",
    ]
    contagens = {}

    if driver_tipo in ("db_supabase_rest", "supabase_rest"):
        client = (
            driver_obj.supabase
            if driver_tipo == "db_supabase_rest"
            else _get_supabase_rest_client(driver_obj)
        )
        for tab in tabelas_alvo:
            try:
                res = (
                    client.table(tab)
                    .select("id", count="exact")
                    .in_("cliente_id", cliente_ids)
                    .execute()
                )
                contagens[tab] = res.count if res.count is not None else len(res.data or [])
            except Exception:
                contagens[tab] = "Tabela não existe / inacessível"
        return contagens

    conn = _abrir_conexao_pg(driver_tipo, driver_obj, db_url_manual)
    try:
        with conn.cursor() as cur:
            for tab in tabelas_alvo:
                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM information_schema.tables
                        WHERE table_schema = 'public' AND table_name = %s
                    );
                    """,
                    (tab,),
                )
                existe = cur.fetchone()[0]
                if not existe:
                    contagens[tab] = "Tabela não existe"
                    continue
                cur.execute(
                    f"SELECT COUNT(*) FROM public.{tab} WHERE cliente_id = ANY(%s);",
                    (cliente_ids,),
                )
                contagens[tab] = cur.fetchone()[0]
    finally:
        conn.close()

    return contagens


def _executar_limpeza(driver_tipo, driver_obj, cliente_ids, excluir_cadastro_cliente, db_url_manual=""):
    tabelas_operacionais = [
        "movimentacoes_diarias",
        "xmls_processados",
        "fechamentos_ciclo",
        "fatores_conversao",
        "produtos",
    ]
    removidos = {}

    if driver_tipo in ("db_supabase_rest", "supabase_rest"):
        client = (
            driver_obj.supabase
            if driver_tipo == "db_supabase_rest"
            else _get_supabase_rest_client(driver_obj)
        )
        for tab in tabelas_operacionais:
            try:
                res = client.table(tab).delete().in_("cliente_id", cliente_ids).execute()
                removidos[tab] = len(res.data or [])
            except Exception:
                removidos[tab] = 0
        if excluir_cadastro_cliente:
            res = client.table("clientes").delete().in_("id", cliente_ids).execute()
            removidos["clientes"] = len(res.data or [])
        return removidos

    conn = _abrir_conexao_pg(driver_tipo, driver_obj, db_url_manual)
    try:
        with conn.cursor() as cur:
            for tab in tabelas_operacionais:
                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM information_schema.tables
                        WHERE table_schema = 'public' AND table_name = %s
                    );
                    """,
                    (tab,),
                )
                if cur.fetchone()[0]:
                    cur.execute(
                        f"DELETE FROM public.{tab} WHERE cliente_id = ANY(%s);",
                        (cliente_ids,),
                    )
                    removidos[tab] = cur.rowcount

            if excluir_cadastro_cliente:
                cur.execute(
                    "DELETE FROM public.clientes WHERE id = ANY(%s);",
                    (cliente_ids,),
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
        "Utilitário administrativo para zerar ciclos, XMLs e produtos de clientes selecionados."
    )

    driver_tipo, driver_obj = _obter_clientes_e_driver()
    if not driver_tipo:
        st.error(
            "Nenhum driver PostgreSQL/Supabase encontrado no ambiente "
            "(db_supabase, psycopg, psycopg2 ou supabase)."
        )
        st.stop()

    db_url_manual = ""
    if driver_tipo in ("psycopg3", "psycopg2") and not _get_db_url():
        db_url_manual = st.text_input(
            "DATABASE_URL (não encontrada nos Secrets):",
            type="password",
            placeholder="postgresql://postgres:senha@host:5432/postgres",
        )
        if not db_url_manual:
            st.stop()

    try:
        clientes = _listar_clientes(driver_tipo, driver_obj, db_url_manual)
    except Exception as e:
        st.error(f"Erro ao conectar ao banco de dados: {e}")
        with st.expander("Detalhes técnicos"):
            st.code(traceback.format_exc())
        st.stop()

    if not clientes:
        st.info("Nenhum cliente cadastrado encontrado na tabela public.clientes.")
        st.stop()

    st.subheader("1. Selecione os Clientes")
    todos_clientes = st.checkbox(
        "Selecionar TODOS os clientes da base (Limpeza Geral)",
        value=False,
    )

    opcoes_map = {
        f"ID {c['id']} - {c.get('nome', 'Sem Nome')} (CNPJ: {c.get('cnpj', '-')})": c["id"]
        for c in clientes
    }

    if todos_clientes:
        cliente_ids = [c["id"] for c in clientes]
        st.warning(f"Todos os **{len(cliente_ids)}** clientes da base estão selecionados.")
    else:
        selecionados_labels = st.multiselect(
            "Escolha um ou mais clientes:",
            options=list(opcoes_map.keys()),
        )
        cliente_ids = [opcoes_map[lbl] for lbl in selecionados_labels]

    if not cliente_ids:
        st.info("Selecione pelo menos um cliente acima para visualizar os dados.")
        st.stop()

    st.subheader("2. Diagnóstico Atual no Banco")
    try:
        diag = _diagnosticar_tabelas(driver_tipo, driver_obj, cliente_ids, db_url_manual)
        df_diag = pd.DataFrame(
            [{"Tabela": k, "Registros Encontrados": v} for k, v in diag.items()]
        )
        st.dataframe(df_diag, use_container_width=True, hide_index=True)
    except Exception as e:
        st.error(f"Erro ao consultar diagnóstico: {e}")
        st.stop()

    st.subheader("3. Modo de Limpeza")
    modo = st.radio(
        "O que deseja apagar para os clientes selecionados?",
        options=[
            "Zerar apenas movimentações, XMLs, ciclos e produtos (Manter cadastro da loja)",
            "Excluir TUDO (Inclusive o cadastro da loja na tabela clientes)",
        ],
    )
    excluir_cadastro = modo.startswith("Excluir TUDO")
    palavra_chave = "DELETAR TUDO" if excluir_cadastro else "LIMPAR"

    st.subheader("4. Confirmação de Segurança")
    st.error(
        "Atenção: Esta ação é irreversível e apagará permanentemente os registros selecionados."
    )
    check_ok = st.checkbox(
        f"Confirmo que desejo apagar os dados de {len(cliente_ids)} cliente(s)."
    )
    texto_confirmacao = st.text_input(
        f"Digite '{palavra_chave}' para habilitar o botão de exclusão:"
    )

    habilitar = check_ok and (texto_confirmacao.strip() == palavra_chave)

    if st.button(
        "🗑️ Executar Limpeza no Banco",
        type="primary",
        disabled=not habilitar,
        use_container_width=True,
    ):
        try:
            with st.spinner("Limpando registros no Supabase..."):
                res = _executar_limpeza(
                    driver_tipo,
                    driver_obj,
                    cliente_ids,
                    excluir_cadastro,
                    db_url_manual,
                )
            st.success("Limpeza concluída com sucesso!")
            df_res = pd.DataFrame(
                [{"Tabela": k, "Registros Apagados": v} for k, v in res.items()]
            )
            st.dataframe(df_res, use_container_width=True, hide_index=True)
        except Exception as e:
            st.error(f"Falha ao executar limpeza: {e}")
            with st.expander("Detalhes técnicos"):
                st.code(traceback.format_exc())


if __name__ == "__main__":
    main()

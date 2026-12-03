import ast
import streamlit as st
import pandas as pd
import psycopg2
from psycopg2.extras import RealDictCursor

st.set_page_config(
    page_title="Admin - Limpeza de Base Supabase",
    page_icon="🧹",
    layout="wide",
)


def obter_conexao():
    """Conecta ao PostgreSQL/Supabase usando as mesmas credenciais do app principal."""
    if "DATABASE_URL" in st.secrets:
        return psycopg2.connect(st.secrets["DATABASE_URL"])
    if "supabase" in st.secrets:
        cfg = st.secrets["supabase"]
        if "db_url" in cfg:
            return psycopg2.connect(cfg["db_url"])
        return psycopg2.connect(
            host=cfg["host"],
            port=cfg.get("port", 5432),
            dbname=cfg.get("dbname", "postgres"),
            user=cfg["user"],
            password=cfg["password"],
            sslmode=cfg.get("sslmode", "require"),
        )
    raise RuntimeError(
        "Credenciais do banco não encontradas em st.secrets (DATABASE_URL ou [supabase])."
    )


def listar_tabelas_existentes(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public'
            """
        )
        return {row[0] for row in cur.fetchall()}


def carregar_clientes():
    with obter_conexao() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, nome, cnpj, ativo, created_at
                FROM public.clientes
                ORDER BY id ASC
                """
            )
            return cur.fetchall()


def obter_contagens_por_clientes(cliente_ids):
    if not cliente_ids:
        return {}

    tabelas_alvo = [
        "produtos",
        "movimentacoes_diarias",
        "xmls_processados",
        "fechamentos_ciclo",
        "fatores_conversao",
        "xml_stage",
    ]
    contagens = {}

    with obter_conexao() as conn:
        existentes = listar_tabelas_existentes(conn)
        with conn.cursor() as cur:
            for tabela in tabelas_alvo:
                if tabela in existentes:
                    cur.execute(
                        f"SELECT COUNT(*) FROM public.{tabela} WHERE cliente_id = ANY(%s)",
                        (cliente_ids,),
                    )
                    contagens[tabela] = cur.fetchone()[0]
                else:
                    contagens[tabela] = None

            if "clientes" in existentes:
                cur.execute(
                    "SELECT COUNT(*) FROM public.clientes WHERE id = ANY(%s)",
                    (cliente_ids,),
                )
                contagens["clientes"] = cur.fetchone()[0]

    return contagens


def executar_limpeza_base(cliente_ids, excluir_cadastro_cliente=False):
    if not cliente_ids:
        return {}

    tabelas_dependentes = [
        "xml_stage",
        "xmls_processados",
        "movimentacoes_diarias",
        "fechamentos_ciclo",
        "fatores_conversao",
        "produtos",
    ]
    removidos = {}

    with obter_conexao() as conn:
        existentes = listar_tabelas_existentes(conn)
        with conn.cursor() as cur:
            for tabela in tabelas_dependentes:
                if tabela in existentes:
                    cur.execute(
                        f"DELETE FROM public.{tabela} WHERE cliente_id = ANY(%s)",
                        (cliente_ids,),
                    )
                    removidos[tabela] = cur.rowcount

            if excluir_cadastro_cliente and "clientes" in existentes:
                cur.execute(
                    "DELETE FROM public.clientes WHERE id = ANY(%s)",
                    (cliente_ids,),
                )
                removidos["clientes"] = cur.rowcount

        conn.commit()

    return removidos


def main():
    st.title("🧹 Administração — Limpeza de Base de Testes (Supabase)")
    st.caption(
        "Utilitário para zerar movimentações, XMLs, produtos e histórico de ciclos por cliente ou na base inteira."
    )

    try:
        clientes = carregar_clientes()
    except Exception as e:
        st.error(f"Erro ao conectar no Supabase: {e}")
        st.stop()

    if not clientes:
        st.info("Nenhum cliente cadastrado encontrado na tabela public.clientes.")
        st.stop()

    df_clientes = pd.DataFrame(clientes)
    opcoes_map = {
        f"[{c['id']}] {c['nome']} (CNPJ: {c.get('cnpj') or 'N/A'})": c["id"]
        for c in clientes
    }

    st.subheader("1. Selecione os Clientes para Limpeza")
    limpar_todos = st.checkbox(
        "Selecionar TODOS os clientes da base (Limpeza Geral)",
        value=False,
    )

    if limpar_todos:
        selecionados_labels = list(opcoes_map.keys())
        st.warning(
            f"Todos os {len(selecionados_labels)} cliente(s) cadastrado(s) foram marcados."
        )
    else:
        selecionados_labels = st.multiselect(
            "Escolha um ou mais clientes:",
            options=list(opcoes_map.keys()),
            placeholder="Selecione as lojas que deseja zerar...",
        )

    cliente_ids = [opcoes_map[lbl] for lbl in selecionados_labels]

    with st.expander("Visualizar tabela de clientes cadastrados", expanded=False):
        st.dataframe(df_clientes, use_container_width=True, hide_index=True)

    if not cliente_ids:
        st.info("Selecione ao menos um cliente acima para visualizar os registros e liberar a limpeza.")
        st.stop()

    st.divider()
    st.subheader("2. Diagnóstico Atual no Banco (Registros que serão apagados)")

    contagens = obter_contagens_por_clientes(cliente_ids)
    cols = st.columns(4)
    metricas_exibir = [
        ("Produtos (SKUs)", contagens.get("produtos")),
        ("Movimentações Diárias", contagens.get("movimentacoes_diarias")),
        ("XMLs Processados", contagens.get("xmls_processados")),
        ("Fechamentos de Ciclo", contagens.get("fechamentos_ciclo")),
    ]
    for idx, (titulo, valor) in enumerate(metricas_exibir):
        cols[idx].metric(titulo, valor if valor is not None else "N/A")

    st.divider()
    st.subheader("3. Modo de Limpeza e Confirmação")

    modo = st.radio(
        "O que deseja fazer com os clientes selecionados?",
        options=[
            "Zerar dados operacionais e manter o cadastro do cliente (Recomendado para reiniciar testes)",
            "Excluir TUDO, inclusive o cadastro do cliente na tabela public.clientes",
        ],
        index=0,
    )
    excluir_cliente = modo.startswith("Excluir TUDO")
    palavra_chave = "DELETAR TUDO" if excluir_cliente else "LIMPAR"

    col_conf1, col_conf2 = st.columns([1, 1])
    with col_conf1:
        check_ciente = st.checkbox(
            "Estou ciente de que esta ação é irreversível e apagará os dados selecionados no Supabase."
        )
    with col_conf2:
        texto_confirmacao = st.text_input(
            f"Digite '{palavra_chave}' para habilitar o botão:",
            placeholder=palavra_chave,
        ).strip().upper()

    habilitado = check_ciente and (texto_confirmacao == palavra_chave)

    if st.button(
        "🗑️ Executar Limpeza no Supabase",
        type="primary",
        disabled=not habilitado,
        use_container_width=True,
    ):
        try:
            with st.spinner("Limpando tabelas no Supabase..."):
                resultado = executar_limpeza_base(
                    cliente_ids=cliente_ids,
                    excluir_cadastro_cliente=excluir_cliente,
                )
            st.success("Limpeza concluída com sucesso!")
            resumo_str = " | ".join(
                f"{tabela}: {qtd} removido(s)" for tabela, qtd in resultado.items()
            )
            st.info(f"Resumo da operação: {resumo_str}")
            st.button("🔄 Atualizar Diagnóstico")
        except Exception as e:
            st.error(f"Falha ao executar limpeza no banco: {e}")


if __name__ == "__main__":
    main()

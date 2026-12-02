import urllib.parse
from datetime import datetime
import pandas as pd
import streamlit as st

from aba_indicadores import calcular_indicadores_estoque
from db_supabase import (
    carregar_movimentacoes_cliente,
    carregar_produtos_cliente,
    encerrar_ciclo_e_resetar_movimentacoes_db,
    listar_clientes,
)


def _formatar_moeda(valor: float) -> str:
    try:
        v = float(valor or 0.0)
    except (TypeError, ValueError):
        v = 0.0
    return f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _resolver_cliente_ativo(loja_nome_param: str = "") -> tuple[str | None, str, dict | None]:
    """Resolve o cliente ativo a partir do session_state ou pelo nome da loja."""
    cliente_id = st.session_state.get("cliente_id_ativo")
    try:
        clientes = listar_clientes() or []
    except Exception:
        clientes = []

    if cliente_id:
        for c in clientes:
            if str(c.get("id")) == str(cliente_id):
                nome = c.get("nome_loja") or loja_nome_param or "Loja Ativa"
                return str(cliente_id), str(nome), c
        return str(cliente_id), loja_nome_param or "Loja Ativa", None

    if clientes:
        alvo = (loja_nome_param or "").strip().lower()
        if alvo:
            for c in clientes:
                nl = str(c.get("nome_loja") or "").strip().lower()
                if nl and (nl == alvo or nl in alvo or alvo in nl):
                    return str(c["id"]), str(c.get("nome_loja") or loja_nome_param), c
        if len(clientes) == 1:
            c = clientes[0]
            return str(c["id"]), str(c.get("nome_loja") or loja_nome_param or "Loja Ativa"), c

    return None, loja_nome_param or "", None


def _garantir_indicadores_atualizados(cliente_id: str) -> pd.DataFrame:
    """Garante que os indicadores estejam calculados mesmo que o usuário não tenha clicado na Aba 4."""
    df_ind = st.session_state.get("df_indicadores_calculados", pd.DataFrame())
    if isinstance(df_ind, pd.DataFrame) and not df_ind.empty:
        return df_ind

    df_prod = st.session_state.get("df_xml_consolidado", pd.DataFrame())
    df_movs = st.session_state.get("df_movs_detalhadas", pd.DataFrame())

    if df_prod is None or df_prod.empty:
        df_prod = carregar_produtos_cliente(cliente_id)
        if not df_prod.empty:
            st.session_state["df_xml_consolidado"] = df_prod

    if df_movs is None or df_movs.empty:
        df_movs = carregar_movimentacoes_cliente(cliente_id)
        if not df_movs.empty:
            st.session_state["df_movs_detalhadas"] = df_movs

    if df_prod is None or df_prod.empty:
        return pd.DataFrame()

    dias_padrao = 30
    if df_movs is not None and not df_movs.empty and "Data_Emissao" in df_movs.columns:
        datas_validas = pd.to_datetime(df_movs["Data_Emissao"], errors="coerce").dropna()
        if not datas_validas.empty:
            dias_calc = int((datas_validas.max() - datas_validas.min()).days) + 1
            if 1 <= dias_calc <= 365:
                dias_padrao = dias_calc

    df_ind_calc, _ = calcular_indicadores_estoque(
        df_consolidado=df_prod,
        df_movs=df_movs,
        dias_periodo=dias_padrao,
    )
    st.session_state["df_indicadores_calculados"] = df_ind_calc.copy()
    return df_ind_calc


def renderizar_aba_fechamento(loja_nome: str = ""):
    st.subheader("📲 6. Fechamento de Ciclo, Resumo WhatsApp e Histórico")

    cliente_id, nome_loja_resolvido, cli_obj = _resolver_cliente_ativo(loja_nome)
    nome_exibicao = nome_loja_resolvido or loja_nome or "Loja Ativa"

    if not cliente_id:
        try:
            todos_clientes = listar_clientes() or []
        except Exception:
            todos_clientes = []

        if todos_clientes:
            st.info("Selecione abaixo a unidade para gerar o fechamento e o resumo de WhatsApp:")
            opcoes = {
                f"{c.get('nome_loja') or 'Unidade'} ({c.get('cnpj') or 'Sem CNPJ'})": c
                for c in todos_clientes
            }
            escolha = st.selectbox("Unidade para Fechamento:", list(opcoes.keys()), key="sel_cliente_aba6")
            cli_obj = opcoes[escolha]
            cliente_id = str(cli_obj["id"])
            nome_exibicao = str(cli_obj.get("nome_loja") or nome_exibicao)
            st.session_state["cliente_id_ativo"] = cliente_id
        else:
            st.warning("⚠️ Nenhuma loja cadastrada ou selecionada. Cadastre uma loja na barra lateral para continuar.")
            return

    st.caption(f"Unidade selecionada: **{nome_exibicao}** | ID: `{cliente_id}`")

    base_df = _garantir_indicadores_atualizados(cliente_id)

    if base_df is None or base_df.empty:
        st.info("ℹ️ Nenhum produto cadastrado para esta unidade. Cadastre ou importe o estoque inicial na Etapa 1.")
        return

    # Consolida métricas usando as colunas exatas do sistema
    total_skus = len(base_df)
    saldos = pd.to_numeric(base_df.get("Saldo_Calculado", 0), errors="coerce").fillna(0.0)
    qtd_ruptura = int((saldos <= 0).sum())

    s_str = base_df.get("Status_Estoque", pd.Series("", index=base_df.index)).astype(str)
    qtd_alerta = int(s_str.str.contains("Atenção|Baixo", case=False, na=False).sum())

    valor_compra_sugerida = float(
        pd.to_numeric(base_df.get("Investimento_Compra_RS", 0), errors="coerce").fillna(0.0).sum()
    )
    total_un_comprar = int(
        pd.to_numeric(base_df.get("Sugestao_Compra", 0), errors="coerce").fillna(0.0).sum()
    )
    faturamento_total = float(
        pd.to_numeric(base_df.get("Valor_Saidas", 0), errors="coerce").fillna(0.0).sum()
    )
    valor_estoque_total = float(
        pd.to_numeric(base_df.get("Valor_Estoque_Atual", 0), errors="coerce").fillna(0.0).sum()
    )
    perda_ruptura_total = float(
        pd.to_numeric(base_df.get("Perda_Financeira_Hist", 0), errors="coerce").fillna(0.0).sum()
    )
    dias_periodo = (
        int(base_df["Dias_Janela_Kardex"].max())
        if "Dias_Janela_Kardex" in base_df.columns and not base_df["Dias_Janela_Kardex"].dropna().empty
        else 30
    )

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("SKUs Analisados", f"{total_skus}")
    c2.metric("Em Ruptura (Zerados)", f"{qtd_ruptura}")
    c3.metric("Em Atenção (Baixo)", f"{qtd_alerta}")
    c4.metric("Investimento Sugerido", _formatar_moeda(valor_compra_sugerida))

    st.divider()

    # Controles de detalhamento da mensagem do WhatsApp
    col_opt1, col_opt2 = st.columns([1.2, 2])
    limite_itens = col_opt1.slider("Qtd. máxima de itens na mensagem:", min_value=5, max_value=50, value=15, step=5)
    incluir_todos_repor = col_opt2.checkbox(
        "Incluir todos os itens com Sugestão de Compra > 0 (ordenados por Curva ABC e perda)",
        value=True,
    )

    # Monta lista detalhada com quantidades e valores
    itens_criticos = []
    col_desc = next((c for c in ["Descrição", "Descricao", "Produto"] if c in base_df.columns), None)
    if col_desc:
        df_crit = base_df.copy()
        df_crit["_saldo"] = pd.to_numeric(df_crit.get("Saldo_Calculado", 0), errors="coerce").fillna(0.0)
        df_crit["_sug"] = pd.to_numeric(df_crit.get("Sugestao_Compra", 0), errors="coerce").fillna(0.0)
        df_crit["_dmd"] = pd.to_numeric(df_crit.get("DMD", 0), errors="coerce").fillna(0.0)
        df_crit["_perda"] = pd.to_numeric(df_crit.get("Perda_Financeira_Hist", 0), errors="coerce").fillna(0.0)
        df_crit["_inv"] = pd.to_numeric(df_crit.get("Investimento_Compra_RS", 0), errors="coerce").fillna(0.0)

        if incluir_todos_repor:
            mask = (
                (df_crit["_sug"] > 0)
                | (df_crit["_saldo"] <= 0)
                | df_crit.get("Status_Estoque", pd.Series("", index=df_crit.index)).astype(str).str.contains("Ruptura|Atenção|Baixo", case=False, na=False)
            )
        else:
            mask = (df_crit["_saldo"] <= 0) | df_crit.get("Status_Estoque", pd.Series("", index=df_crit.index)).astype(str).str.contains("Ruptura|Atenção|Baixo", case=False, na=False)

        df_crit = df_crit[mask].sort_values(
            by=["Curva_ABC", "_perda", "_sug"] if "Curva_ABC" in df_crit.columns else ["_perda", "_sug"],
            ascending=[True, False, False] if "Curva_ABC" in df_crit.columns else [False, False],
        )

        for _, row in df_crit.head(limite_itens).iterrows():
            desc = str(row.get(col_desc, "")).strip()
            curva = str(row.get("Curva_ABC", "")).strip()
            est_val = float(row["_saldo"])
            sug_val = int(round(float(row["_sug"])))
            dmd_val = float(row["_dmd"])
            inv_val = float(row["_inv"])

            tag_status = "🚨" if est_val <= 0 else "⚠️"
            tag_curva = f"[{curva}] " if curva else ""
            detalhe_qtd = f"Est: {est_val:g} un. | Venda/dia: {dmd_val:.1f}"
            if sug_val > 0:
                detalhe_qtd += f" | *Comprar: {sug_val} un.*"
                if inv_val > 0:
                    detalhe_qtd += f" ({_formatar_moeda(inv_val)})"

            itens_criticos.append(f"{tag_status} {tag_curva}*{desc}*\n   ↳ {detalhe_qtd}")

    data_hoje = datetime.now().strftime("%d/%m/%Y")
    bloco_itens = "\n".join(itens_criticos) if itens_criticos else "• Nenhum item crítico ou sugestão de compra neste ciclo."

    texto_padrao = (
        f"📊 *FECHAMENTO & REPOSIÇÃO — {nome_exibicao.upper()}*\n"
        f"📅 Data: {data_hoje} (Janela: {dias_periodo} dias)\n\n"
        f"💵 *Faturamento no Período:* {_formatar_moeda(faturamento_total)}\n"
        f"📦 *Capital em Estoque:* {_formatar_moeda(valor_estoque_total)}\n"
        f"📉 *Venda Perdida (Ruptura):* {_formatar_moeda(perda_ruptura_total)}\n\n"
        f"📋 *Resumo Operacional ({total_skus} SKUs):*\n"
        f"🚨 Zerados hoje: *{qtd_ruptura}* itens\n"
        f"⚠️ Estoque baixo: *{qtd_alerta}* itens\n"
        f"🛒 *Pedido Sugerido:* *{total_un_comprar} un.* ({_formatar_moeda(valor_compra_sugerida)})\n\n"
        f"*Detalhes e Quantidades para Reposição:*\n"
        f"{bloco_itens}\n\n"
        f"_Gerado automaticamente pelo Copiloto Varejo Inteligente._"
    )

    st.markdown("### 💬 Mensagem Executiva para WhatsApp")
    msg_editada = st.text_area(
        "Revise ou edite o texto antes de enviar:",
        value=texto_padrao,
        height=340,
        key=f"msg_wpp_{cliente_id}_{len(itens_criticos)}_{limite_itens}_{incluir_todos_repor}",
    )

    telefone_wpp = ""
    if isinstance(cli_obj, dict):
        telefone_wpp = "".join(ch for ch in str(cli_obj.get("telefone_whatsapp") or "") if ch.isdigit())

    texto_url = urllib.parse.quote(msg_editada)
    if telefone_wpp:
        if not telefone_wpp.startswith("55"):
            telefone_wpp = "55" + telefone_wpp
        link_wpp = f"https://wa.me/{telefone_wpp}?text={texto_url}"
    else:
        link_wpp = f"https://wa.me/?text={texto_url}"

    st.link_button("📲 Abrir e Enviar no WhatsApp", link_wpp, type="primary")

    st.divider()

    # Encerramento de Ciclo e Limpeza do JSONB no Supabase
    st.markdown("### 🔒 Encerramento de Ciclo (Virada de Saldo & Limpeza JSONB)")
    st.info(
        "Ao encerrar o ciclo, os saldos finais e acumulados de vendas/dias disponíveis são gravados na tabela "
        "**produtos** e os registros diários em **JSONB** (`movimentacoes_diarias`) deste ciclo são removidos do banco para manter o sistema leve."
    )

    confirmar = st.checkbox(
        f"Confirmo que desejo encerrar o ciclo atual da unidade **{nome_exibicao}** e limpar as movimentações diárias consolidadas.",
        key=f"chk_encerrar_{cliente_id}",
    )

    if st.button("🔒 Encerrar Ciclo na Nuvem", type="secondary", disabled=not confirmar, key=f"btn_encerrar_{cliente_id}"):
        with st.spinner("Gravando saldos finais e limpando movimentações diárias no Supabase..."):
            try:
                resumo_kpi = {
                    "dias_periodo": dias_periodo,
                    "faturamento_total": faturamento_total,
                    "valor_estoque_total": valor_estoque_total,
                    "qtd_ruptura": qtd_ruptura,
                    "perda_ruptura_total": perda_ruptura_total,
                }

                encerrar_ciclo_e_resetar_movimentacoes_db(
                    cliente_id=cliente_id,
                    df_ind=base_df,
                    resumo_kpi=resumo_kpi,
                )

                df_prod_novo = carregar_produtos_cliente(cliente_id)
                st.session_state["df_xml_consolidado"] = df_prod_novo
                st.session_state["df_movs_detalhadas"] = pd.DataFrame()
                if "df_indicadores_calculados" in st.session_state:
                    del st.session_state["df_indicadores_calculados"]

                st.success("✅ Ciclo encerrado com sucesso! Os saldos viraram para o próximo ciclo e os registros diários em JSONB foram limpos.")
                st.rerun()
            except Exception as e:
                st.error(f"❌ Erro ao encerrar ciclo: {e}")

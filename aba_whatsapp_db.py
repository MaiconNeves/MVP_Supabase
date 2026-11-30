import urllib.parse
from datetime import datetime
import pandas as pd
import streamlit as st

from db_supabase import (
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
    """
    Resolve o cliente ativo a partir do session_state ou pelo nome da loja.
    """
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

    # Busca nas chaves reais gravadas pelo MVP_Varejo.py e aba_indicadores.py
    df_prod = st.session_state.get("df_xml_consolidado", pd.DataFrame())
    df_ind = st.session_state.get("df_indicadores_calculados", pd.DataFrame())

    # Fallback: se a sessão ainda não carregou, busca direto do Supabase
    if (df_prod is None or df_prod.empty) and (df_ind is None or df_ind.empty):
        df_prod = carregar_produtos_cliente(cliente_id)
        if not df_prod.empty:
            st.session_state["df_xml_consolidado"] = df_prod

    st.caption(f"Unidade selecionada: **{nome_exibicao}** | ID: `{cliente_id}`")

    if (df_prod is None or df_prod.empty) and (df_ind is None or df_ind.empty):
        st.info("ℹ️ Nenhum produto cadastrado para esta unidade. Cadastre ou importe o estoque inicial na Etapa 1.")
        return

    tem_indicadores = isinstance(df_ind, pd.DataFrame) and not df_ind.empty
    base_df = df_ind if tem_indicadores else df_prod

    if not tem_indicadores:
        st.warning(
            "💡 Dica: Abra a aba **4. Indicadores e Kardex** antes de gerar o resumo para calcular "
            "automaticamente as rupturas, vendas perdidas e sugestões de compra."
        )

    # Consolida métricas usando as colunas exatas do sistema
    total_skus = len(base_df)
    qtd_ruptura = 0
    qtd_alerta = 0
    valor_compra_sugerida = 0.0
    faturamento_total = 0.0
    valor_estoque_total = 0.0
    perda_ruptura_total = 0.0
    dias_periodo = 30
    itens_criticos = []

    if "Saldo_Calculado" in base_df.columns:
        saldos = pd.to_numeric(base_df["Saldo_Calculado"], errors="coerce").fillna(0.0)
        qtd_ruptura = int((saldos <= 0).sum())

    if "Status_Estoque" in base_df.columns:
        s_str = base_df["Status_Estoque"].astype(str)
        qtd_alerta = int(s_str.str.contains("Atenção|Baixo", case=False, na=False).sum())

    if "Investimento_Compra_RS" in base_df.columns:
        valor_compra_sugerida = float(pd.to_numeric(base_df["Investimento_Compra_RS"], errors="coerce").fillna(0.0).sum())
    elif "Sugestao_Compra" in base_df.columns and "Custo_Unitario" in base_df.columns:
        sug_num = pd.to_numeric(base_df["Sugestao_Compra"], errors="coerce").fillna(0.0)
        custo_num = pd.to_numeric(base_df["Custo_Unitario"], errors="coerce").fillna(0.0)
        valor_compra_sugerida = float((sug_num * custo_num).sum())

    if "Valor_Saidas" in base_df.columns:
        faturamento_total = float(pd.to_numeric(base_df["Valor_Saidas"], errors="coerce").fillna(0.0).sum())
    if "Valor_Estoque_Atual" in base_df.columns:
        valor_estoque_total = float(pd.to_numeric(base_df["Valor_Estoque_Atual"], errors="coerce").fillna(0.0).sum())
    if "Perda_Financeira_Hist" in base_df.columns:
        perda_ruptura_total = float(pd.to_numeric(base_df["Perda_Financeira_Hist"], errors="coerce").fillna(0.0).sum())
    if "Dias_Janela_Kardex" in base_df.columns and not base_df["Dias_Janela_Kardex"].dropna().empty:
        dias_periodo = int(base_df["Dias_Janela_Kardex"].max())

    # Lista dos principais itens críticos / prioridades de reposição
    col_desc = next((c for c in ["Descrição", "Descricao", "Produto"] if c in base_df.columns), None)
    if col_desc:
        df_crit = base_df.copy()
        if "Status_Estoque" in df_crit.columns:
            mask = df_crit["Status_Estoque"].astype(str).str.contains("Ruptura|Atenção|Baixo", case=False, na=False)
            df_crit = df_crit[mask]
        elif "Saldo_Calculado" in df_crit.columns:
            df_crit = df_crit[pd.to_numeric(df_crit["Saldo_Calculado"], errors="coerce").fillna(0.0) <= 0]

        for _, row in df_crit.head(10).iterrows():
            desc = str(row.get(col_desc, "")).strip()
            est_val = float(pd.to_numeric(row.get("Saldo_Calculado", 0), errors="coerce") or 0)
            sug_val = float(pd.to_numeric(row.get("Sugestao_Compra", 0), errors="coerce") or 0)
            linha = f"• {desc} (Est: {est_val:g}"
            if sug_val > 0:
                linha += f" | Comprar: {int(sug_val)}"
            linha += ")"
            itens_criticos.append(linha)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("SKUs Analisados", f"{total_skus}")
    c2.metric("Em Ruptura (Zerados)", f"{qtd_ruptura}")
    c3.metric("Em Atenção (Baixo)", f"{qtd_alerta}")
    c4.metric("Investimento Sugerido", _formatar_moeda(valor_compra_sugerida))

    st.divider()

    # Monta texto padrão para WhatsApp
    data_hoje = datetime.now().strftime("%d/%m/%Y")
    bloco_itens = "\n".join(itens_criticos) if itens_criticos else "• Nenhum item crítico identificado neste ciclo."

    texto_padrao = (
        f"📊 *RESUMO DE ESTOQUE & REPOSIÇÃO — {nome_exibicao.upper()}*\n"
        f"📅 Data: {data_hoje}\n\n"
        f"✅ *SKUs Analisados:* {total_skus}\n"
        f"🚨 *Itens em Ruptura:* {qtd_ruptura}\n"
        f"⚠️ *Itens em Atenção:* {qtd_alerta}\n"
        f"💰 *Sugestão de Compra:* {_formatar_moeda(valor_compra_sugerida)}\n\n"
        f"*Principais Prioridades de Reposição:*\n"
        f"{bloco_itens}\n\n"
        f"_Gerado automaticamente pelo Sistema de Gestão de Estoque._"
    )

    st.markdown("### 💬 Mensagem Executiva para WhatsApp")
    msg_editada = st.text_area(
        "Revise ou edite o texto antes de enviar:",
        value=texto_padrao,
        height=260,
        key=f"msg_wpp_{cliente_id}",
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

                # Recarrega os saldos virados do Supabase na sessão atual
                df_prod_novo = carregar_produtos_cliente(cliente_id)
                st.session_state["df_xml_consolidado"] = df_prod_novo
                st.session_state["df_movs_detalhadas"] = pd.DataFrame()
                if "df_indicadores_calculados" in st.session_state:
                    del st.session_state["df_indicadores_calculados"]

                st.success("✅ Ciclo encerrado com sucesso! Os saldos viraram para o próximo ciclo e os registros diários em JSONB foram limpos.")
                st.rerun()
            except Exception as e:
                st.error(f"❌ Erro ao encerrar ciclo: {e}")

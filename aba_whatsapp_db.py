from datetime import datetime
import urllib.parse
import pandas as pd
import streamlit as st

from db_supabase import encerrar_ciclo_e_resetar_movimentacoes_db


def _obter_cliente_id_sessao() -> str | None:
    """Busca o ID do cliente ativo cobrindo todas as chaves usadas no session_state."""
    cid = st.session_state.get("cliente_id_ativo")
    if cid:
        return str(cid)

    cliente_atual = st.session_state.get("cliente_atual")
    if isinstance(cliente_atual, dict) and cliente_atual.get("id"):
        return str(cliente_atual["id"])

    cid_legacy = st.session_state.get("cliente_id")
    if cid_legacy:
        return str(cid_legacy)

    return None


def _gerar_texto_whatsapp(
    loja_nome: str,
    df_ind: pd.DataFrame,
    data_inicio: str = "",
    data_fim: str = "",
) -> str:
    """Monta a mensagem executiva formatada para envio via WhatsApp ao gestor da loja."""
    periodo_txt = f" ({data_inicio} a {data_fim})" if data_inicio and data_fim else ""
    linhas = [
        f"*RESUMO DE ESTOQUE E RUPTURA - {loja_nome.upper()}*{periodo_txt}",
        f"_Gerado em {datetime.now().strftime('%d/%m/%Y %H:%M')}_",
        "",
    ]

    if df_ind is None or df_ind.empty:
        linhas.append("Sem movimentacoes consolidadas para o periodo atual.")
        return "\n".join(linhas)

    total_skus = len(df_ind)
    rupturas = df_ind[df_ind["Status_Estoque"].str.contains("Ruptura|Crítico|Critico", case=False, na=False)]
    qtd_ruptura = len(rupturas)

    receita_perdida = 0.0
    if "Receita_Perdida_Est" in df_ind.columns:
        receita_perdida = float(pd.to_numeric(df_ind["Receita_Perdida_Est"], errors="coerce").fillna(0).sum())

    valor_estoque_atual = 0.0
    if "Valor_Estoque_Atual" in df_ind.columns:
        valor_estoque_atual = float(pd.to_numeric(df_ind["Valor_Estoque_Atual"], errors="coerce").fillna(0).sum())

    linhas.extend([
        f"• *SKUs Monitorados:* {total_skus}",
        f"• *Itens em Ruptura / Críticos:* {qtd_ruptura}",
        f"• *Valor Estimado em Estoque:* R$ {valor_estoque_atual:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
        f"• *Perda Estimada por Ruptura:* R$ {receita_perdida:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
        "",
    ])

    if not rupturas.empty:
        linhas.append("*TOP ITENS PRIORITÁRIOS PARA REPOSIÇÃO:*")
        col_ord = "Receita_Perdida_Est" if "Receita_Perdida_Est" in rupturas.columns else "Vendas_Periodo"
        top_itens = rupturas.sort_values(by=col_ord, ascending=False).head(8)

        for _, row in top_itens.iterrows():
            desc = str(row.get("Descricao", row.get("SKU", "")))[:38]
            est = float(row.get("Estoque_Final", 0))
            sug = float(row.get("Sugestao_Compra", 0)) if "Sugestao_Compra" in row else 0.0
            if sug > 0:
                linhas.append(f"- {desc} | Est: {est:.0f} un | Comprar: *{sug:.0f} un*")
            else:
                linhas.append(f"- {desc} | Est: {est:.0f} un ({row.get('Status_Estoque', 'Atenção')})")
        linhas.append("")

    linhas.append("Qualquer dúvida sobre a reposição, estou à disposição!")
    return "\n".join(linhas)


def renderizar_aba_fechamento(loja_nome: str):
    """Renderiza a Aba 6: Fechamento de Ciclo, Resumo WhatsApp e Limpeza JSONB."""
    st.subheader("6. Fechamento de Ciclo & Resumo Executivo (WhatsApp)")

    cliente_id = _obter_cliente_id_sessao()
    if not cliente_id:
        st.warning("Selecione ou cadastre uma loja no menu lateral antes de acessar o fechamento.")
        return

    df_produtos = st.session_state.get("df_produtos", pd.DataFrame())
    df_movs = st.session_state.get("df_movs_detalhadas", pd.DataFrame())
    df_ind = st.session_state.get("indicadores_kardex", pd.DataFrame())

    if df_produtos is None or df_produtos.empty:
        st.info("Nenhum produto cadastrado para esta unidade. Cadastre ou importe o estoque inicial na Etapa 1.")
        return

    # Determina intervalo de datas exibido no resumo
    data_ini_str, data_fim_str = "", ""
    if df_movs is not None and not df_movs.empty and "Data" in df_movs.columns:
        datas_validas = pd.to_datetime(df_movs["Data"], errors="coerce").dropna()
        if not datas_validas.empty:
            data_ini_str = datas_validas.min().strftime("%d/%m/%Y")
            data_fim_str = datas_validas.max().strftime("%d/%m/%Y")

    # KPIs rápidos do fechamento
    col1, col2, col3, col4 = st.columns(4)
    total_skus = len(df_produtos)
    qtd_movs = len(df_movs) if df_movs is not None else 0

    qtd_ruptura = 0
    perda_est = 0.0
    if df_ind is not None and not df_ind.empty:
        if "Status_Estoque" in df_ind.columns:
            qtd_ruptura = int(
                df_ind["Status_Estoque"]
                .astype(str)
                .str.contains("Ruptura|Crítico|Critico", case=False, na=False)
                .sum()
            )
        if "Receita_Perdida_Est" in df_ind.columns:
            perda_est = float(pd.to_numeric(df_ind["Receita_Perdida_Est"], errors="coerce").fillna(0).sum())

    col1.metric("SKUs Ativos", f"{total_skus}")
    col2.metric("Registros Consolidados", f"{qtd_movs}")
    col3.metric("Itens em Ruptura/Críticos", f"{qtd_ruptura}")
    col4.metric(
        "Perda Est. Ruptura",
        f"R$ {perda_est:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
    )

    if df_ind is None or df_ind.empty:
        st.info("Dica: Abra a aba **4. Indicadores e Kardex** antes do fechamento para atualizar os cálculos de ruptura e sugestão de compra.")

    st.markdown("---")
    st.markdown("### 📱 Mensagem Pronta para WhatsApp")

    texto_wpp = _gerar_texto_whatsapp(
        loja_nome=loja_nome,
        df_ind=df_ind,
        data_inicio=data_ini_str,
        data_fim=data_fim_str,
    )

    texto_editado = st.text_area(
        "Revise ou edite o resumo antes de enviar:",
        value=texto_wpp,
        height=280,
        key=f"txt_wpp_{cliente_id}",
    )

    col_btn1, col_btn2 = st.columns([1, 2])
    with col_btn1:
        texto_url = urllib.parse.quote(texto_editado)
        link_wpp = f"https://api.whatsapp.com/send?text={texto_url}"
        st.link_button("📲 Abrir no WhatsApp", link_wpp, use_container_width=True)

    with col_btn2:
        st.download_button(
            label="📥 Baixar Resumo (.txt)",
            data=texto_editado.encode("utf-8"),
            file_name=f"resumo_{loja_nome.lower().replace(' ', '_')}_{datetime.now().strftime('%Y%m%d')}.txt",
            mime="text/plain",
            use_container_width=True,
        )

    st.markdown("---")
    st.markdown("### 🔒 Encerrar Ciclo Atual")
    st.caption(
        "Ao encerrar o ciclo, os saldos finais calculados passam a ser o novo Estoque Inicial dos produtos, "
        "os acumulados históricos são atualizados e os registros diários (JSONB) deste período são limpos para manter o banco leve."
    )

    confirmar_fechamento = st.checkbox(
        "Confirmo que revisei os indicadores e desejo encerrar o ciclo atual desta unidade.",
        key=f"chk_fechar_{cliente_id}",
    )

    if st.button(
        "✅ Encerrar Ciclo e Iniciar Novo Período",
        type="primary",
        disabled=not confirmar_fechamento,
        use_container_width=True,
    ):
        with st.spinner("Consolidando saldos finais e limpando movimentações diárias no Supabase..."):
            try:
                df_para_fechar = df_ind if (df_ind is not None and not df_ind.empty) else df_produtos
                encerrar_ciclo_e_resetar_movimentacoes_db(
                    cliente_id=cliente_id,
                    df_fechamento=df_para_fechar,
                )

                # Atualiza estoque inicial na memória e limpa movimentações consolidadas
                if df_ind is not None and not df_ind.empty and "Estoque_Final" in df_ind.columns:
                    mapa_final = dict(zip(df_ind["SKU"].astype(str), df_ind["Estoque_Final"]))
                    df_produtos["Estoque_Inicial"] = (
                        df_produtos["SKU"].astype(str).map(mapa_final).fillna(df_produtos["Estoque_Inicial"])
                    )
                    st.session_state["df_produtos"] = df_produtos

                st.session_state["df_movs_detalhadas"] = pd.DataFrame()
                st.session_state["indicadores_kardex"] = pd.DataFrame()

                st.success("Ciclo encerrado com sucesso! Os saldos finais foram gravados como novo estoque inicial e o histórico diário foi limpo.")
                st.rerun()
            except Exception as e:
                st.error(f"Erro ao encerrar ciclo no banco de dados: {e}")

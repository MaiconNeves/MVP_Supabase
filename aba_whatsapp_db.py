import streamlit as st
import pandas as pd
import numpy as np
from urllib.parse import quote
import io
import zipfile
from db_supabase import encerrar_ciclo_e_resetar_movimentacoes_db


def _gerar_zip_relatorios_fechamento(df_produtos: pd.DataFrame, kpis: dict, cliente_nome: str) -> bytes:
    """Gera um pacote ZIP com 3 planilhas Excel organizadas para envio e auditoria do cliente."""
    buf_zip = io.BytesIO()
    nome_limpo = "".join([c if c.isalnum() else "_" for c in str(cliente_nome)]).strip("_") or "Loja"

    with zipfile.ZipFile(buf_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        # 1. Resumo Executivo & Financeiro
        buf_resumo = io.BytesIO()
        df_resumo = pd.DataFrame([
            {"Indicador": "Loja / Cliente", "Valor": cliente_nome},
            {"Indicador": "Faturamento Estimado (Saídas)", "Valor": round(float(kpis.get("faturamento", 0.0)), 2)},
            {"Indicador": "Lucro Bruto Estimado", "Valor": round(float(kpis.get("lucro", 0.0)), 2)},
            {"Indicador": "Margem Bruta Média (%)", "Valor": round(float(kpis.get("margem_media", 0.0)), 2)},
            {"Indicador": "Capital Parado em Estoque (Custo)", "Valor": round(float(kpis.get("capital_parado", 0.0)), 2)},
            {"Indicador": "Venda Perdida Estimada (Ruptura)", "Valor": round(float(kpis.get("venda_perdida", 0.0)), 2)},
            {"Indicador": "SKUs em Ruptura Crítica", "Valor": int(kpis.get("skus_ruptura", 0))},
            {"Indicador": "Total de SKUs Monitorados", "Valor": len(df_produtos)},
        ])
        with pd.ExcelWriter(buf_resumo, engine="openpyxl") as writer:
            df_resumo.to_excel(writer, index=False, sheet_name="Resumo_Executivo")
        zf.writestr(f"01_Resumo_Executivo_{nome_limpo}.xlsx", buf_resumo.getvalue())

        # 2. Lista de Compras Sugerida (Reposição)
        buf_compras = io.BytesIO()
        df_compras = df_produtos.copy()
        if "Sugestao_Compra_UN" in df_compras.columns:
            df_compras = df_compras[df_compras["Sugestao_Compra_UN"] > 0].copy()
        cols_compras = [
            c for c in [
                "SKU", "Descricao", "Unidade_Entrada", "Fator_Conversao",
                "Estoque_Calculado", "Venda_Media_Dia_Real", "Cobertura_Dias",
                "Sugestao_Compra_UN", "Preco_Custo_UN", "Investimento_Compra_Estimado", "Status"
            ] if c in df_compras.columns
        ]
        if cols_compras:
            df_compras = df_compras[cols_compras].sort_values(
                by="Investimento_Compra_Estimado" if "Investimento_Compra_Estimado" in cols_compras else cols_compras[0],
                ascending=False
            )
        with pd.ExcelWriter(buf_compras, engine="openpyxl") as writer:
            df_compras.to_excel(writer, index=False, sheet_name="Sugestao_Compras")
        zf.writestr(f"02_Lista_Compras_Reposicao_{nome_limpo}.xlsx", buf_compras.getvalue())

        # 3. Posição Geral de Estoque (Fechamento de Ciclo)
        buf_estoque = io.BytesIO()
        cols_est = [
            c for c in [
                "SKU", "Descricao", "Saldo_Inicial_UN", "Entradas_UN", "Saidas_UN",
                "Estoque_Calculado", "Preco_Custo_UN", "Preco_Venda_UN",
                "Dias_Disponiveis", "Dias_Ruptura", "Status"
            ] if c in df_produtos.columns
        ]
        df_est = df_produtos[cols_est].copy() if cols_est else df_produtos.copy()
        with pd.ExcelWriter(buf_estoque, engine="openpyxl") as writer:
            df_est.to_excel(writer, index=False, sheet_name="Posicao_Estoque")
        zf.writestr(f"03_Posicao_Estoque_Fechamento_{nome_limpo}.xlsx", buf_estoque.getvalue())

    buf_zip.seek(0)
    return buf_zip.getvalue()


def _montar_texto_whatsapp(df_produtos: pd.DataFrame, kpis: dict, cliente_nome: str) -> str:
    fat = float(kpis.get("faturamento", 0.0))
    lucro = float(kpis.get("lucro", 0.0))
    margem = float(kpis.get("margem_media", 0.0))
    perdida = float(kpis.get("venda_perdida", 0.0))
    rupturas = int(kpis.get("skus_ruptura", 0))
    parado = float(kpis.get("capital_parado", 0.0))

    top_ruptura_txt = ""
    if not df_produtos.empty and "Venda_Perdida_Est" in df_produtos.columns:
        df_rup = df_produtos[df_produtos["Venda_Perdida_Est"] > 0].sort_values("Venda_Perdida_Est", ascending=False).head(5)
        if not df_rup.empty:
            linhas = []
            for _, r in df_rup.iterrows():
                desc = str(r.get("Descricao", ""))[:32]
                vp = float(r.get("Venda_Perdida_Est", 0.0))
                sug = float(r.get("Sugestao_Compra_UN", 0.0))
                linhas.append(f"• {desc} (Perda: R$ {vp:,.2f} | Comprar: {sug:,.0f} UN)")
            top_ruptura_txt = "\n*🚨 TOP ITENS EM RUPTURA (REPOSIÇÃO URGENTE):*\n" + "\n".join(linhas) + "\n"

    msg = (
        f"*📊 RESUMO DE PERFORMANCE & ESTOQUE — {cliente_nome.upper()}*\n\n"
        f"💰 *Faturamento no Ciclo:* R$ {fat:,.2f}\n"
        f"📈 *Lucro Bruto Est.:* R$ {lucro:,.2f} ({margem:.1f}%)\n"
        f"📦 *Capital em Estoque:* R$ {parado:,.2f}\n"
        f"⚠️ *Venda Perdida (Ruptura):* R$ {perdida:,.2f} ({rupturas} SKUs)\n"
        f"{top_ruptura_txt}\n"
        f"📎 _Segue em anexo o pacote completo com a Lista de Compras Sugerida e o Fechamento de Estoque._"
    )
    return msg


def renderizar_aba_fechamento(
    df_produtos: pd.DataFrame,
    df_movs: pd.DataFrame,
    kpis: dict,
    cliente_id: str = "",
    cliente_nome: str = "Cliente",
    telefone_whatsapp: str = ""
):
    st.subheader("📲 5. Entrega Executiva (WhatsApp) & Fechamento de Ciclo")
    st.caption(
        "Gere o relatório executivo para envio ao lojista e encerre o ciclo atual. "
        "Ao encerrar o ciclo, o estoque calculado passa a ser o novo Saldo Inicial e os movimentos diários são consolidados."
    )

    if df_produtos is None or df_produtos.empty:
        st.warning("Nenhum produto carregado para gerar o fechamento.")
        return

    col1, col2 = st.columns([1.2, 1])

    with col1:
        st.markdown("#### 💬 Mensagem Pronta para WhatsApp")
        texto_wpp = _montar_texto_whatsapp(df_produtos, kpis, cliente_nome)
        texto_editado = st.text_area(
            "Revise ou personalize o resumo antes de enviar:",
            value=texto_wpp,
            height=260,
            key="txt_wpp_fechamento"
        )

        tel_limpo = "".join([c for c in str(telefone_whatsapp) if c.isdigit()])
        if tel_limpo and not tel_limpo.startswith("55"):
            tel_limpo = "55" + tel_limpo

        url_wpp = f"https://wa.me/{tel_limpo}?text={quote(texto_editado)}" if tel_limpo else f"https://wa.me/?text={quote(texto_editado)}"
        st.link_button("📲 Abrir no WhatsApp Web / App", url_wpp, use_container_width=True, type="primary")

    with col2:
        st.markdown("#### 📦 Pacote de Planilhas do Cliente (.ZIP)")
        st.info(
            "O pacote contém 3 arquivos Excel prontos:\n"
            "1. **Resumo Executivo** (KPIs financeiros)\n"
            "2. **Lista de Compras Sugerida** (Reposição)\n"
            "3. **Posição de Estoque** (Auditoria do ciclo)"
        )
        zip_bytes = _gerar_zip_relatorios_fechamento(df_produtos, kpis, cliente_nome)
        nome_arq = f"Fechamento_{''.join([c if c.isalnum() else '_' for c in cliente_nome])}.zip"
        st.download_button(
            label="📥 Baixar Pacote Completo (.ZIP)",
            data=zip_bytes,
            file_name=nome_arq,
            mime="application/zip",
            use_container_width=True
        )

    st.divider()
    st.markdown("#### 🔒 Encerrar Ciclo Atual na Nuvem (Rollover de Estoque)")
    st.warning(
        "**Atenção:** Esta ação irá:\n"
        "1. Gravar o **Estoque Calculado atual** como o novo **Saldo Inicial** de cada produto;\n"
        "2. Acumular o histórico de vendas e dias disponíveis no cadastro para manter a inteligência de giro;\n"
        "3. Limpar os registros diários consolidados (`movimentacoes_diarias`) deste ciclo para manter o banco leve."
    )

    confirmar = st.checkbox(
        f"Confirmo que já baixei os relatórios de **{cliente_nome}** e desejo encerrar este ciclo.",
        key="chk_confirmar_encerramento_ciclo"
    )

    if st.button("🔒 Encerrar Ciclo e Iniciar Novo Período", disabled=not confirmar, type="secondary"):
        if not cliente_id:
            st.error("Selecione um cliente válido na barra lateral antes de encerrar o ciclo.")
            return

        with st.spinner("Consolidando saldos iniciais e limpando movimentações do ciclo na nuvem..."):
            ok = encerrar_ciclo_e_resetar_movimentacoes_db(cliente_id, df_produtos)
            if ok:
                # Atualiza o estado em memória imediatamente para refletir o novo ciclo
                df_novo = df_produtos.copy()
                if "Estoque_Calculado" in df_novo.columns:
                    df_novo["Saldo_Inicial_UN"] = pd.to_numeric(df_novo["Estoque_Calculado"], errors="coerce").fillna(0.0)
                df_novo["Entradas_UN"] = 0.0
                df_novo["Saidas_UN"] = 0.0
                st.session_state["df_produtos_ativos"] = df_novo
                st.session_state["df_movs_detalhadas"] = pd.DataFrame()
                st.success("✅ Ciclo encerrado com sucesso! Novo saldo inicial gravado e movimentações diárias limpas.")
                st.rerun()
            else:
                st.error("❌ Erro ao encerrar o ciclo no banco de dados. Verifique a conexão com o Supabase.")

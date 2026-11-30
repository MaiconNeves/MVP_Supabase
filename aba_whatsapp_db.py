import urllib.parse
from datetime import datetime
import pandas as pd
import streamlit as st
from db_supabase import (
    encerrar_ciclo_e_resetar_movimentacoes_db,
    registrar_fechamento_ciclo_db,
)


def _formatar_moeda(valor: float) -> str:
    return f"R$ {valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _limpar_telefone_whatsapp(telefone: str) -> str:
    digits = "".join(filter(str.isdigit, str(telefone or "")))
    if not digits:
        return ""
    if len(digits) in (10, 11):
        digits = "55" + digits
    return digits


def _gerar_resumo_whatsapp(
    loja_nome: str,
    df_prod: pd.DataFrame,
    indicadores: dict,
    observacoes: str = "",
) -> str:
    data_hoje = datetime.now().strftime("%d/%m/%Y")
    total_skus = len(df_prod)
    estoque_total = float(df_prod["Estoque_Atual"].sum()) if "Estoque_Atual" in df_prod.columns else 0.0
    valor_estoque = (
        float((df_prod["Estoque_Atual"] * df_prod["Custo_Unitario"]).sum())
        if {"Estoque_Atual", "Custo_Unitario"}.issubset(df_prod.columns)
        else 0.0
    )

    ruptura_itens = indicadores.get("itens_ruptura", 0)
    perda_ruptura = indicadores.get("perda_estimada_ruptura", 0.0)
    giro_medio = indicadores.get("giro_medio", 0.0)
    cobertura_media = indicadores.get("cobertura_media_dias", 0.0)
    receita_periodo = indicadores.get("receita_total", 0.0)
    margem_media = indicadores.get("margem_media_pct", 0.0)

    linhas = [
        f"*RELATÓRIO DE FECHAMENTO DE CICLO — {loja_nome.upper()}*",
        f"Data de Referência: {data_hoje}",
        "",
        "*1. Posição de Estoque*",
        f"• SKUs Ativos: {total_skus}",
        f"• Volume Físico Total: {estoque_total:,.0f} un".replace(",", "."),
        f"• Valor em Estoque (Custo): {_formatar_moeda(valor_estoque)}",
        "",
        "*2. Performance & Eficiência*",
        f"• Faturamento no Ciclo: {_formatar_moeda(receita_periodo)}",
        f"• Margem Bruta Média: {margem_media:.1f}%",
        f"• Giro de Estoque: {giro_medio:.2f}x",
        f"• Cobertura Média: {cobertura_media:.1f} dias",
        "",
        "*3. Alertas de Ruptura*",
        f"• Produtos com Ruptura: {ruptura_itens}",
        f"• Venda Perdida Estimada: {_formatar_moeda(perda_ruptura)}",
    ]

    if "Status_Ruptura" in df_prod.columns and "Descricao" in df_prod.columns:
        criticos = df_prod[df_prod["Status_Ruptura"].astype(str).str.contains("Ruptura|Crítico", case=False, na=False)]
        if not criticos.empty:
            linhas.append("")
            linhas.append("*Top Itens Críticos / Ruptura:*")
            for _, row in criticos.head(5).iterrows():
                desc = str(row.get("Descricao", ""))[:32]
                est = float(row.get("Estoque_Atual", 0))
                linhas.append(f"  - {desc} (Saldo: {est:.0f} un)")

    if observacoes.strip():
        linhas.append("")
        linhas.append("*Observações do Consultor:*")
        linhas.append(observacoes.strip())

    linhas.append("")
    linhas.append("_Gerado automaticamente via MVP Gestão de Varejo_")
    return "\n".join(linhas)


def renderizar_aba_fechamento(loja_nome: str):
    st.subheader("📲 Etapa 5: Relatório WhatsApp & Fechamento de Ciclo")

    cliente_id = st.session_state.get("cliente_id")
    df_prod = st.session_state.get("df_produtos", pd.DataFrame())
    indicadores = st.session_state.get("indicadores_kardex", {})
    telefone_salvo = st.session_state.get("cliente_whatsapp", "")

    if not cliente_id:
        st.warning("Selecione ou cadastre uma loja na barra lateral antes de acessar o fechamento.")
        return

    if df_prod is None or df_prod.empty:
        st.info("Nenhum produto carregado para esta loja. Importe o estoque na Etapa 1 para gerar o relatório.")
        return

    col1, col2 = st.columns([1.2, 1])

    with col1:
        st.markdown("#### Configuração da Mensagem")
        telefone_input = st.text_input(
            "WhatsApp do Responsável (com DDD)",
            value=telefone_salvo,
            placeholder="Ex: 15999998888",
            key="whatsapp_destino_input",
        )
        observacoes = st.text_area(
            "Observações / Recomendações para o Lojista",
            placeholder="Ex: Priorizar reposição de bebidas e laticínios antes do fim de semana.",
            height=100,
            key="obs_fechamento_input",
        )

        texto_resumo = _gerar_resumo_whatsapp(
            loja_nome=loja_nome,
            df_prod=df_prod,
            indicadores=indicadores or {},
            observacoes=observacoes,
        )

        st.markdown("#### Pré-visualização da Mensagem")
        st.text_area(
            "Texto formatado para WhatsApp",
            value=texto_resumo,
            height=300,
            key="preview_msg_whatsapp",
        )

        tel_limpo = _limpar_telefone_whatsapp(telefone_input)
        texto_codificado = urllib.parse.quote(texto_resumo)
        if tel_limpo:
            url_wa = f"https://wa.me/{tel_limpo}?text={texto_codificado}"
        else:
            url_wa = f"https://wa.me/?text={texto_codificado}"

        st.link_button("📤 Abrir e Enviar no WhatsApp", url_wa, use_container_width=True, type="primary")

    with col2:
        st.markdown("#### Encerramento do Ciclo na Nuvem")
        st.info(
            "Ao encerrar o ciclo:\n"
            "1. O estoque atual passa a ser o novo **Estoque Inicial** do próximo ciclo.\n"
            "2. As saídas e dias disponíveis são acumulados no histórico de cada SKU.\n"
            "3. Os registros diários (`JSONB`) deste ciclo são limpos para manter o banco leve."
        )

        confirmar_encerramento = st.checkbox(
            "Confirmo que revisei os indicadores e desejo encerrar este ciclo.",
            key="chk_confirmar_encerramento",
        )

        if st.button(
            "🔒 Encerrar Ciclo e Iniciar Novo Período",
            disabled=not confirmar_encerramento,
            use_container_width=True,
        ):
            try:
                with st.spinner("Consolidando acumulados e limpando movimentações do ciclo..."):
                    df_atualizado = df_prod.copy()

                    if "Saidas_Periodo" in df_atualizado.columns:
                        saidas_acum = pd.to_numeric(
                            df_atualizado.get("Saidas_Acumuladas", 0), errors="coerce"
                        ).fillna(0.0)
                        saidas_per = pd.to_numeric(
                            df_atualizado["Saidas_Periodo"], errors="coerce"
                        ).fillna(0.0)
                        df_atualizado["Saidas_Acumuladas"] = saidas_acum + saidas_per
                        df_atualizado["Saidas_Periodo"] = 0.0

                    if "Dias_Disponiveis" in df_atualizado.columns:
                        dias_acum = pd.to_numeric(
                            df_atualizado.get("Dias_Disp_Acumulados", 0), errors="coerce"
                        ).fillna(0.0)
                        dias_per = pd.to_numeric(
                            df_atualizado["Dias_Disponiveis"], errors="coerce"
                        ).fillna(0.0)
                        df_atualizado["Dias_Disp_Acumulados"] = dias_acum + dias_per

                    if "Estoque_Atual" in df_atualizado.columns:
                        df_atualizado["Estoque_Inicial"] = pd.to_numeric(
                            df_atualizado["Estoque_Atual"], errors="coerce"
                        ).fillna(0.0)

                    if "Entradas_Periodo" in df_atualizado.columns:
                        df_atualizado["Entradas_Periodo"] = 0.0

                    registrar_fechamento_ciclo_db(
                        cliente_id=cliente_id,
                        resumo_indicadores=indicadores or {},
                        observacoes=observacoes,
                    )

                    encerrar_ciclo_e_resetar_movimentacoes_db(
                        cliente_id=cliente_id,
                        df_produtos_atualizado=df_atualizado,
                    )

                    st.session_state["df_produtos"] = df_atualizado
                    st.session_state["df_movs_detalhadas"] = pd.DataFrame()
                    st.session_state["indicadores_kardex"] = {}

                st.success("Ciclo encerrado com sucesso! O banco foi limpo e o novo ciclo já está pronto.")
                st.rerun()
            except Exception as e:
                st.error(f"Erro ao encerrar o ciclo na nuvem: {e}")

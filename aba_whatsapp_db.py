import urllib.parse
from datetime import datetime
import pandas as pd
import streamlit as st

from db_supabase import (
    encerrar_ciclo_e_resetar_movimentacoes_db,
    listar_clientes,
    registrar_fechamento_ciclo_db,
)


def _formatar_moeda(valor: float) -> str:
    try:
        v = float(valor or 0.0)
    except (TypeError, ValueError):
        v = 0.0
    return f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _resolver_cliente_ativo(loja_nome_param: str = "") -> tuple[str | None, str]:
    """
    Resolve o cliente ativo a partir de todas as possíveis chaves de sessão
    ou pelo nome da loja passado por MVP_Varejo.py, consultando o banco se preciso.
    """
    # 1. Tenta chaves diretas de ID na sessão
    for key in ["cliente_id", "cliente_id_ativo", "id_cliente", "selected_cliente_id"]:
        val = st.session_state.get(key)
        if val and str(val).strip():
            nome = (
                st.session_state.get("cliente_nome")
                or st.session_state.get("loja_nome")
                or loja_nome_param
                or "Loja Ativa"
            )
            return str(val).strip(), str(nome)

    # 2. Tenta dicionários de cliente na sessão
    for key in ["cliente_atual", "cliente_selecionado", "cliente", "unidade_ativa"]:
        obj = st.session_state.get(key)
        if isinstance(obj, dict) and obj.get("id"):
            nome = obj.get("nome_fantasia") or obj.get("nome") or loja_nome_param or "Loja Ativa"
            return str(obj["id"]).strip(), str(nome)

    # 3. Varre qualquer item do session_state que pareça um dict de cliente vindo do Supabase
    for k, obj in st.session_state.items():
        if isinstance(obj, dict) and "id" in obj and ("cnpj" in obj or "nome_fantasia" in obj or "telefone_whatsapp" in obj):
            nome = obj.get("nome_fantasia") or obj.get("nome") or loja_nome_param or "Loja Ativa"
            return str(obj["id"]).strip(), str(nome)

    # 4. Fallback: consulta listar_clientes() no Supabase e casa pelo loja_nome ou único cadastrado
    try:
        clientes = listar_clientes() or []
    except Exception:
        clientes = []

    if clientes:
        alvo = (loja_nome_param or "").strip().lower()
        if alvo:
            for c in clientes:
                nf = str(c.get("nome_fantasia") or c.get("nome") or "").strip().lower()
                cnpj = str(c.get("cnpj") or "").strip().lower()
                if nf and (nf == alvo or nf in alvo or alvo in nf):
                    return str(c["id"]), str(c.get("nome_fantasia") or c.get("nome") or loja_nome_param)
                if cnpj and cnpj in alvo:
                    return str(c["id"]), str(c.get("nome_fantasia") or c.get("nome") or loja_nome_param)

        # Se existe apenas 1 cliente cadastrado no banco e tem dados carregados na sessão, usa ele
        if len(clientes) == 1:
            c = clientes[0]
            return str(c["id"]), str(c.get("nome_fantasia") or c.get("nome") or loja_nome_param or "Loja Ativa")

    return None, loja_nome_param or ""


def renderizar_aba_fechamento(loja_nome: str = ""):
    st.subheader("📲 6. Fechamento de Ciclo, Resumo WhatsApp e Histórico")

    cliente_id, nome_loja_resolvido = _resolver_cliente_ativo(loja_nome)
    nome_exibicao = nome_loja_resolvido or loja_nome or "Loja Ativa"

    # Permite seleção manual direta na aba caso haja múltiplos clientes e nenhum tenha sido resolvido
    if not cliente_id:
        try:
            todos_clientes = listar_clientes() or []
        except Exception:
            todos_clientes = []

        if todos_clientes:
            st.info("Selecione abaixo a unidade para gerar o fechamento e o resumo de WhatsApp:")
            opcoes = {
                f"{c.get('nome_fantasia') or c.get('nome') or 'Unidade'} ({c.get('cnpj') or 'Sem CNPJ'})": c
                for c in todos_clientes
            }
            escolha = st.selectbox("Unidade para Fechamento:", list(opcoes.keys()), key="sel_cliente_aba6")
            cli_escolhido = opcoes[escolha]
            cliente_id = str(cli_escolhido["id"])
            nome_exibicao = str(cli_escolhido.get("nome_fantasia") or cli_escolhido.get("nome") or nome_exibicao)
            st.session_state["cliente_id_ativo"] = cliente_id
            st.session_state["cliente_atual"] = cli_escolhido
        else:
            st.warning("⚠️ Nenhuma loja cadastrada ou selecionada. Cadastre uma loja na Etapa 1 para continuar.")
            return

    df_prod = st.session_state.get("df_produtos", pd.DataFrame())
    df_movs = st.session_state.get("df_movs_detalhadas", pd.DataFrame())
    df_kardex = st.session_state.get("indicadores_kardex", pd.DataFrame())

    # Tenta localizar o DataFrame de indicadores calculado na Aba 4 sob qualquer nome usado no session_state
    if df_kardex is None or (isinstance(df_kardex, pd.DataFrame) and df_kardex.empty):
        for k in ["df_indicadores", "df_kardex", "resultado_indicadores", "df_resultado_kardex"]:
            cand = st.session_state.get(k)
            if isinstance(cand, pd.DataFrame) and not cand.empty:
                df_kardex = cand
                break

    st.caption(f"Unidade selecionada: **{nome_exibicao}** | ID: `{cliente_id}`")

    if (df_prod is None or df_prod.empty) and (df_kardex is None or df_kardex.empty):
        st.info("ℹ️ Carregue os produtos ou importe os XMLs nas etapas anteriores para visualizar o resumo do ciclo.")
        return

    # Consolida métricas para o resumo executivo
    base_df = df_kardex if (isinstance(df_kardex, pd.DataFrame) and not df_kardex.empty) else df_prod

    total_skus = len(base_df)
    qtd_ruptura = 0
    qtd_alerta = 0
    valor_compra_sugerida = 0.0
    itens_criticos = []

    col_status = next((c for c in ["Status", "Status_Estoque", "Situacao"] if c in base_df.columns), None)
    col_desc = next((c for c in ["Descricao", "Produto", "Nome"] if c in base_df.columns), None)
    col_sug = next((c for c in ["Sugestao_Compra", "Sugestao_Compra_UN", "Qtd_Comprar"] if c in base_df.columns), None)
    col_custo = next((c for c in ["Custo_Unitario", "Custo", "Preco_Custo"] if c in base_df.columns), None)
    col_est = next((c for c in ["Estoque_Atual", "Saldo_Atual", "Estoque_Final"] if c in base_df.columns), None)

    if col_status:
        s_upper = base_df[col_status].astype(str).str.upper()
        qtd_ruptura = int(s_upper.str.contains("RUPTURA|ZERADO|CRÍTICO|CRITICO").sum())
        qtd_alerta = int(s_upper.str.contains("ATENÇÃO|ATENCAO|BAIXO|ALERTA|REPOR").sum())

    if col_sug and col_custo:
        sug_num = pd.to_numeric(base_df[col_sug], errors="coerce").fillna(0.0)
        custo_num = pd.to_numeric(base_df[col_custo], errors="coerce").fillna(0.0)
        valor_compra_sugerida = float((sug_num * custo_num).sum())

    if col_desc:
        df_crit = base_df.copy()
        if col_status:
            mask = df_crit[col_status].astype(str).str.upper().str.contains("RUPTURA|ZERADO|CRÍTICO|CRITICO|ATENÇÃO|ATENCAO|BAIXO|ALERTA|REPOR")
            df_crit = df_crit[mask]
        for _, row in df_crit.head(10).iterrows():
            desc = str(row.get(col_desc, "")).strip()
            est_val = row.get(col_est, 0) if col_est else ""
            sug_val = row.get(col_sug, 0) if col_sug else ""
            linha = f"• {desc}"
            if col_est:
                linha += f" (Est: {int(float(est_val or 0))}"
                if col_sug and float(sug_val or 0) > 0:
                    linha += f" | Comprar: {int(float(sug_val))}"
                linha += ")"
            itens_criticos.append(linha)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("SKUs Analisados", f"{total_skus}")
    c2.metric("Em Ruptura / Crítico", f"{qtd_ruptura}")
    c3.metric("Em Atenção / Repor", f"{qtd_alerta}")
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

    # Busca telefone do cliente se disponível
    telefone_wpp = ""
    cli_obj = st.session_state.get("cliente_atual")
    if isinstance(cli_obj, dict):
        telefone_wpp = "".join(ch for ch in str(cli_obj.get("telefone_whatsapp") or cli_obj.get("telefone") or "") if ch.isdigit())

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
                resumo_json = {
                    "data_fechamento": datetime.now().isoformat(),
                    "loja": nome_exibicao,
                    "total_skus": total_skus,
                    "qtd_ruptura": qtd_ruptura,
                    "qtd_alerta": qtd_alerta,
                    "valor_compra_sugerida": valor_compra_sugerida,
                }
                try:
                    registrar_fechamento_ciclo_db(cliente_id, resumo_json)
                except Exception:
                    pass

                encerrar_ciclo_e_resetar_movimentacoes_db(
                    cliente_id=cliente_id,
                    df_produtos_atualizado=df_prod if isinstance(df_prod, pd.DataFrame) else pd.DataFrame(),
                )

                # Limpa movimentações detalhadas da memória para iniciar novo ciclo limpo
                st.session_state["df_movs_detalhadas"] = pd.DataFrame()
                st.session_state["indicadores_kardex"] = pd.DataFrame()
                st.success("✅ Ciclo encerrado com sucesso! Os saldos foram atualizados e os registros diários em JSONB foram limpos.")
            except Exception as e:
                st.error(f"❌ Erro ao encerrar ciclo: {e}")

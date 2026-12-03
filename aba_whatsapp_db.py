import hashlib
import inspect
import urllib.parse
from datetime import datetime
import pandas as pd
import streamlit as st

from aba_indicadores import calcular_indicadores_estoque
from db_supabase import (
    carregar_movimentacoes_cliente,
    carregar_produtos_cliente,
    encerrar_ciclo_e_resetar_movimentacoes_db,
    get_conn,
    listar_clientes,
)

try:
    from db_supabase import contar_movimentacoes_abertas_db
except ImportError:
    contar_movimentacoes_abertas_db = None


def _contar_dias_abertos_seguro(cliente_id: str) -> int | None:
    if callable(contar_movimentacoes_abertas_db):
        try:
            return int(contar_movimentacoes_abertas_db(cliente_id))
        except Exception:
            pass
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(DISTINCT data_movimento)
                FROM public.movimentacoes_diarias
                WHERE cliente_id::text = %s
                  AND COALESCE(ciclo_fechado, FALSE) = FALSE
                """,
                (str(cliente_id),),
            )
            row = cur.fetchone()
            return int(row[0] or 0) if row else 0
    except Exception:
        return None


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


def _gerar_chave_unica_ciclo(cliente_id: str, df_movs: pd.DataFrame, base_df: pd.DataFrame) -> str:
    """Gera uma chave determinística e única para o lote de movimentações abertas do ciclo."""
    dt_min = "SEM_DATA"
    dt_max = "SEM_DATA"
    qtd_movs = 0
    assinatura_raw = f"{cliente_id}|"

    if isinstance(df_movs, pd.DataFrame) and not df_movs.empty:
        qtd_movs = len(df_movs)
        if "Data_Emissao" in df_movs.columns:
            datas = pd.to_datetime(df_movs["Data_Emissao"], errors="coerce").dropna()
            if not datas.empty:
                dt_min = datas.min().strftime("%Y%m%d")
                dt_max = datas.max().strftime("%Y%m%d")

        cols_hash = [c for c in ["SKU", "Data_Emissao", "Tipo", "Quantidade", "Numero_NF"] if c in df_movs.columns]
        if cols_hash:
            amostra = df_movs[cols_hash].astype(str).sort_values(by=cols_hash).to_csv(index=False)
            assinatura_raw += amostra
    else:
        qtd_movs = len(base_df) if isinstance(base_df, pd.DataFrame) else 0
        assinatura_raw += f"VAZIO_{qtd_movs}"

    digest = hashlib.sha256(assinatura_raw.encode("utf-8")).hexdigest()[:10].upper()
    return f"CICLO_{cliente_id}_{dt_min}_{dt_max}_{qtd_movs}_{digest}"


def _carregar_historico_ciclos_supabase(cliente_id: str) -> pd.DataFrame:
    """Busca o histórico de ciclos encerrados do cliente diretamente no Supabase."""
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'fechamentos_ciclo'
                """
            )
            cols_existentes = {r[0] for r in cur.fetchall()}
            if not cols_existentes:
                return pd.DataFrame()

            col_data = "created_at" if "created_at" in cols_existentes else (
                "data_fechamento" if "data_fechamento" in cols_existentes else None
            )
            sel_cols = ["id"]
            if col_data:
                sel_cols.append(col_data)
            if "chave_unica_ciclo" in cols_existentes:
                sel_cols.append("chave_unica_ciclo")
            if "resumo_kpi" in cols_existentes:
                sel_cols.append("resumo_kpi")

            order_clause = f"{col_data} DESC" if col_data else "id DESC"
            query = f"""
                SELECT {", ".join(sel_cols)}
                FROM public.fechamentos_ciclo
                WHERE cliente_id::text = %s
                ORDER BY {order_clause}
                LIMIT 30
            """
            cur.execute(query, (str(cliente_id),))
            rows = cur.fetchall()

        if not rows:
            return pd.DataFrame()

        registros = []
        for r in rows:
            item = dict(zip(sel_cols, r))
            kpi = item.get("resumo_kpi") or {}
            if isinstance(kpi, str):
                import json
                try:
                    kpi = json.loads(kpi)
                except Exception:
                    kpi = {}

            dt_val = item.get(col_data) if col_data else None
            if hasattr(dt_val, "strftime"):
                dt_fmt = dt_val.strftime("%d/%m/%Y %H:%M")
            else:
                dt_fmt = str(dt_val or "-")

            chave_exib = item.get("chave_unica_ciclo") or kpi.get("chave_unica_ciclo") or "-"
            registros.append({
                "ID": item.get("id"),
                "Data Encerramento": dt_fmt,
                "Chave Única do Ciclo": chave_exib,
                "Dias": kpi.get("dias_periodo", "-"),
                "Faturamento": _formatar_moeda(kpi.get("faturamento_total", 0)),
                "Rupturas": kpi.get("qtd_ruptura", 0),
                "Perda Ruptura": _formatar_moeda(kpi.get("perda_ruptura_total", 0)),
            })

        return pd.DataFrame(registros)
    except Exception:
        return pd.DataFrame()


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

    # Encerramento de Ciclo e Limpeza do JSONB no Supabase com Chave Única e Trava de Duplicidade
    st.markdown("### 🔒 Encerramento de Ciclo (Virada de Saldo & Limpeza JSONB)")
    st.info(
        "Ao encerrar o ciclo, os saldos finais e acumulados de vendas/dias disponíveis são gravados na tabela "
        "**produtos** e os registros diários em **JSONB** (`movimentacoes_diarias`) deste ciclo são marcados como fechados e limpos do banco."
    )

    df_movs_sessao = st.session_state.get("df_movs_detalhadas", pd.DataFrame())
    chave_unica_ciclo = _gerar_chave_unica_ciclo(cliente_id, df_movs_sessao, base_df)

    # Verifica diretamente no banco quantas movimentações diárias estão abertas (ciclo_fechado = FALSE)
    dias_db = _contar_dias_abertos_seguro(cliente_id)
    if dias_db is not None:
        dias_abertos_db = dias_db
    else:
        dias_abertos_db = len(df_movs_sessao) if isinstance(df_movs_sessao, pd.DataFrame) else 0

    if "ciclos_encerrados_sessao" not in st.session_state:
        st.session_state["ciclos_encerrados_sessao"] = set()
    if "ciclo_em_processamento" not in st.session_state:
        st.session_state["ciclo_em_processamento"] = False

    ja_encerrado_sessao = chave_unica_ciclo in st.session_state["ciclos_encerrados_sessao"]
    sem_movimentacao_aberta = dias_abertos_db <= 0
    bloqueado_encerramento = (
        ja_encerrado_sessao
        or sem_movimentacao_aberta
        or st.session_state["ciclo_em_processamento"]
    )

    st.caption(f"Chave Única do Ciclo Atual: `{chave_unica_ciclo}` | Dias abertos no banco: **{dias_abertos_db}**")

    if bloqueado_encerramento:
        st.warning("🔒 **Ciclo já encerrado ou sem movimentações diárias pendentes.** Importe novos XMLs de entrada/saída para habilitar um novo fechamento.")

    confirmar = st.checkbox(
        f"Confirmo que desejo encerrar o ciclo atual da unidade **{nome_exibicao}** e limpar as movimentações diárias consolidadas.",
        key=f"chk_encerrar_{cliente_id}_{chave_unica_ciclo}",
        disabled=bloqueado_encerramento,
    )

    label_botao = (
        "🔒 Ciclo Encerrado (Sem Movimentação Pendente)"
        if bloqueado_encerramento
        else "🔒 Encerrar Ciclo na Nuvem"
    )

    if st.button(
        label_botao,
        type="secondary",
        disabled=(not confirmar) or bloqueado_encerramento,
        key=f"btn_encerrar_{cliente_id}_{chave_unica_ciclo}",
    ):
        st.session_state["ciclo_em_processamento"] = True
        st.session_state["ciclos_encerrados_sessao"].add(chave_unica_ciclo)

        with st.spinner("Gravando saldos finais e limpando movimentações diárias no Supabase..."):
            try:
                resumo_kpi = {
                    "chave_unica_ciclo": chave_unica_ciclo,
                    "dias_periodo": dias_periodo,
                    "faturamento_total": faturamento_total,
                    "valor_estoque_total": valor_estoque_total,
                    "qtd_ruptura": qtd_ruptura,
                    "perda_ruptura_total": perda_ruptura_total,
                }

                sig = inspect.signature(encerrar_ciclo_e_resetar_movimentacoes_db)
                kwargs_chamada = {
                    "cliente_id": cliente_id,
                    "df_ind": base_df,
                    "resumo_kpi": resumo_kpi,
                }
                if "chave_unica_ciclo" in sig.parameters:
                    kwargs_chamada["chave_unica_ciclo"] = chave_unica_ciclo

                resultado_db = encerrar_ciclo_e_resetar_movimentacoes_db(**kwargs_chamada)
                gravou_novo = True if resultado_db is None else bool(resultado_db)

                df_prod_novo = carregar_produtos_cliente(cliente_id)
                st.session_state["df_xml_consolidado"] = df_prod_novo
                st.session_state["df_movs_detalhadas"] = pd.DataFrame()
                if "df_indicadores_calculados" in st.session_state:
                    del st.session_state["df_indicadores_calculados"]

                # Sinaliza para o MVP_Varejo_revisado.py recarregar a sessão nas demais abas sem precisar de F5
                st.session_state["ciclo_encerrado_flag"] = True
                st.session_state["ciclo_em_processamento"] = False

                if gravou_novo:
                    st.success("✅ Ciclo encerrado com sucesso! Os saldos viraram para o próximo ciclo e os registros diários em JSONB foram limpos.")
                else:
                    st.info("ℹ️ Este ciclo já havia sido encerrado anteriormente no banco (duplicidade evitada).")
                st.rerun()
            except Exception as e:
                st.session_state["ciclo_em_processamento"] = False
                st.session_state["ciclos_encerrados_sessao"].discard(chave_unica_ciclo)
                st.error(f"❌ Erro ao encerrar ciclo: {e}")

    st.divider()

    # Histórico de Ciclos Encerrados (Supabase)
    st.markdown("### 📜 Histórico de Ciclos Encerrados")
    df_hist_ciclos = _carregar_historico_ciclos_supabase(cliente_id)
    if df_hist_ciclos.empty:
        st.caption("Nenhum fechamento de ciclo registrado no histórico desta unidade até o momento.")
    else:
        st.dataframe(df_hist_ciclos, use_container_width=True, hide_index=True)

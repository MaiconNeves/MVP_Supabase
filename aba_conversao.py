from datetime import datetime
import unicodedata
import numpy as np
import pandas as pd
import streamlit as st
from db_supabase import (
    atualizar_fatores_conversao_db,
    salvar_produtos_upsert,
)


def _norm_txt(val) -> str:
    if pd.isna(val):
        return ""
    s = unicodedata.normalize("NFKD", str(val).strip())
    return "".join(c for c in s if not unicodedata.combining(c)).upper()


def _detectar_suspeitos_conversao(df_consolidado: pd.DataFrame, df_movs: pd.DataFrame) -> pd.DataFrame:
    df = df_consolidado.copy()
    df["SKU"] = df["SKU"].astype(str).str.strip()

    if "Fator_Conversao" not in df.columns:
        df["Fator_Conversao"] = 1.0
    else:
        df["Fator_Conversao"] = pd.to_numeric(df["Fator_Conversao"], errors="coerce").fillna(1.0)
        df.loc[df["Fator_Conversao"] <= 0, "Fator_Conversao"] = 1.0

    mapa_un_entrada = {}
    mapa_custo_entrada = {}
    mapa_preco_saida = {}

    if df_movs is not None and not df_movs.empty and "Tipo" in df_movs.columns:
        movs_tmp = df_movs.copy()
        movs_tmp["SKU"] = movs_tmp["SKU"].astype(str).str.strip()
        tipo_norm = movs_tmp["Tipo"].apply(_norm_txt)

        entradas = movs_tmp[tipo_norm == "ENTRADA"].copy()
        col_un = next((c for c in ["Unidade", "uCom", "UN"] if c in entradas.columns), None)
        if col_un and not entradas.empty:
            mapa_un_entrada = (
                entradas.groupby("SKU")[col_un]
                .agg(lambda s: s.dropna().astype(str).str.strip().str.upper().iloc[0] if not s.dropna().empty else "UN")
                .to_dict()
            )

        col_val_ent = next((c for c in ["Valor_Unitario", "Custo_Unitario", "vUnCom"] if c in entradas.columns), None)
        if col_val_ent and not entradas.empty:
            entradas["_val_tmp"] = pd.to_numeric(entradas[col_val_ent], errors="coerce").fillna(0.0)
            if "Fator_Aplicado" in entradas.columns:
                fat_tmp = pd.to_numeric(entradas["Fator_Aplicado"], errors="coerce").fillna(1.0)
                fat_tmp = np.where(fat_tmp <= 0, 1.0, fat_tmp)
                entradas["_val_tmp"] = entradas["_val_tmp"] * fat_tmp
            ent_valid = entradas[entradas["_val_tmp"] > 0]
            if not ent_valid.empty:
                mapa_custo_entrada = ent_valid.groupby("SKU")["_val_tmp"].mean().to_dict()

        saidas = movs_tmp[tipo_norm == "SAIDA"].copy()
        col_val_sai = next((c for c in ["Valor_Unitario", "Preco_Venda", "vUnCom"] if c in saidas.columns), None)
        if col_val_sai and not saidas.empty:
            saidas["_val_tmp"] = pd.to_numeric(saidas[col_val_sai], errors="coerce").fillna(0.0)
            sai_valid = saidas[saidas["_val_tmp"] > 0]
            if not sai_valid.empty:
                mapa_preco_saida = sai_valid.groupby("SKU")["_val_tmp"].mean().to_dict()

    df["Unidade_Entrada_XML"] = df["SKU"].map(mapa_un_entrada).fillna("-")

    col_custo = next((c for c in ["Custo_Unitario", "Valor_Unit_Entrada", "Custo_Medio"] if c in df.columns), None)
    col_preco = next((c for c in ["Preco_Venda", "Valor_Unit_Saida", "Preco_Medio"] if c in df.columns), None)

    custo_df = pd.to_numeric(df[col_custo], errors="coerce").fillna(0.0) if col_custo else pd.Series(0.0, index=df.index)
    preco_df = pd.to_numeric(df[col_preco], errors="coerce").fillna(0.0) if col_preco else pd.Series(0.0, index=df.index)

    # _extrair_base_bruta já garante que custo_df esteja no valor bruto da nota (sem dupla multiplicação)
    custo_mov = df["SKU"].map(mapa_custo_entrada).fillna(0.0)
    preco_mov = df["SKU"].map(mapa_preco_saida).fillna(0.0)

    custo_val = np.where(custo_mov > 0, custo_mov, custo_df)
    preco_val = np.where(preco_mov > 0, preco_mov, preco_df)

    custo_val = pd.Series(custo_val, index=df.index, dtype=float)
    preco_val = pd.Series(preco_val, index=df.index, dtype=float)

    unidades_embalagem = {"CX", "CXA", "FD", "FARDO", "PCT", "PACOTE", "DP", "DISPLAY", "DZ", "SC", "SACO"}
    alerta_un = df["Unidade_Entrada_XML"].isin(unidades_embalagem)
    alerta_preco = (custo_val > 0) & (preco_val > 0) & (custo_val > (preco_val * 1.5))

    df["Alerta_Conversao"] = np.where(
        df["Fator_Conversao"] > 1.0,
        "✅ Ajustado",
        np.where(alerta_un | alerta_preco, "⚠️ Revisar (Possível Caixa/Fardo)", "🟢 OK"),
    )

    fator_calculado = np.where(
        (custo_val > 0) & (preco_val > 0) & (custo_val > (preco_val * 1.5)),
        np.maximum(1.0, np.round(custo_val / np.where(preco_val > 0, preco_val, 1.0))),
        1.0,
    )

    fator_sugerido = np.where(
        df["Fator_Conversao"] > 1.0,
        df["Fator_Conversao"],
        fator_calculado,
    )
    df["Fator_Sugerido"] = fator_sugerido.astype(float)
    df["_Custo_Base"] = custo_val
    df["_Preco_Base"] = preco_val

    return df


def _extrair_base_bruta(df_consolidado: pd.DataFrame) -> pd.DataFrame:
    """Garante que a base de cálculo esteja sempre com quantidades e custos originais (sem fator aplicado)."""
    base = df_consolidado.copy()
    base["SKU"] = base["SKU"].astype(str).str.strip()
    if "Fator_Conversao" in base.columns:
        fator_antigo = pd.to_numeric(base["Fator_Conversao"], errors="coerce").fillna(1.0)
        fator_antigo = np.where(fator_antigo <= 0, 1.0, fator_antigo)
        if (fator_antigo > 1.0).any():
            for col_ent in ["Total_Entradas", "Entradas"]:
                if col_ent in base.columns:
                    base[col_ent] = pd.to_numeric(base[col_ent], errors="coerce").fillna(0.0) / fator_antigo
            for col_custo in ["Custo_Unitario", "Valor_Unit_Entrada", "Custo_Medio"]:
                if col_custo in base.columns:
                    base[col_custo] = pd.to_numeric(base[col_custo], errors="coerce").fillna(0.0) * fator_antigo
            base["Fator_Conversao"] = 1.0
    return base


def aplicar_fator_conversao(
    df_consolidado: pd.DataFrame,
    df_movs: pd.DataFrame,
    mapa_fatores: dict[str, float],
) -> tuple[pd.DataFrame, pd.DataFrame]:
    base_c = _extrair_base_bruta(df_consolidado)
    base_m = df_movs.copy() if df_movs is not None else pd.DataFrame()

    base_c["Fator_Conversao"] = base_c["SKU"].map(mapa_fatores).fillna(1.0)
    base_c.loc[base_c["Fator_Conversao"] <= 0, "Fator_Conversao"] = 1.0

    if not base_m.empty and "SKU" in base_m.columns and "Tipo" in base_m.columns:
        base_m["SKU"] = base_m["SKU"].astype(str).str.strip()
        fator_series = base_m["SKU"].map(mapa_fatores).fillna(1.0)
        fator_series = np.where(fator_series <= 0, 1.0, fator_series)
        mask_entrada = base_m["Tipo"].apply(_norm_txt) == "ENTRADA"

        # Restaura valores brutos nas movimentações antes de aplicar o novo fator
        fator_previo = pd.to_numeric(base_m.get("Fator_Aplicado", 1.0), errors="coerce").fillna(1.0)
        fator_previo = np.where(fator_previo <= 0, 1.0, fator_previo)

        if "Quantidade_Original_XML" not in base_m.columns and "Quantidade" in base_m.columns:
            base_m["Quantidade_Original_XML"] = (
                pd.to_numeric(base_m["Quantidade"], errors="coerce").fillna(0.0) / fator_previo
            )

        if "Quantidade" in base_m.columns:
            base_m.loc[mask_entrada, "Quantidade"] = (
                pd.to_numeric(base_m.loc[mask_entrada, "Quantidade_Original_XML"], errors="coerce").fillna(0.0)
                * fator_series[mask_entrada]
            )
        for col_u in ["Valor_Unitario", "Custo_Unitario"]:
            if col_u in base_m.columns:
                val_bruto = pd.to_numeric(base_m.loc[mask_entrada, col_u], errors="coerce").fillna(0.0) * fator_previo[mask_entrada]
                base_m.loc[mask_entrada, col_u] = val_bruto / fator_series[mask_entrada]

        base_m.loc[mask_entrada, "Fator_Aplicado"] = fator_series[mask_entrada]

    for col_ent in ["Total_Entradas", "Entradas"]:
        if col_ent in base_c.columns:
            base_c[col_ent] = pd.to_numeric(base_c[col_ent], errors="coerce").fillna(0.0) * base_c["Fator_Conversao"]

    for col_custo in ["Custo_Unitario", "Valor_Unit_Entrada", "Custo_Medio"]:
        if col_custo in base_c.columns:
            base_c[col_custo] = pd.to_numeric(base_c[col_custo], errors="coerce").fillna(0.0) / base_c["Fator_Conversao"]

    col_ini = next((c for c in ["Qtd Inicial", "Saldo_Inicial"] if c in base_c.columns), None)
    col_ent = next((c for c in ["Total_Entradas", "Entradas"] if c in base_c.columns), None)
    col_sai = next((c for c in ["Total_Saidas", "Saidas"] if c in base_c.columns), None)
    if col_ini and col_ent and col_sai and "Saldo_Calculado" in base_c.columns:
        base_c["Saldo_Calculado"] = (
            pd.to_numeric(base_c[col_ini], errors="coerce").fillna(0.0)
            + pd.to_numeric(base_c[col_ent], errors="coerce").fillna(0.0)
            - pd.to_numeric(base_c[col_sai], errors="coerce").fillna(0.0)
        )

    return base_c, base_m


def _persistir_conversao_nuvem(mapa_fatores: dict[str, float], novo_consolidado: pd.DataFrame, novas_movs: pd.DataFrame) -> bool:
    cliente_id = st.session_state.get("cliente_id_ativo")
    if not cliente_id:
        st.error("Erro: Nenhum cliente ativo identificado na sessão ('cliente_id_ativo'). Os dados não foram enviados ao Supabase.")
        return False
    # Garante que os produtos existam na tabela public.produtos antes de atualizar fatores e movimentações
    salvar_produtos_upsert(cliente_id, novo_consolidado)
    atualizar_fatores_conversao_db(cliente_id, mapa_fatores)
    return True


def renderizar_aba_conversao():
    st.header("🔄 De-Para e Fator de Conversão (Caixa → Unidade)")
    st.caption(
        "Ajuste produtos que entram na nota do fornecedor em Caixa/Fardo/Pacote (ex: 1 CX) "
        "e saem no caixa em Unidade (ex: 12 UN). Os fatores ficam salvos no Supabase para os próximos meses."
    )

    if (
        "df_xml_consolidado" not in st.session_state
        or st.session_state["df_xml_consolidado"] is None
        or st.session_state["df_xml_consolidado"].empty
    ):
        st.info("Nenhum dado consolidado encontrado. Processe os arquivos XML na Etapa 2 primeiro.")
        return

    if "editor_conversao_ver" not in st.session_state:
        st.session_state["editor_conversao_ver"] = 0

    df_consolidado = st.session_state["df_xml_consolidado"]
    df_movs = st.session_state.get("df_movs_detalhadas", pd.DataFrame())
    cliente_id = st.session_state.get("cliente_id_ativo", "default")

    # Sincroniza fatores confirmados na sessão para evitar reset em caso de rerun
    chave_fat_confirmados = f"fatores_confirmados_{cliente_id}"
    fatores_confirmados = st.session_state.get(chave_fat_confirmados, {})

    # Sempre reconstrói a base bruta (sem dividir custo) para calcular sugestões reais
    base_analise = _extrair_base_bruta(df_consolidado)

    mapa_atual = {}
    if "Fator_Conversao" in df_consolidado.columns:
        mapa_atual = {
            str(s).strip(): float(f)
            for s, f in zip(df_consolidado["SKU"], pd.to_numeric(df_consolidado["Fator_Conversao"], errors="coerce").fillna(1.0))
            if float(f) > 1.0
        }
    mapa_atual.update({k: v for k, v in fatores_confirmados.items() if float(v) > 1.0})

    base_analise["Fator_Conversao"] = base_analise["SKU"].map(mapa_atual).fillna(1.0)

    df_analise = _detectar_suspeitos_conversao(base_analise, df_movs)

    chave_sug = f"sugestoes_travadas_{cliente_id}"
    if chave_sug not in st.session_state:
        st.session_state[chave_sug] = dict(zip(df_analise["SKU"], df_analise["Fator_Sugerido"]))
    else:
        for sku_item, sug_item in zip(df_analise["SKU"], df_analise["Fator_Sugerido"]):
            if sug_item > 1.0:
                st.session_state[chave_sug][sku_item] = sug_item

    df_analise["Fator_Sugerido"] = (
        df_analise["SKU"]
        .map(st.session_state[chave_sug])
        .fillna(df_analise["Fator_Sugerido"])
        .astype(float)
    )
    df_analise["Fator_Sugerido"] = np.maximum(df_analise["Fator_Sugerido"], df_analise["Fator_Conversao"])

    qtd_suspeitos = int((df_analise["Alerta_Conversao"].str.startswith("⚠️")).sum())
    qtd_ajustados = int((df_analise["Fator_Conversao"] > 1.0).sum())

    m1, m2, m3 = st.columns(3)
    m1.metric("Total de SKUs", len(df_analise))
    m2.metric("Suspeitos de Caixa/Fardo", qtd_suspeitos, delta="Custo > Preço ou Unid. CX/FD", delta_color="inverse" if qtd_suspeitos > 0 else "off")
    m3.metric("SKUs com Fator Aplicado", qtd_ajustados)

    with st.expander("📥 Importar ou Baixar Tabela De-Para (.CSV)", expanded=False):
        c_up, c_down = st.columns(2)
        arquivo_depara = c_up.file_uploader("Subir tabela De-Para salva anteriormente (.CSV)", type=["csv"], key="up_depara")
        if arquivo_depara is not None:
            try:
                df_imp = pd.read_csv(arquivo_depara, sep=None, engine="python")
                if {"SKU", "Fator_Conversao"}.issubset(df_imp.columns):
                    mapa_imp = dict(
                        zip(
                            df_imp["SKU"].astype(str).str.strip(),
                            pd.to_numeric(df_imp["Fator_Conversao"], errors="coerce").fillna(1.0),
                        )
                    )
                    df_analise["Fator_Conversao"] = df_analise["SKU"].map(mapa_imp).fillna(df_analise["Fator_Conversao"])
                    st.success("Tabela De-Para carregada! Clique em 'Aplicar Fatores' abaixo para salvar na nuvem.")
                else:
                    st.error("O CSV precisa ter as colunas 'SKU' e 'Fator_Conversao'.")
            except Exception as e:
                st.error(f"Erro ao ler CSV: {e}")

        cols_export = [c for c in ["SKU", "Descrição", "Categoria", "Unidade_Entrada_XML", "Fator_Conversao"] if c in df_analise.columns]
        csv_depara = df_analise[cols_export].to_csv(index=False, sep=";").encode("utf-8-sig")
        c_down.download_button(
            label="📤 Baixar Tabela De-Para Atual (.CSV)",
            data=csv_depara,
            file_name=f"tabela_depara_conversao_{datetime.now().strftime('%Y-%m-%d')}.csv",
            mime="text/csv",
            use_container_width=True,
        )

    f1, f2 = st.columns(2)
    busca = f1.text_input("Buscar por SKU ou Descrição:", placeholder="Ex: Cerveja, Leite, 789...")
    filtro_tipo = f2.selectbox(
        "Filtrar visualização:",
        options=["Todos os SKUs", "⚠️ Apenas Suspeitos (Revisar)", "✅ Apenas Já Ajustados (Fator > 1)"],
    )

    df_view = df_analise.copy()
    if busca.strip():
        termo = busca.strip().lower()
        mask_sku = df_view["SKU"].str.lower().str.contains(termo, na=False)
        mask_desc = df_view["Descrição"].astype(str).str.lower().str.contains(termo, na=False) if "Descrição" in df_view.columns else False
        df_view = df_view[mask_sku | mask_desc]

    if filtro_tipo.startswith("⚠️"):
        df_view = df_view[df_view["Alerta_Conversao"].str.startswith("⚠️")]
    elif filtro_tipo.startswith("✅"):
        df_view = df_view[df_view["Fator_Conversao"] > 1.0]

    df_view = df_view.sort_values(by=["Alerta_Conversao", "SKU"], ascending=[True, True]).reset_index(drop=True)

    df_view["Custo_Unit_Ajustado"] = np.where(
        df_view["_Custo_Base"] > 0,
        (df_view["_Custo_Base"] / df_view["Fator_Conversao"]).round(2),
        0.0,
    )

    cols_editor = [
        "Alerta_Conversao",
        "SKU",
        "Descrição",
        "Unidade_Entrada_XML",
        "_Custo_Base",
        "_Preco_Base",
        "Fator_Sugerido",
        "Fator_Conversao",
        "Custo_Unit_Ajustado",
    ]
    cols_editor = [c for c in cols_editor if c in df_view.columns]

    editor_key = f"editor_fator_conversao_v{st.session_state['editor_conversao_ver']}"

    df_editado = st.data_editor(
        df_view[cols_editor],
        column_config={
            "Alerta_Conversao": st.column_config.TextColumn("Diagnóstico", disabled=True),
            "SKU": st.column_config.TextColumn("SKU", disabled=True),
            "Descrição": st.column_config.TextColumn("Produto", disabled=True, width="large"),
            "Unidade_Entrada_XML": st.column_config.TextColumn("Un. XML", disabled=True, width="small"),
            "_Custo_Base": st.column_config.NumberColumn("Custo Nota (R$)", format="R$ %.2f", disabled=True),
            "_Preco_Base": st.column_config.NumberColumn("Preço Venda (R$)", format="R$ %.2f", disabled=True),
            "Fator_Sugerido": st.column_config.NumberColumn("Sugestão", format="%.0f", disabled=True, width="small"),
            "Fator_Conversao": st.column_config.NumberColumn(
                "Fator (Qtd por Embalagem)",
                min_value=1.0,
                max_value=10000.0,
                step=1.0,
                format="%.2f",
            ),
            "Custo_Unit_Ajustado": st.column_config.NumberColumn("Custo Unit. Real (R$)", format="R$ %.2f", disabled=True),
        },
        use_container_width=True,
        hide_index=True,
        key=editor_key,
    )

    col_btn1, col_btn2 = st.columns(2)
    if col_btn1.button("✅ Aplicar Fatores e Salvar no Supabase", type="primary", use_container_width=True):
        mapa_final = dict(zip(df_analise["SKU"], df_analise["Fator_Conversao"]))
        for row in df_editado.itertuples(index=False):
            mapa_final[str(row.SKU).strip()] = float(row.Fator_Conversao)

        st.session_state[chave_fat_confirmados] = {k: v for k, v in mapa_final.items() if float(v) > 1.0}

        novo_consolidado, novas_movs = aplicar_fator_conversao(df_consolidado, df_movs, mapa_final)
        st.session_state["df_xml_consolidado"] = novo_consolidado
        if not novas_movs.empty:
            st.session_state["df_movs_detalhadas"] = novas_movs

        salvou = _persistir_conversao_nuvem(mapa_final, novo_consolidado, novas_movs)
        st.session_state["editor_conversao_ver"] += 1
        if salvou:
            st.success("Fatores salvos no Supabase! Saldos e custos unitários recalculados.")
            st.rerun()

    if col_btn2.button("✨ Aceitar Todas as Sugestões Automáticas", use_container_width=True):
        mapa_sugestoes = {}
        for row in df_analise.itertuples(index=False):
            sku = str(row.SKU).strip()
            atual = float(row.Fator_Conversao)
            sugerido = float(row.Fator_Sugerido)
            mapa_sugestoes[sku] = sugerido if sugerido > 1.0 else atual

        qtd_alterados = sum(1 for v in mapa_sugestoes.values() if v > 1.0)
        if qtd_alterados == 0:
            st.warning(
                "Nenhuma sugestão maior que 1 foi encontrada. "
                "Verifique se 'Custo Nota (R$)' e 'Preço Venda (R$)' estão preenchidos corretamente."
            )
        else:
            st.session_state[chave_fat_confirmados] = {k: v for k, v in mapa_sugestoes.items() if float(v) > 1.0}

            novo_consolidado, novas_movs = aplicar_fator_conversao(df_consolidado, df_movs, mapa_sugestoes)
            st.session_state["df_xml_consolidado"] = novo_consolidado
            if not novas_movs.empty:
                st.session_state["df_movs_detalhadas"] = novas_movs

            salvou = _persistir_conversao_nuvem(mapa_sugestoes, novo_consolidado, novas_movs)
            st.session_state["editor_conversao_ver"] += 1
            if salvou:
                st.success(f"{qtd_alterados} sugestões aplicadas e salvas no Supabase!")
                st.rerun()

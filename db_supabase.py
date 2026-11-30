import os
import json
from datetime import datetime, date
import pandas as pd
import streamlit as st
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def _get_db_url() -> str:
    try:
        if "DATABASE_URL" in st.secrets:
            return st.secrets["DATABASE_URL"]
        if "supabase" in st.secrets and "db_url" in st.secrets["supabase"]:
            return st.secrets["supabase"]["db_url"]
    except Exception:
        pass
    env_url = os.getenv("DATABASE_URL")
    if env_url:
        return env_url
    raise RuntimeError(
        "URL de conexao com o banco nao encontrada. "
        "Configure DATABASE_URL nos Secrets do Streamlit ou variaveis de ambiente."
    )


def get_connection():
    db_url = _get_db_url()
    return psycopg.connect(db_url, row_factory=dict_row)


def _limpar_cnpj(cnpj: str) -> str:
    return "".join(ch for ch in str(cnpj or "") if ch.isdigit())


def buscar_cliente_por_cnpj(cnpj: str) -> dict | None:
    cnpj_limpo = _limpar_cnpj(cnpj)
    if not cnpj_limpo:
        return None
    sql = """
        SELECT id, cnpj, razao_social, nome_fantasia, telefone_whatsapp,
               ciclo_atual, data_inicio_ciclo, ativo
        FROM public.clientes
        WHERE regexp_replace(cnpj, '[^0-9]', '', 'g') = %s
        LIMIT 1;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (cnpj_limpo,))
            row = cur.fetchone()
            return dict(row) if row else None


def criar_ou_atualizar_cliente(
    cnpj: str,
    razao_social: str = "",
    nome_fantasia: str = "",
    telefone_whatsapp: str = "",
) -> dict:
    cnpj_limpo = _limpar_cnpj(cnpj)
    if not cnpj_limpo:
        raise ValueError("CNPJ invalido.")
    sql = """
        INSERT INTO public.clientes (
            cnpj, razao_social, nome_fantasia, telefone_whatsapp, atualizado_em
        )
        VALUES (%s, %s, %s, %s, now())
        ON CONFLICT (cnpj) DO UPDATE SET
            razao_social = COALESCE(NULLIF(EXCLUDED.razao_social, ''), public.clientes.razao_social),
            nome_fantasia = COALESCE(NULLIF(EXCLUDED.nome_fantasia, ''), public.clientes.nome_fantasia),
            telefone_whatsapp = COALESCE(NULLIF(EXCLUDED.telefone_whatsapp, ''), public.clientes.telefone_whatsapp),
            atualizado_em = now()
        RETURNING id, cnpj, razao_social, nome_fantasia, telefone_whatsapp,
                  ciclo_atual, data_inicio_ciclo, ativo;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    cnpj_limpo,
                    str(razao_social or "").strip(),
                    str(nome_fantasia or "").strip(),
                    str(telefone_whatsapp or "").strip(),
                ),
            )
            row = cur.fetchone()
        conn.commit()
    return dict(row)


def carregar_produtos_cliente(cliente_id: str) -> pd.DataFrame:
    colunas_padrao = [
        "SKU",
        "Descrição",
        "Estoque Inicial",
        "Estoque Inicial Anterior",
        "Contagem Ciclo Anterior",
        "Saídas Acumuladas",
        "Dias Disp. Acumulados",
        "Data Cadastro",
        "Unidade Entrada",
        "Fator Conversão",
        "Custo Unitário",
        "Preço Venda",
    ]
    if not cliente_id:
        return pd.DataFrame(columns=colunas_padrao)

    sql = """
        SELECT
            sku,
            descricao,
            estoque_inicial,
            estoque_inicial_anterior,
            contagem_ciclo_anterior,
            saidas_acumuladas,
            dias_disp_acumulados,
            data_cadastro,
            unidade_entrada,
            fator_conversao,
            custo_unitario,
            preco_venda
        FROM public.produtos
        WHERE cliente_id = %s
        ORDER BY descricao ASC, sku ASC;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (str(cliente_id),))
            rows = cur.fetchall()

    if not rows:
        return pd.DataFrame(columns=colunas_padrao)

    registros = []
    for r in rows:
        dt_cad = r.get("data_cadastro")
        dt_str = dt_cad.strftime("%Y-%m-%d") if hasattr(dt_cad, "strftime") else str(dt_cad or "")
        registros.append(
            {
                "SKU": str(r.get("sku") or "").strip(),
                "Descrição": str(r.get("descricao") or "").strip(),
                "Estoque Inicial": float(r.get("estoque_inicial") or 0.0),
                "Estoque Inicial Anterior": float(r.get("estoque_inicial_anterior") or 0.0),
                "Contagem Ciclo Anterior": float(r.get("contagem_ciclo_anterior") or 0.0),
                "Saídas Acumuladas": float(r.get("saidas_acumuladas") or 0.0),
                "Dias Disp. Acumulados": int(r.get("dias_disp_acumulados") or 0),
                "Data Cadastro": dt_str,
                "Unidade Entrada": str(r.get("unidade_entrada") or "UN").strip().upper(),
                "Fator Conversão": float(r.get("fator_conversao") or 1.0),
                "Custo Unitário": float(r.get("custo_unitario") or 0.0),
                "Preço Venda": float(r.get("preco_venda") or 0.0),
            }
        )
    return pd.DataFrame(registros, columns=colunas_padrao)


def salvar_produtos_upsert(cliente_id: str, df_produtos: pd.DataFrame) -> int:
    if not cliente_id or df_produtos is None or df_produtos.empty:
        return 0

    sql = """
        INSERT INTO public.produtos (
            cliente_id,
            sku,
            descricao,
            estoque_inicial,
            estoque_inicial_anterior,
            contagem_ciclo_anterior,
            saidas_acumuladas,
            dias_disp_acumulados,
            data_cadastro,
            unidade_entrada,
            fator_conversao,
            custo_unitario,
            preco_venda,
            atualizado_em
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
        ON CONFLICT (cliente_id, sku) DO UPDATE SET
            descricao = COALESCE(NULLIF(EXCLUDED.descricao, ''), public.produtos.descricao),
            estoque_inicial = EXCLUDED.estoque_inicial,
            estoque_inicial_anterior = EXCLUDED.estoque_inicial_anterior,
            contagem_ciclo_anterior = EXCLUDED.contagem_ciclo_anterior,
            saidas_acumuladas = EXCLUDED.saidas_acumuladas,
            dias_disp_acumulados = EXCLUDED.dias_disp_acumulados,
            data_cadastro = COALESCE(EXCLUDED.data_cadastro, public.produtos.data_cadastro),
            unidade_entrada = COALESCE(NULLIF(EXCLUDED.unidade_entrada, ''), public.produtos.unidade_entrada),
            fator_conversao = COALESCE(NULLIF(EXCLUDED.fator_conversao, 0), public.produtos.fator_conversao),
            custo_unitario = CASE WHEN EXCLUDED.custo_unitario > 0 THEN EXCLUDED.custo_unitario ELSE public.produtos.custo_unitario END,
            preco_venda = CASE WHEN EXCLUDED.preco_venda > 0 THEN EXCLUDED.preco_venda ELSE public.produtos.preco_venda END,
            atualizado_em = now();
    """

    salvos = 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            for _, row in df_produtos.iterrows():
                sku = str(row.get("SKU") or "").strip()
                if not sku:
                    continue
                desc = str(row.get("Descrição") or "").strip()
                est_ini = float(pd.to_numeric(row.get("Estoque Inicial", 0), errors="coerce") or 0.0)
                est_ant = float(pd.to_numeric(row.get("Estoque Inicial Anterior", 0), errors="coerce") or 0.0)
                cont_ant = float(pd.to_numeric(row.get("Contagem Ciclo Anterior", 0), errors="coerce") or 0.0)
                sai_acum = float(pd.to_numeric(row.get("Saídas Acumuladas", 0), errors="coerce") or 0.0)
                dias_acum = int(pd.to_numeric(row.get("Dias Disp. Acumulados", 0), errors="coerce") or 0)

                dt_raw = str(row.get("Data Cadastro") or "").strip()
                dt_val = None
                if dt_raw:
                    try:
                        dt_val = pd.to_datetime(dt_raw).date()
                    except Exception:
                        dt_val = None

                un_ent = str(row.get("Unidade Entrada") or "UN").strip().upper()
                fator = float(pd.to_numeric(row.get("Fator Conversão", 1), errors="coerce") or 1.0)
                if fator <= 0:
                    fator = 1.0
                custo = float(pd.to_numeric(row.get("Custo Unitário", 0), errors="coerce") or 0.0)
                preco = float(pd.to_numeric(row.get("Preço Venda", 0), errors="coerce") or 0.0)

                cur.execute(
                    sql,
                    (
                        str(cliente_id),
                        sku,
                        desc,
                        est_ini,
                        est_ant,
                        cont_ant,
                        sai_acum,
                        dias_acum,
                        dt_val,
                        un_ent,
                        fator,
                        custo,
                        preco,
                    ),
                )
                salvos += 1
        conn.commit()
    return salvos


def listar_chaves_existentes_cliente(cliente_id: str) -> set:
    if not cliente_id:
        return set()
    sql = """
        SELECT chave_nfe, tipo
        FROM public.xmls_processados
        WHERE cliente_id = %s;
    """
    chaves = set()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (str(cliente_id),))
            for r in cur.fetchall():
                ch = str(r.get("chave_nfe") or "").strip()
                tp = str(r.get("tipo") or "").strip()
                if ch:
                    chaves.add((ch, tp))
    return chaves


def registrar_chaves_xml_db(cliente_id: str, registros_chaves: list[dict]) -> int:
    if not cliente_id or not registros_chaves:
        return 0
    sql = """
        INSERT INTO public.xmls_processados (
            cliente_id, chave_nfe, tipo, data_emissao
        )
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (cliente_id, chave_nfe, tipo) DO NOTHING;
    """
    inseridos = 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            for item in registros_chaves:
                ch = str(item.get("chave_nfe") or "").strip()
                tp = str(item.get("tipo") or "").strip()
                dt_raw = item.get("data_emissao")
                if not ch or not tp:
                    continue
                try:
                    dt_val = pd.to_datetime(dt_raw).date() if dt_raw else date.today()
                except Exception:
                    dt_val = date.today()
                cur.execute(sql, (str(cliente_id), ch, tp, dt_val))
                inseridos += cur.rowcount
        conn.commit()
    return inseridos


def _colunas_movs_padrao() -> list[str]:
    return [
        "Data",
        "Tipo",
        "SKU",
        "Descrição",
        "Quantidade",
        "Qtd Original",
        "Unidade Original",
        "Fator Conversão",
        "Valor Unitário",
        "Valor Total",
        "Chave NFe",
        "Qtd_Docs_Dia",
    ]


def carregar_movimentacoes_cliente(cliente_id: str, apenas_ciclo_aberto: bool = True) -> pd.DataFrame:
    cols = _colunas_movs_padrao()
    if not cliente_id:
        return pd.DataFrame(columns=cols)

    filtro_ciclo = "AND ciclo_fechado = FALSE" if apenas_ciclo_aberto else ""
    sql = f"""
        SELECT data_emissao, resumo_skus
        FROM public.movimentacoes_diarias
        WHERE cliente_id = %s {filtro_ciclo}
        ORDER BY data_emissao ASC;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (str(cliente_id),))
            rows = cur.fetchall()

    if not rows:
        return pd.DataFrame(columns=cols)

    linhas_expandidas = []
    for r in rows:
        dt_em = r.get("data_emissao")
        dt_str = dt_em.strftime("%Y-%m-%d") if hasattr(dt_em, "strftime") else str(dt_em or "")
        resumo = r.get("resumo_skus") or {}
        if isinstance(resumo, str):
            try:
                resumo = json.loads(resumo)
            except Exception:
                resumo = {}

        for sku, info in resumo.items():
            if not isinstance(info, dict):
                continue
            desc = str(info.get("desc") or "").strip()
            un_ent = str(info.get("un_ent") or "UN").strip().upper()
            fator = float(info.get("fator") or 1.0)
            if fator <= 0:
                fator = 1.0

            ent_orig = float(info.get("ent_orig") or 0.0)
            ent_un = float(info.get("ent_un") or 0.0)
            val_ent = float(info.get("val_ent") or 0.0)
            qtd_docs_ent = int(info.get("qtd_docs_ent") or (1 if ent_un > 0 else 0))

            if ent_un > 0 or ent_orig > 0:
                v_unit_ent = (val_ent / ent_un) if ent_un > 0 else 0.0
                linhas_expandidas.append(
                    {
                        "Data": dt_str,
                        "Tipo": "Entrada",
                        "SKU": str(sku).strip(),
                        "Descrição": desc,
                        "Quantidade": ent_un,
                        "Qtd Original": ent_orig if ent_orig > 0 else (ent_un / fator),
                        "Unidade Original": un_ent,
                        "Fator Conversão": fator,
                        "Valor Unitário": v_unit_ent,
                        "Valor Total": val_ent,
                        "Chave NFe": f"CONSOLIDADO_{dt_str}_ENT",
                        "Qtd_Docs_Dia": max(1, qtd_docs_ent),
                    }
                )

            sai_un = float(info.get("sai_un") or 0.0)
            val_sai = float(info.get("val_sai") or 0.0)
            qtd_docs_sai = int(info.get("qtd_docs_sai") or info.get("qtd_docs") or (1 if sai_un > 0 else 0))

            if sai_un > 0:
                v_unit_sai = (val_sai / sai_un) if sai_un > 0 else 0.0
                linhas_expandidas.append(
                    {
                        "Data": dt_str,
                        "Tipo": "Saída",
                        "SKU": str(sku).strip(),
                        "Descrição": desc,
                        "Quantidade": sai_un,
                        "Qtd Original": sai_un,
                        "Unidade Original": "UN",
                        "Fator Conversão": 1.0,
                        "Valor Unitário": v_unit_sai,
                        "Valor Total": val_sai,
                        "Chave NFe": f"CONSOLIDADO_{dt_str}_SAI",
                        "Qtd_Docs_Dia": max(1, qtd_docs_sai),
                    }
                )

            ajustes = info.get("ajustes") or []
            if isinstance(ajustes, list):
                for idx_aj, aj in enumerate(ajustes):
                    if not isinstance(aj, dict):
                        continue
                    tp_aj = str(aj.get("tipo") or "Saída").strip()
                    qtd_aj = float(aj.get("qtd") or 0.0)
                    motivo_aj = str(aj.get("motivo") or "Ajuste Manual").strip()
                    if qtd_aj > 0:
                        linhas_expandidas.append(
                            {
                                "Data": dt_str,
                                "Tipo": tp_aj,
                                "SKU": str(sku).strip(),
                                "Descrição": desc,
                                "Quantidade": qtd_aj,
                                "Qtd Original": qtd_aj,
                                "Unidade Original": "UN",
                                "Fator Conversão": 1.0,
                                "Valor Unitário": 0.0,
                                "Valor Total": 0.0,
                                "Chave NFe": f"AJUSTE_{dt_str}_{idx_aj}_{motivo_aj}",
                                "Qtd_Docs_Dia": 1,
                            }
                        )

    if not linhas_expandidas:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(linhas_expandidas, columns=cols)


def salvar_movimentacoes_db(cliente_id: str, df_movs: pd.DataFrame) -> int:
    if not cliente_id or df_movs is None or df_movs.empty:
        return 0

    df_work = df_movs.copy()
    df_work["Data_Norm"] = pd.to_datetime(df_work["Data"], errors="coerce").dt.date
    df_work = df_work.dropna(subset=["Data_Norm"])
    if df_work.empty:
        return 0

    datas_unicas = sorted(df_work["Data_Norm"].unique().tolist())

    sql_select = """
        SELECT data_emissao, resumo_skus
        FROM public.movimentacoes_diarias
        WHERE cliente_id = %s
          AND ciclo_fechado = FALSE
          AND data_emissao = ANY(%s)
        FOR UPDATE;
    """

    sql_upsert = """
        INSERT INTO public.movimentacoes_diarias (
            cliente_id, data_emissao, ciclo_fechado, resumo_skus, atualizado_em
        )
        VALUES (%s, %s, FALSE, %s, now())
        ON CONFLICT (cliente_id, data_emissao, ciclo_fechado) DO UPDATE SET
            resumo_skus = EXCLUDED.resumo_skus,
            atualizado_em = now();
    """

    registros_processados = 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql_select, (str(cliente_id), datas_unicas))
            existentes_por_dia = {}
            for r in cur.fetchall():
                dt_k = r["data_emissao"]
                res_v = r.get("resumo_skus") or {}
                if isinstance(res_v, str):
                    try:
                        res_v = json.loads(res_v)
                    except Exception:
                        res_v = {}
                existentes_por_dia[dt_k] = res_v

            for dt_dia, grupo_dia in df_work.groupby("Data_Norm"):
                resumo_dia = existentes_por_dia.get(dt_dia, {})

                for _, row in grupo_dia.iterrows():
                    sku = str(row.get("SKU") or "").strip()
                    if not sku:
                        continue
                    tipo = str(row.get("Tipo") or "").strip()
                    desc = str(row.get("Descrição") or "").strip()
                    qtd = float(pd.to_numeric(row.get("Quantidade", 0), errors="coerce") or 0.0)
                    qtd_orig = float(pd.to_numeric(row.get("Qtd Original", qtd), errors="coerce") or qtd)
                    un_orig = str(row.get("Unidade Original") or "UN").strip().upper()
                    fator = float(pd.to_numeric(row.get("Fator Conversão", 1.0), errors="coerce") or 1.0)
                    if fator <= 0:
                        fator = 1.0
                    val_tot = float(pd.to_numeric(row.get("Valor Total", 0.0), errors="coerce") or 0.0)
                    chave = str(row.get("Chave NFe") or "").strip()

                    if sku not in resumo_dia or not isinstance(resumo_dia[sku], dict):
                        resumo_dia[sku] = {
                            "desc": desc,
                            "un_ent": un_orig if tipo == "Entrada" else "UN",
                            "fator": fator if tipo == "Entrada" else 1.0,
                            "ent_orig": 0.0,
                            "ent_un": 0.0,
                            "val_ent": 0.0,
                            "qtd_docs_ent": 0,
                            "sai_un": 0.0,
                            "val_sai": 0.0,
                            "qtd_docs_sai": 0,
                            "ajustes": [],
                        }

                    item_sku = resumo_dia[sku]
                    if desc and not item_sku.get("desc"):
                        item_sku["desc"] = desc

                    is_ajuste = chave.startswith("AJUSTE") or "AJUSTE" in chave.upper()

                    if is_ajuste:
                        motivo = chave.split("_", 3)[-1] if "_" in chave else "Ajuste Manual"
                        if "ajustes" not in item_sku or not isinstance(item_sku["ajustes"], list):
                            item_sku["ajustes"] = []
                        item_sku["ajustes"].append(
                            {
                                "tipo": tipo if tipo in ("Entrada", "Saída") else "Saída",
                                "qtd": round(qtd, 4),
                                "motivo": motivo,
                            }
                        )
                    elif tipo == "Entrada":
                        if un_orig and un_orig != "UN":
                            item_sku["un_ent"] = un_orig
                        if fator > 1.0:
                            item_sku["fator"] = fator
                        item_sku["ent_orig"] = round(float(item_sku.get("ent_orig", 0.0)) + qtd_orig, 4)
                        item_sku["ent_un"] = round(float(item_sku.get("ent_un", 0.0)) + qtd, 4)
                        item_sku["val_ent"] = round(float(item_sku.get("val_ent", 0.0)) + val_tot, 4)
                        item_sku["qtd_docs_ent"] = int(item_sku.get("qtd_docs_ent", 0)) + 1
                    elif tipo == "Saída":
                        item_sku["sai_un"] = round(float(item_sku.get("sai_un", 0.0)) + qtd, 4)
                        item_sku["val_sai"] = round(float(item_sku.get("val_sai", 0.0)) + val_tot, 4)
                        item_sku["qtd_docs_sai"] = int(item_sku.get("qtd_docs_sai", 0)) + 1

                    registros_processados += 1

                cur.execute(sql_upsert, (str(cliente_id), dt_dia, Jsonb(resumo_dia)))

        conn.commit()
    return registros_processados


def atualizar_fatores_conversao_db(cliente_id: str, df_conversoes: pd.DataFrame) -> int:
    if not cliente_id or df_conversoes is None or df_conversoes.empty:
        return 0

    mapa_fatores = {}
    for _, row in df_conversoes.iterrows():
        sku = str(row.get("SKU") or "").strip()
        if not sku:
            continue
        un_ent = str(row.get("Unidade Entrada") or "UN").strip().upper()
        fator = float(pd.to_numeric(row.get("Fator Conversão", 1.0), errors="coerce") or 1.0)
        if fator <= 0:
            fator = 1.0
        custo = float(pd.to_numeric(row.get("Custo Unitário", 0.0), errors="coerce") or 0.0)
        mapa_fatores[sku] = {"un_ent": un_ent, "fator": fator, "custo": custo}

    if not mapa_fatores:
        return 0

    sql_prod = """
        UPDATE public.produtos
        SET unidade_entrada = %s,
            fator_conversao = %s,
            custo_unitario = CASE WHEN %s > 0 THEN %s ELSE custo_unitario END,
            atualizado_em = now()
        WHERE cliente_id = %s AND sku = %s;
    """

    sql_movs_sel = """
        SELECT data_emissao, resumo_skus
        FROM public.movimentacoes_diarias
        WHERE cliente_id = %s AND ciclo_fechado = FALSE
        FOR UPDATE;
    """

    sql_movs_upd = """
        UPDATE public.movimentacoes_diarias
        SET resumo_skus = %s, atualizado_em = now()
        WHERE cliente_id = %s AND data_emissao = %s AND ciclo_fechado = FALSE;
    """

    atualizados = 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            for sku, cfg in mapa_fatores.items():
                cur.execute(
                    sql_prod,
                    (
                        cfg["un_ent"],
                        cfg["fator"],
                        cfg["custo"],
                        cfg["custo"],
                        str(cliente_id),
                        sku,
                    ),
                )
                atualizados += cur.rowcount

            cur.execute(sql_movs_sel, (str(cliente_id),))
            for r in cur.fetchall():
                dt_em = r["data_emissao"]
                resumo = r.get("resumo_skus") or {}
                if isinstance(resumo, str):
                    try:
                        resumo = json.loads(resumo)
                    except Exception:
                        resumo = {}

                alterou_dia = False
                for sku, cfg in mapa_fatores.items():
                    if sku in resumo and isinstance(resumo[sku], dict):
                        item = resumo[sku]
                        ent_orig = float(item.get("ent_orig") or 0.0)
                        if ent_orig <= 0 and float(item.get("ent_un") or 0.0) > 0:
                            fator_antigo = float(item.get("fator") or 1.0)
                            ent_orig = float(item.get("ent_un") or 0.0) / (fator_antigo if fator_antigo > 0 else 1.0)
                            item["ent_orig"] = round(ent_orig, 4)

                        item["un_ent"] = cfg["un_ent"]
                        item["fator"] = cfg["fator"]
                        if ent_orig > 0:
                            item["ent_un"] = round(ent_orig * cfg["fator"], 4)
                        alterou_dia = True

                if alterou_dia:
                    cur.execute(sql_movs_upd, (Jsonb(resumo), str(cliente_id), dt_em))

        conn.commit()
    return atualizados


def encerrar_ciclo_e_resetar_movimentacoes_db(
    cliente_id: str,
    df_produtos_atualizado: pd.DataFrame,
    novo_ciclo: int,
    nova_data_inicio,
) -> bool:
    if not cliente_id:
        return False

    salvar_produtos_upsert(cliente_id, df_produtos_atualizado)

    try:
        dt_ini = pd.to_datetime(nova_data_inicio).date() if nova_data_inicio else date.today()
    except Exception:
        dt_ini = date.today()

    sql_del_movs = """
        DELETE FROM public.movimentacoes_diarias
        WHERE cliente_id = %s AND ciclo_fechado = FALSE;
    """

    sql_upd_cli = """
        UPDATE public.clientes
        SET ciclo_atual = %s,
            data_inicio_ciclo = %s,
            atualizado_em = now()
        WHERE id = %s;
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql_del_movs, (str(cliente_id),))
            cur.execute(sql_upd_cli, (int(novo_ciclo), dt_ini, str(cliente_id)))
        conn.commit()
    return True

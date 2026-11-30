import json
import pandas as pd
import streamlit as st
import psycopg
from psycopg.types.json import Jsonb


def _get_conn():
    """Abre conexão direta com o PostgreSQL do Supabase usando st.secrets."""
    db_url = st.secrets["SUPABASE_DB_URL"]
    return psycopg.connect(db_url, autocommit=True)


def buscar_cliente_por_cnpj(cnpj: str):
    cnpj_limpo = "".join(filter(str.isdigit, str(cnpj)))
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, cnpj, razao_social, data_inventario_inicial
            FROM public.clientes
            WHERE cnpj = %s
            LIMIT 1
            """,
            (cnpj_limpo,),
        )
        row = cur.fetchone()
        if not row:
            return None
        return {
            "id": str(row[0]),
            "cnpj": row[1],
            "razao_social": row[2],
            "data_inventario_inicial": row[3].isoformat() if row[3] else None,
        }


def criar_ou_atualizar_cliente(cnpj: str, razao_social: str, data_inventario_inicial: str = None):
    cnpj_limpo = "".join(filter(str.isdigit, str(cnpj)))
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.clientes (cnpj, razao_social, data_inventario_inicial)
            VALUES (%s, %s, %s)
            ON CONFLICT (cnpj) DO UPDATE SET
                razao_social = EXCLUDED.razao_social,
                data_inventario_inicial = COALESCE(EXCLUDED.data_inventario_inicial, public.clientes.data_inventario_inicial)
            RETURNING id, cnpj, razao_social, data_inventario_inicial
            """,
            (cnpj_limpo, razao_social, data_inventario_inicial),
        )
        row = cur.fetchone()
        return {
            "id": str(row[0]),
            "cnpj": row[1],
            "razao_social": row[2],
            "data_inventario_inicial": row[3].isoformat() if row[3] else None,
        }


def carregar_produtos_cliente(cliente_id: str) -> pd.DataFrame:
    colunas = [
        "SKU", "Descrição", "Categoria", "UN_Medida", "Fator_Conversao",
        "Estoque_Inicial", "Custo_Unitario", "Preco_Venda",
        "Saidas_Acumuladas", "Dias_Disp_Acumulados",
    ]
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT sku, descricao, categoria, un_medida, fator_conversao,
                   estoque_inicial, custo_unitario, preco_venda,
                   saidas_acumuladas, dias_disp_acumulados
            FROM public.produtos
            WHERE cliente_id = %s
            ORDER BY descricao
            """,
            (cliente_id,),
        )
        rows = cur.fetchall()
        if not rows:
            return pd.DataFrame(columns=colunas)
        df = pd.DataFrame(rows, columns=colunas)
        for col in ["Fator_Conversao", "Estoque_Inicial", "Custo_Unitario", "Preco_Venda", "Saidas_Acumuladas"]:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
        df["Dias_Disp_Acumulados"] = pd.to_numeric(df["Dias_Disp_Acumulados"], errors="coerce").fillna(0).astype(int)
        return df


def salvar_produtos_upsert(cliente_id: str, df_produtos: pd.DataFrame):
    if df_produtos is None or df_produtos.empty:
        return
    registros = []
    for _, r in df_produtos.iterrows():
        sku = str(r.get("SKU", "")).strip()
        if not sku:
            continue
        registros.append((
            cliente_id,
            sku,
            str(r.get("Descrição", "")).strip(),
            str(r.get("Categoria", "Geral")).strip() or "Geral",
            str(r.get("UN_Medida", "UN")).strip() or "UN",
            float(r.get("Fator_Conversao", 1.0) or 1.0),
            float(r.get("Estoque_Inicial", 0.0) or 0.0),
            float(r.get("Custo_Unitario", 0.0) or 0.0),
            float(r.get("Preco_Venda", 0.0) or 0.0),
            float(r.get("Saidas_Acumuladas", 0.0) or 0.0),
            int(r.get("Dias_Disp_Acumulados", 0) or 0),
        ))
    if not registros:
        return
    with _get_conn() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO public.produtos (
                cliente_id, sku, descricao, categoria, un_medida, fator_conversao,
                estoque_inicial, custo_unitario, preco_venda,
                saidas_acumuladas, dias_disp_acumulados
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (cliente_id, sku) DO UPDATE SET
                descricao = EXCLUDED.descricao,
                categoria = EXCLUDED.categoria,
                un_medida = EXCLUDED.un_medida,
                fator_conversao = EXCLUDED.fator_conversao,
                estoque_inicial = EXCLUDED.estoque_inicial,
                custo_unitario = EXCLUDED.custo_unitario,
                preco_venda = EXCLUDED.preco_venda,
                saidas_acumuladas = EXCLUDED.saidas_acumuladas,
                dias_disp_acumulados = EXCLUDED.dias_disp_acumulados,
                atualizado_em = now()
            """,
            registros,
        )


def listar_chaves_existentes_cliente(cliente_id: str) -> set:
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT chave_nfe
            FROM public.xmls_processados
            WHERE cliente_id = %s
            """,
            (cliente_id,),
        )
        return {str(row[0]).strip() for row in cur.fetchall() if row[0]}


def registrar_chaves_xml_db(cliente_id: str, registros_chaves: list):
    """Registra chaves processadas na tabela leve xmls_processados para deduplicação."""
    if not registros_chaves:
        return
    linhas = []
    for item in registros_chaves:
        if isinstance(item, dict):
            chave = str(item.get("chave_nfe", "")).strip()
            tipo = str(item.get("tipo", "Saída")).strip()
            data_em = str(item.get("data_emissao", ""))[:10]
        else:
            chave = str(item[0]).strip()
            tipo = str(item[1]).strip() if len(item) > 1 else "Saída"
            data_em = str(item[2])[:10] if len(item) > 2 else None
        if chave and data_em:
            linhas.append((cliente_id, chave, tipo, data_em))
    if not linhas:
        return
    with _get_conn() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO public.xmls_processados (cliente_id, chave_nfe, tipo, data_emissao)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (cliente_id, chave_nfe, tipo) DO NOTHING
            """,
            linhas,
        )


def carregar_movimentacoes_cliente(cliente_id: str) -> pd.DataFrame:
    """Expande o JSONB diário em memória para manter 100% de compatibilidade com as abas atuais."""
    colunas = [
        "Tipo", "Data_Emissao", "Chave_NFe", "SKU", "Descrição",
        "UN_Original", "Fator_Aplicado", "Qtd_Original", "Quantidade",
        "Valor_Unitario", "Valor_Total", "Motivo", "Qtd_Docs_Dia",
    ]
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT data_emissao, resumo_skus
            FROM public.movimentacoes_diarias
            WHERE cliente_id = %s AND ciclo_fechado = FALSE
            ORDER BY data_emissao
            """,
            (cliente_id,),
        )
        rows = cur.fetchall()

    linhas_expandidas = []
    for data_em, resumo in rows:
        data_str = data_em.isoformat() if hasattr(data_em, "isoformat") else str(data_em)[:10]
        if isinstance(resumo, str):
            resumo = json.loads(resumo)
        if not isinstance(resumo, dict):
            continue

        for sku, info in resumo.items():
            desc = info.get("desc", "")
            un_ent = info.get("un_ent", "UN")
            fator = float(info.get("fator", 1.0) or 1.0)
            ent_orig = float(info.get("ent_orig", 0.0) or 0.0)
            ent_un = float(info.get("ent_un", 0.0) or 0.0)
            val_ent = float(info.get("val_ent", 0.0) or 0.0)
            sai_un = float(info.get("sai_un", 0.0) or 0.0)
            val_sai = float(info.get("val_sai", 0.0) or 0.0)
            qtd_docs = int(info.get("qtd_docs", 1) or 1)

            if ent_un > 0 or ent_orig > 0:
                v_unit_ent = (val_ent / ent_un) if ent_un > 0 else 0.0
                linhas_expandidas.append({
                    "Tipo": "Entrada",
                    "Data_Emissao": data_str,
                    "Chave_NFe": f"CONSOLIDADO_{data_str}",
                    "SKU": str(sku),
                    "Descrição": desc,
                    "UN_Original": un_ent,
                    "Fator_Aplicado": fator,
                    "Qtd_Original": ent_orig,
                    "Quantidade": ent_un,
                    "Valor_Unitario": v_unit_ent,
                    "Valor_Total": val_ent,
                    "Motivo": "",
                    "Qtd_Docs_Dia": qtd_docs,
                })

            if sai_un > 0:
                v_unit_sai = (val_sai / sai_un) if sai_un > 0 else 0.0
                linhas_expandidas.append({
                    "Tipo": "Saída",
                    "Data_Emissao": data_str,
                    "Chave_NFe": f"CONSOLIDADO_{data_str}",
                    "SKU": str(sku),
                    "Descrição": desc,
                    "UN_Original": "UN",
                    "Fator_Aplicado": 1.0,
                    "Qtd_Original": sai_un,
                    "Quantidade": sai_un,
                    "Valor_Unitario": v_unit_sai,
                    "Valor_Total": val_sai,
                    "Motivo": "",
                    "Qtd_Docs_Dia": qtd_docs,
                })

            for aj in info.get("ajustes", []):
                qtd_aj = float(aj.get("qtd", 0.0) or 0.0)
                if qtd_aj > 0:
                    linhas_expandidas.append({
                        "Tipo": aj.get("tipo", "Saída"),
                        "Data_Emissao": data_str,
                        "Chave_NFe": f"AJUSTE_{data_str}",
                        "SKU": str(sku),
                        "Descrição": desc,
                        "UN_Original": "UN",
                        "Fator_Aplicado": 1.0,
                        "Qtd_Original": qtd_aj,
                        "Quantidade": qtd_aj,
                        "Valor_Unitario": 0.0,
                        "Valor_Total": 0.0,
                        "Motivo": aj.get("motivo", "Ajuste Manual"),
                        "Qtd_Docs_Dia": 1,
                    })

    if not linhas_expandidas:
        return pd.DataFrame(columns=colunas)
    return pd.DataFrame(linhas_expandidas, columns=colunas)


def salvar_movimentacoes_db(cliente_id: str, df_novas: pd.DataFrame):
    """Consolida as novas movimentações por (Data_Emissao, SKU) dentro do JSONB diário."""
    if df_novas is None or df_novas.empty:
        return

    df_work = df_novas.copy()
    df_work["Data_Norm"] = df_work["Data_Emissao"].astype(str).str.slice(0, 10)
    datas_unicas = sorted(df_work["Data_Norm"].dropna().unique().tolist())

    with _get_conn() as conn, conn.cursor() as cur:
        for data_str in datas_unicas:
            if not data_str or data_str == "NaT":
                continue
            cur.execute(
                """
                SELECT resumo_skus
                FROM public.movimentacoes_diarias
                WHERE cliente_id = %s AND data_emissao = %s AND ciclo_fechado = FALSE
                LIMIT 1
                """,
                (cliente_id, data_str),
            )
            row = cur.fetchone()
            resumo = row[0] if (row and isinstance(row[0], dict)) else (json.loads(row[0]) if row and row[0] else {})

            df_dia = df_work[df_work["Data_Norm"] == data_str]
            for _, r in df_dia.iterrows():
                sku = str(r.get("SKU", "")).strip()
                if not sku:
                    continue
                if sku not in resumo:
                    resumo[sku] = {
                        "desc": str(r.get("Descrição", "")).strip(),
                        "un_ent": "UN",
                        "fator": 1.0,
                        "ent_orig": 0.0,
                        "ent_un": 0.0,
                        "val_ent": 0.0,
                        "sai_un": 0.0,
                        "val_sai": 0.0,
                        "qtd_docs": 0,
                        "ajustes": [],
                    }
                item = resumo[sku]
                if not item.get("desc") and r.get("Descrição"):
                    item["desc"] = str(r.get("Descrição")).strip()

                tipo = str(r.get("Tipo", "Saída")).strip()
                qtd = float(r.get("Quantidade", 0.0) or 0.0)
                qtd_orig = float(r.get("Qtd_Original", qtd) or qtd)
                val_tot = float(r.get("Valor_Total", 0.0) or 0.0)
                motivo = str(r.get("Motivo", "") or "").strip()

                if motivo:
                    item.setdefault("ajustes", []).append({
                        "tipo": tipo,
                        "qtd": qtd,
                        "motivo": motivo,
                    })
                elif tipo == "Entrada":
                    un_orig = str(r.get("UN_Original", "UN") or "UN").strip()
                    fator = float(r.get("Fator_Aplicado", 1.0) or 1.0)
                    item["un_ent"] = un_orig
                    item["fator"] = fator
                    item["ent_orig"] = float(item.get("ent_orig", 0.0)) + qtd_orig
                    item["ent_un"] = float(item.get("ent_un", 0.0)) + qtd
                    item["val_ent"] = float(item.get("val_ent", 0.0)) + val_tot
                    item["qtd_docs"] = int(item.get("qtd_docs", 0)) + 1
                else:
                    item["sai_un"] = float(item.get("sai_un", 0.0)) + qtd
                    item["val_sai"] = float(item.get("val_sai", 0.0)) + val_tot
                    item["qtd_docs"] = int(item.get("qtd_docs", 0)) + 1

            cur.execute(
                """
                INSERT INTO public.movimentacoes_diarias (cliente_id, data_emissao, ciclo_fechado, resumo_skus)
                VALUES (%s, %s, FALSE, %s)
                ON CONFLICT (cliente_id, data_emissao, ciclo_fechado) DO UPDATE SET
                    resumo_skus = EXCLUDED.resumo_skus,
                    atualizado_em = now()
                """,
                (cliente_id, data_str, Jsonb(resumo)),
            )


def atualizar_fatores_conversao_db(cliente_id: str, df_conversao: pd.DataFrame):
    """Atualiza fatores no cadastro de produtos e recalcula ent_un diretamente no JSONB diário."""
    if df_conversao is None or df_conversao.empty:
        return

    mapa_fatores = {}
    with _get_conn() as conn, conn.cursor() as cur:
        for _, r in df_conversao.iterrows():
            sku = str(r.get("SKU", "")).strip()
            if not sku:
                continue
            novo_fator = float(r.get("Fator_Conversao", 1.0) or 1.0)
            novo_custo = float(r.get("Custo_Unitario", 0.0) or 0.0)
            mapa_fatores[sku] = novo_fator

            cur.execute(
                """
                UPDATE public.produtos
                SET fator_conversao = %s,
                    custo_unitario = CASE WHEN %s > 0 THEN %s ELSE custo_unitario END,
                    atualizado_em = now()
                WHERE cliente_id = %s AND sku = %s
                """,
                (novo_fator, novo_custo, novo_custo, cliente_id, sku),
            )

        if not mapa_fatores:
            return

        cur.execute(
            """
            SELECT data_emissao, resumo_skus
            FROM public.movimentacoes_diarias
            WHERE cliente_id = %s AND ciclo_fechado = FALSE
            """,
            (cliente_id,),
        )
        dias = cur.fetchall()
        for data_em, resumo in dias:
            if isinstance(resumo, str):
                resumo = json.loads(resumo)
            if not isinstance(resumo, dict):
                continue
            alterou = False
            for sku, novo_fator in mapa_fatores.items():
                if sku in resumo:
                    ent_orig = float(resumo[sku].get("ent_orig", 0.0) or 0.0)
                    if ent_orig > 0:
                        resumo[sku]["fator"] = novo_fator
                        resumo[sku]["ent_un"] = ent_orig * novo_fator
                        alterou = True
            if alterou:
                cur.execute(
                    """
                    UPDATE public.movimentacoes_diarias
                    SET resumo_skus = %s, atualizado_em = now()
                    WHERE cliente_id = %s AND data_emissao = %s AND ciclo_fechado = FALSE
                    """,
                    (Jsonb(resumo), cliente_id, data_em),
                )


def arquivar_movimentacoes_abertas(cliente_id: str):
    """Limpa as movimentações diárias abertas e chaves de XML ao reiniciar o estoque inicial."""
    with _get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM public.movimentacoes_diarias
            WHERE cliente_id = %s AND ciclo_fechado = FALSE
            """,
            (cliente_id,),
        )
        cur.execute(
            """
            DELETE FROM public.xmls_processados
            WHERE cliente_id = %s
            """,
            (cliente_id,),
        )


def encerrar_ciclo_e_resetar_movimentacoes_db(
    cliente_id: str,
    df_fechamento: pd.DataFrame,
    nova_data_inventario: str,
):
    """Grava os novos saldos/acumulados em produtos e limpa as movimentações diárias do ciclo encerrado."""
    with _get_conn() as conn, conn.cursor() as cur:
        if df_fechamento is not None and not df_fechamento.empty:
            for _, r in df_fechamento.iterrows():
                sku = str(r.get("SKU", "")).strip()
                if not sku:
                    continue
                novo_est = float(r.get("Estoque_Final_Calculado", r.get("Estoque_Inicial", 0.0)) or 0.0)
                saidas_acum = float(r.get("Saidas_Acumuladas_Total", r.get("Saidas_Acumuladas", 0.0)) or 0.0)
                dias_acum = int(r.get("Dias_Disp_Acumulados_Total", r.get("Dias_Disp_Acumulados", 0)) or 0)

                cur.execute(
                    """
                    UPDATE public.produtos
                    SET estoque_inicial = %s,
                        saidas_acumuladas = %s,
                        dias_disp_acumulados = %s,
                        atualizado_em = now()
                    WHERE cliente_id = %s AND sku = %s
                    """,
                    (novo_est, saidas_acum, dias_acum, cliente_id, sku),
                )

        cur.execute(
            """
            UPDATE public.clientes
            SET data_inventario_inicial = %s
            WHERE id = %s
            """,
            (nova_data_inventario, cliente_id),
        )

        cur.execute(
            """
            DELETE FROM public.movimentacoes_diarias
            WHERE cliente_id = %s AND ciclo_fechado = FALSE
            """,
            (cliente_id,),
        )

        cur.execute(
            """
            DELETE FROM public.xmls_processados
            WHERE cliente_id = %s AND data_emissao < %s
            """,
            (cliente_id, nova_data_inventario),
        )

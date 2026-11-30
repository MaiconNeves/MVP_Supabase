import json
import pandas as pd
import psycopg
from psycopg.rows import dict_row
import streamlit as st


def get_conn():
    db_url = str(st.secrets.get("DATABASE_URL", "")).strip()
    if not db_url:
        raise RuntimeError("DATABASE_URL não configurada nos Secrets do Streamlit.")
    # prepare_threshold=None evita erro no Transaction Pooler (porta 6543) do Supabase
    return psycopg.connect(db_url, row_factory=dict_row, prepare_threshold=None)


def listar_clientes() -> list[dict]:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id::text, nome_loja, cnpj, telefone_whatsapp
            FROM public.clientes
            ORDER BY nome_loja;
            """
        )
        return cur.fetchall()


def criar_cliente(nome_loja: str, cnpj: str = "", telefone: str = "") -> str:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.clientes (nome_loja, cnpj, telefone_whatsapp)
            VALUES (%s, %s, %s)
            RETURNING id::text;
            """,
            (nome_loja.strip(), cnpj.strip(), telefone.strip()),
        )
        novo_id = cur.fetchone()["id"]
        conn.commit()
        return novo_id


def carregar_produtos_cliente(cliente_id: str) -> pd.DataFrame:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                sku AS "SKU",
                descricao AS "Descrição",
                categoria AS "Categoria",
                marca AS "Marca",
                fator_conversao::float AS "Fator_Conversao",
                qtd_inicial::float AS "Qtd Inicial",
                saldo_atual::float AS "Saldo_Calculado",
                custo_unitario::float AS "Custo_Unitario",
                preco_venda::float AS "Preco_Venda",
                saidas_acumuladas::float AS "Saidas_Acum_Ref",
                dias_disp_acumulados::int AS "Dias_Disp_Acum_Ref"
            FROM public.produtos
            WHERE cliente_id = %s::uuid
            ORDER BY descricao;
            """,
            (cliente_id,),
        )
        rows = cur.fetchall()
    return pd.DataFrame(rows) if rows else pd.DataFrame()


def salvar_produtos_upsert(cliente_id: str, df_produtos: pd.DataFrame):
    if df_produtos is None or df_produtos.empty:
        return

    with get_conn() as conn, conn.cursor() as cur:
        for _, r in df_produtos.iterrows():
            sku = str(r.get("SKU", "")).strip()
            if not sku or sku.lower() == "nan":
                continue

            desc = str(r.get("Descrição", "Item sem descrição") or "Item sem descrição").strip()
            cat = str(r.get("Categoria", "Geral") or "Geral").strip()
            marca = str(r.get("Marca", "Sem Marca") or "Sem Marca").strip()
            fator = float(pd.to_numeric(r.get("Fator_Conversao", 1.0), errors="coerce") or 1.0)
            qtd_ini = float(pd.to_numeric(r.get("Qtd Inicial", r.get("Qtd Física", 0.0)), errors="coerce") or 0.0)
            saldo = float(pd.to_numeric(r.get("Saldo_Calculado", qtd_ini), errors="coerce") or 0.0)
            custo = float(pd.to_numeric(r.get("Custo_Unitario", 0.0), errors="coerce") or 0.0)
            preco = float(pd.to_numeric(r.get("Preco_Venda", 0.0), errors="coerce") or 0.0)

            cur.execute(
                """
                INSERT INTO public.produtos (
                    cliente_id, sku, descricao, categoria, marca,
                    fator_conversao, qtd_inicial, saldo_atual,
                    custo_unitario, preco_venda, atualizado_em
                )
                VALUES (%s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (cliente_id, sku) DO UPDATE SET
                    descricao = CASE WHEN EXCLUDED.descricao <> 'Item sem descrição' THEN EXCLUDED.descricao ELSE public.produtos.descricao END,
                    categoria = CASE WHEN EXCLUDED.categoria <> 'Geral' THEN EXCLUDED.categoria ELSE public.produtos.categoria END,
                    marca = CASE WHEN EXCLUDED.marca <> 'Sem Marca' THEN EXCLUDED.marca ELSE public.produtos.marca END,
                    fator_conversao = EXCLUDED.fator_conversao,
                    qtd_inicial = EXCLUDED.qtd_inicial,
                    saldo_atual = EXCLUDED.saldo_atual,
                    custo_unitario = CASE WHEN EXCLUDED.custo_unitario > 0 THEN EXCLUDED.custo_unitario ELSE public.produtos.custo_unitario END,
                    preco_venda = CASE WHEN EXCLUDED.preco_venda > 0 THEN EXCLUDED.preco_venda ELSE public.produtos.preco_venda END,
                    atualizado_em = now();
                """,
                (cliente_id, sku, desc, cat, marca, fator, qtd_ini, saldo, custo, preco),
            )
        conn.commit()


def atualizar_fatores_conversao_db(cliente_id: str, mapa_fatores: dict[str, float]):
    if not mapa_fatores:
        return
    with get_conn() as conn, conn.cursor() as cur:
        for sku, fator in mapa_fatores.items():
            cur.execute(
                """
                UPDATE public.produtos
                SET fator_conversao = %s, atualizado_em = now()
                WHERE cliente_id = %s::uuid AND sku = %s;
                """,
                (float(fator), cliente_id, str(sku).strip()),
            )
        conn.commit()


def salvar_movimentacoes_db(cliente_id: str, df_movs: pd.DataFrame):
    """
    Consolida itens por (Data_Emissao + SKU) em formato JSONB e registra apenas
    a chave da nota na stage xmls_processados para deduplicação.
    """
    if df_movs is None or df_movs.empty:
        return

    df_work = df_movs.copy()
    df_work["dt_norm"] = pd.to_datetime(df_work.get("Data_Emissao"), errors="coerce").dt.strftime("%Y-%m-%d")
    df_work = df_work.dropna(subset=["dt_norm"])
    if df_work.empty:
        return

    with get_conn() as conn, conn.cursor() as cur:
        # 1. Busca chaves já processadas para não somar duas vezes a mesma nota
        cur.execute(
            """
            SELECT chave_nfe, tipo
            FROM public.xmls_processados
            WHERE cliente_id = %s::uuid;
            """,
            (cliente_id,),
        )
        chaves_banco = {(r["chave_nfe"], r["tipo"]) for r in cur.fetchall()}

        novas_chaves = {}
        novos_por_dia = {}

        for idx, r in df_work.iterrows():
            chave = str(r.get("Chave_NFe", f"SEM_CHAVE_{idx}")).strip()
            tipo = str(r.get("Tipo", "Saída")).strip()
            data_str = str(r["dt_norm"])
            sku = str(r.get("SKU", "")).strip()

            if not sku or sku.lower() == "nan":
                continue

            # Ignora notas já gravadas anteriormente (exceto ajustes manuais que têm chave única)
            if (chave, tipo) in chaves_banco:
                continue

            if not chave.startswith("AJUSTE_"):
                novas_chaves[(chave, tipo)] = data_str

            desc = str(r.get("Descrição", "") or "").strip()
            un = str(r.get("Unidade", "UN") or "UN").strip()
            qtd_orig = float(pd.to_numeric(r.get("Quantidade_Original_XML", r.get("Quantidade", 0.0)), errors="coerce") or 0.0)
            fator = float(pd.to_numeric(r.get("Fator_Aplicado", 1.0), errors="coerce") or 1.0)
            qtd = float(pd.to_numeric(r.get("Quantidade", 0.0), errors="coerce") or 0.0)
            val_tot = float(pd.to_numeric(r.get("Valor_Total", 0.0), errors="coerce") or 0.0)

            dia_dict = novos_por_dia.setdefault(data_str, {})
            item_sku = dia_dict.setdefault(
                sku,
                {
                    "desc": desc,
                    "un_ent": un if tipo == "Entrada" else "UN",
                    "fator": fator if tipo == "Entrada" else 1.0,
                    "ent_orig": 0.0,
                    "ent_un": 0.0,
                    "val_ent": 0.0,
                    "sai_un": 0.0,
                    "val_sai": 0.0,
                    "chaves_dia": set(),
                },
            )

            if desc and not item_sku.get("desc"):
                item_sku["desc"] = desc

            if tipo == "Entrada":
                item_sku["un_ent"] = un
                item_sku["fator"] = fator
                item_sku["ent_orig"] += qtd_orig
                item_sku["ent_un"] += qtd
                item_sku["val_ent"] += val_tot
            else:
                item_sku["sai_un"] += qtd
                item_sku["val_sai"] += val_tot

            item_sku["chaves_dia"].add((chave, tipo))

        # 2. Faz o merge com o JSONB já existente no Supabase para cada dia afetado
        for data_str, skus_novos in novos_por_dia.items():
            cur.execute(
                """
                SELECT resumo_skus
                FROM public.movimentacoes_diarias
                WHERE cliente_id = %s::uuid
                  AND data_emissao = %s::date
                  AND ciclo_fechado = FALSE;
                """,
                (cliente_id, data_str),
            )
            row_existente = cur.fetchone()
            resumo_atual = dict(row_existente["resumo_skus"]) if row_existente and row_existente.get("resumo_skus") else {}

            for sku, info in skus_novos.items():
                qtd_docs_novos = len(info.pop("chaves_dia"))
                if sku in resumo_atual:
                    ant = resumo_atual[sku]
                    if info["ent_un"] > 0:
                        ant["un_ent"] = info["un_ent"]
                        ant["fator"] = info["fator"]
                    ant["ent_orig"] = round(float(ant.get("ent_orig", 0.0)) + info["ent_orig"], 4)
                    ant["ent_un"] = round(float(ant.get("ent_un", 0.0)) + info["ent_un"], 4)
                    ant["val_ent"] = round(float(ant.get("val_ent", 0.0)) + info["val_ent"], 4)
                    ant["sai_un"] = round(float(ant.get("sai_un", 0.0)) + info["sai_un"], 4)
                    ant["val_sai"] = round(float(ant.get("val_sai", 0.0)) + info["val_sai"], 4)
                    ant["qtd_docs"] = int(ant.get("qtd_docs", 0)) + qtd_docs_novos
                    if info.get("desc"):
                        ant["desc"] = info["desc"]
                else:
                    info["qtd_docs"] = qtd_docs_novos
                    resumo_atual[sku] = info

            cur.execute(
                """
                INSERT INTO public.movimentacoes_diarias (
                    cliente_id, data_emissao, ciclo_fechado, resumo_skus, atualizado_em
                )
                VALUES (%s::uuid, %s::date, FALSE, %s::jsonb, now())
                ON CONFLICT (cliente_id, data_emissao, ciclo_fechado) DO UPDATE SET
                    resumo_skus = EXCLUDED.resumo_skus,
                    atualizado_em = now();
                """,
                (cliente_id, data_str, json.dumps(resumo_atual, ensure_ascii=False)),
            )

        # 3. Grava apenas o cabeçalho (chave) dos XMLs na stage leve
        if novas_chaves:
            cur.executemany(
                """
                INSERT INTO public.xmls_processados (cliente_id, chave_nfe, tipo, data_emissao, ciclo_fechado)
                VALUES (%s::uuid, %s, %s, %s::date, FALSE)
                ON CONFLICT (cliente_id, chave_nfe, tipo) DO NOTHING;
                """,
                [(cliente_id, ch, tp, dt) for (ch, tp), dt in novas_chaves.items()],
            )

        conn.commit()


def carregar_movimentacoes_cliente(cliente_id: str) -> pd.DataFrame:
    """
    Lê os registros consolidados em JSONB do ciclo ativo e expande em memória
    no formato tabular compatível com todas as abas do Streamlit.
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT data_emissao::text AS data_emissao, resumo_skus
            FROM public.movimentacoes_diarias
            WHERE cliente_id = %s::uuid
              AND ciclo_fechado = FALSE
            ORDER BY data_emissao;
            """,
            (cliente_id,),
        )
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame()

    linhas_expandidas = []
    for r in rows:
        data_str = r["data_emissao"]
        resumo = r.get("resumo_skus") or {}
        for sku, info in resumo.items():
            desc = str(info.get("desc", ""))
            qtd_docs = int(info.get("qtd_docs", 1))

            ent_un = float(info.get("ent_un", 0.0))
            ent_orig = float(info.get("ent_orig", ent_un))
            val_ent = float(info.get("val_ent", 0.0))
            if ent_un > 0 or ent_orig > 0:
                linhas_expandidas.append(
                    {
                        "Chave_NFe": f"CONSOLIDADO_{data_str}_ENT",
                        "Item": "1",
                        "Tipo": "Entrada",
                        "Modelo": "55",
                        "Data_Emissao": data_str,
                        "Data": data_str,
                        "SKU": str(sku),
                        "Descrição": desc,
                        "Unidade": str(info.get("un_ent", "UN")),
                        "Quantidade_Original_XML": ent_orig,
                        "Fator_Aplicado": float(info.get("fator", 1.0)),
                        "Quantidade": ent_un,
                        "Valor_Unitario": round(val_ent / ent_un, 4) if ent_un > 0 else 0.0,
                        "Valor_Total": val_ent,
                        "Qtd_Docs_Dia": qtd_docs,
                    }
                )

            sai_un = float(info.get("sai_un", 0.0))
            val_sai = float(info.get("val_sai", 0.0))
            if sai_un > 0:
                linhas_expandidas.append(
                    {
                        "Chave_NFe": f"CONSOLIDADO_{data_str}_SAI",
                        "Item": "1",
                        "Tipo": "Saída",
                        "Modelo": "65",
                        "Data_Emissao": data_str,
                        "Data": data_str,
                        "SKU": str(sku),
                        "Descrição": desc,
                        "Unidade": "UN",
                        "Quantidade_Original_XML": sai_un,
                        "Fator_Aplicado": 1.0,
                        "Quantidade": sai_un,
                        "Valor_Unitario": round(val_sai / sai_un, 4) if sai_un > 0 else 0.0,
                        "Valor_Total": val_sai,
                        "Qtd_Docs_Dia": qtd_docs,
                    }
                )

    return pd.DataFrame(linhas_expandidas) if linhas_expandidas else pd.DataFrame()


def listar_chaves_existentes_cliente(cliente_id: str) -> dict[tuple[str, str], bool]:
    """
    Consulta a stage leve xmls_processados para evitar importação duplicada.
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT chave_nfe, tipo, COALESCE(ciclo_fechado, FALSE) AS ciclo_fechado
            FROM public.xmls_processados
            WHERE cliente_id = %s::uuid;
            """,
            (cliente_id,),
        )
        rows = cur.fetchall()
    return {(r["chave_nfe"], r["tipo"]): bool(r["ciclo_fechado"]) for r in rows}


def registrar_fechamento_ciclo_db(cliente_id: str, df_ind: pd.DataFrame, resumo_kpi: dict):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.fechamentos_ciclo (
                cliente_id, dias_periodo, faturamento_total,
                valor_estoque_total, qtd_ruptura, perda_ruptura_total
            )
            VALUES (%s::uuid, %s, %s, %s, %s, %s);
            """,
            (
                cliente_id,
                int(resumo_kpi.get("dias_periodo", 30)),
                float(resumo_kpi.get("faturamento_total", 0.0)),
                float(resumo_kpi.get("valor_estoque_total", 0.0)),
                int(resumo_kpi.get("qtd_ruptura", 0)),
                float(resumo_kpi.get("perda_ruptura_total", 0.0)),
            ),
        )
        for _, r in df_ind.iterrows():
            sku = str(r.get("SKU", "")).strip()
            if not sku or sku.lower() == "nan":
                continue
            saldo_novo = max(0.0, float(pd.to_numeric(r.get("Saldo_Calculado", 0.0), errors="coerce") or 0.0))
            desc = str(r.get("Descrição", "Item sem descrição") or "Item sem descrição").strip()
            cat = str(r.get("Categoria", "Geral") or "Geral").strip()
            marca = str(r.get("Marca", "Sem Marca") or "Sem Marca").strip()
            fator = float(pd.to_numeric(r.get("Fator_Conversao", 1.0), errors="coerce") or 1.0)
            custo = float(pd.to_numeric(r.get("Custo_Unitario", 0.0), errors="coerce") or 0.0)
            preco = float(pd.to_numeric(r.get("Preco_Venda", 0.0), errors="coerce") or 0.0)
            saidas_acum = float(pd.to_numeric(r.get("Saidas_Acumuladas", 0.0), errors="coerce") or 0.0)
            dias_acum = int(pd.to_numeric(r.get("Dias_Disp_Acumulados", 0), errors="coerce") or 0)
            cur.execute(
                """
                INSERT INTO public.produtos (
                    cliente_id, sku, descricao, categoria, marca,
                    fator_conversao, qtd_inicial, saldo_atual,
                    custo_unitario, preco_venda,
                    saidas_acumuladas, dias_disp_acumulados, atualizado_em
                )
                VALUES (%s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (cliente_id, sku) DO UPDATE SET
                    qtd_inicial = EXCLUDED.qtd_inicial,
                    saldo_atual = EXCLUDED.saldo_atual,
                    saidas_acumuladas = EXCLUDED.saidas_acumuladas,
                    dias_disp_acumulados = EXCLUDED.dias_disp_acumulados,
                    atualizado_em = now();
                """,
                (
                    cliente_id,
                    sku,
                    desc,
                    cat,
                    marca,
                    fator,
                    saldo_novo,
                    saldo_novo,
                    custo,
                    preco,
                    saidas_acum,
                    dias_acum,
                ),
            )

        # Limpa os consolidados diários do ciclo encerrado (acumulados já estão em produtos)
        cur.execute(
            """
            DELETE FROM public.movimentacoes_diarias
            WHERE cliente_id = %s::uuid
              AND ciclo_fechado = FALSE;
            """,
            (cliente_id,),
        )
        # Marca os XMLs como ciclo_fechado = TRUE (mantendo apenas a chave para evitar reimportação)
        cur.execute(
            """
            UPDATE public.xmls_processados
            SET ciclo_fechado = TRUE
            WHERE cliente_id = %s::uuid
              AND ciclo_fechado = FALSE;
            """,
            (cliente_id,),
        )
        conn.commit()


def arquivar_movimentacoes_abertas(cliente_id: str):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM public.movimentacoes_diarias
            WHERE cliente_id = %s::uuid
              AND ciclo_fechado = FALSE;
            """,
            (cliente_id,),
        )
        cur.execute(
            """
            UPDATE public.xmls_processados
            SET ciclo_fechado = TRUE
            WHERE cliente_id = %s::uuid
              AND ciclo_fechado = FALSE;
            """,
            (cliente_id,),
        )
        conn.commit()

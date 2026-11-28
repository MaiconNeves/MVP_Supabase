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
    if df_movs is None or df_movs.empty:
        return

    registros = []
    for idx, r in df_movs.iterrows():
        chave_nfe = str(r.get("Chave_NFe", f"SEM_CHAVE_{idx}")).strip()
        num_item = str(r.get("Item", idx + 1)).strip()
        tipo = str(r.get("Tipo", "Saída")).strip()

        # Garante conversão segura para data YYYY-MM-DD
        dt_parsed = pd.to_datetime(r.get("Data_Emissao"), errors="coerce")
        if pd.isna(dt_parsed):
            continue
        data_emissao = dt_parsed.strftime("%Y-%m-%d")

        sku = str(r.get("SKU", "")).strip()
        if not sku or sku.lower() == "nan":
            continue

        registros.append(
            (
                cliente_id,
                chave_nfe,
                num_item,
                tipo,
                str(r.get("Modelo", "55")),
                data_emissao,
                sku,
                str(r.get("Descrição", "") or ""),
                str(r.get("Unidade", "UN") or "UN"),
                float(pd.to_numeric(r.get("Quantidade_Original_XML", r.get("Quantidade", 0.0)), errors="coerce") or 0.0),
                float(pd.to_numeric(r.get("Fator_Aplicado", 1.0), errors="coerce") or 1.0),
                float(pd.to_numeric(r.get("Quantidade", 0.0), errors="coerce") or 0.0),
                float(pd.to_numeric(r.get("Valor_Unitario", 0.0), errors="coerce") or 0.0),
                float(pd.to_numeric(r.get("Valor_Total", 0.0), errors="coerce") or 0.0),
            )
        )

    if not registros:
        return

    sql = """
        INSERT INTO public.movimentacoes (
            cliente_id, chave_nfe, num_item, tipo, modelo,
            data_emissao, sku, descricao, unidade,
            quantidade_original, fator_aplicado, quantidade,
            valor_unitario, valor_total
        )
        VALUES (%s::uuid, %s, %s, %s, %s, %s::date, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (cliente_id, chave_nfe, tipo, num_item) DO UPDATE SET
            fator_aplicado = EXCLUDED.fator_aplicado,
            quantidade = EXCLUDED.quantidade,
            valor_unitario = EXCLUDED.valor_unitario;
    """

    with get_conn() as conn, conn.cursor() as cur:
        cur.executemany(sql, registros)
        conn.commit()


def carregar_movimentacoes_cliente(cliente_id: str) -> pd.DataFrame:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                chave_nfe AS "Chave_NFe",
                num_item AS "Item",
                tipo AS "Tipo",
                modelo AS "Modelo",
                data_emissao::text AS "Data_Emissao",
                data_emissao::text AS "Data",
                sku AS "SKU",
                descricao AS "Descrição",
                unidade AS "Unidade",
                quantidade_original::float AS "Quantidade_Original_XML",
                fator_aplicado::float AS "Fator_Aplicado",
                quantidade::float AS "Quantidade",
                valor_unitario::float AS "Valor_Unitario",
                valor_total::float AS "Valor_Total"
            FROM public.movimentacoes
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE
            ORDER BY data_emissao;
            """,
            (cliente_id,),
        )
        rows = cur.fetchall()
    return pd.DataFrame(rows) if rows else pd.DataFrame()


def listar_chaves_existentes_cliente(cliente_id: str) -> dict[tuple[str, str], bool]:
    """
    Retorna um dicionário {(chave_nfe, tipo): ciclo_fechado} com todas as notas
    já importadas para o cliente (abertas e arquivadas).
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT chave_nfe, tipo, COALESCE(ciclo_fechado, FALSE) AS ciclo_fechado
            FROM public.movimentacoes
            WHERE cliente_id = %s::uuid
            GROUP BY chave_nfe, tipo, COALESCE(ciclo_fechado, FALSE);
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
        # Arquiva as notas do ciclo encerrado para não somarem no próximo ciclo
        cur.execute(
            """
            UPDATE public.movimentacoes
            SET ciclo_fechado = TRUE
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE;
            """,
            (cliente_id,),
        )
        conn.commit()


def arquivar_movimentacoes_abertas(cliente_id: str):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE public.movimentacoes
            SET ciclo_fechado = TRUE
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE;
            """,
            (cliente_id,),
        )
        conn.commit()

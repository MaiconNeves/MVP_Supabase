import json
import pandas as pd
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
import streamlit as st


def get_conn():
    db_url = str(st.secrets.get("DATABASE_URL", "")).strip()
    if not db_url:
        raise RuntimeError("DATABASE_URL não configurada nos Secrets do Streamlit.")
    return psycopg.connect(db_url, row_factory=dict_row, prepare_threshold=None)


# ==============================================================================
# CLIENTES
# ==============================================================================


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


def buscar_cliente_por_cnpj(cnpj: str) -> dict | None:
    cnpj_limpo = "".join(ch for ch in str(cnpj or "") if ch.isdigit())
    if not cnpj_limpo:
        return None
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id::text, nome_loja, cnpj, telefone_whatsapp
            FROM public.clientes
            WHERE regexp_replace(COALESCE(cnpj, ''), '[^0-9]', '', 'g') = %s
            LIMIT 1;
            """,
            (cnpj_limpo,),
        )
        return cur.fetchone()


def criar_ou_atualizar_cliente(nome_loja: str, cnpj: str = "", telefone: str = "") -> str:
    existente = buscar_cliente_por_cnpj(cnpj)
    if existente:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.clientes
                SET nome_loja = COALESCE(NULLIF(%s, ''), nome_loja),
                    telefone_whatsapp = COALESCE(NULLIF(%s, ''), telefone_whatsapp)
                WHERE id = %s::uuid;
                """,
                (nome_loja.strip(), telefone.strip(), existente["id"]),
            )
            conn.commit()
        return existente["id"]
    return criar_cliente(nome_loja, cnpj, telefone)


# ==============================================================================
# PRODUTOS
# ==============================================================================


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


# ==============================================================================
# STAGE LEVE DE DEDUPLICAÇÃO DE XMLS (xmls_processados)
# ==============================================================================


def listar_chaves_existentes_cliente(cliente_id: str) -> dict[tuple[str, str], bool]:
    """
    Retorna {(chave_nfe, tipo): ciclo_fechado} a partir da tabela enxuta xmls_processados.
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


def registrar_chaves_xml_db(cliente_id: str, registros_chaves: list[tuple[str, str, str]]):
    """
    Insere (chave_nfe, tipo, data_emissao) na tabela xmls_processados.
    """
    if not registros_chaves:
        return
    with get_conn() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO public.xmls_processados (cliente_id, chave_nfe, tipo, data_emissao, ciclo_fechado)
            VALUES (%s::uuid, %s, %s, %s::date, FALSE)
            ON CONFLICT (cliente_id, chave_nfe, tipo) DO NOTHING;
            """,
            [(cliente_id, ch, tp, dt) for ch, tp, dt in registros_chaves],
        )
        conn.commit()


# ==============================================================================
# MOVIMENTAÇÕES DIÁRIAS CONSOLIDADAS EM JSONB (movimentacoes_diarias)
# ==============================================================================


def _garantir_estrutura_sku(item_dict: dict | None) -> dict:
    base = dict(item_dict) if isinstance(item_dict, dict) else {}
    return {
        "desc": str(base.get("desc", "") or ""),
        "un_ent": str(base.get("un_ent", "UN") or "UN"),
        "fator": float(base.get("fator", 1.0) or 1.0),
        "ent_orig": float(base.get("ent_orig", 0.0) or 0.0),
        "ent_un": float(base.get("ent_un", 0.0) or 0.0),
        "val_ent": float(base.get("val_ent", 0.0) or 0.0),
        "sai_un": float(base.get("sai_un", 0.0) or 0.0),
        "val_sai": float(base.get("val_sai", 0.0) or 0.0),
        "qtd_docs": int(base.get("qtd_docs", 0) or 0),
        "ajustes": list(base.get("ajustes", [])) if isinstance(base.get("ajustes"), list) else [],
    }


def salvar_movimentacoes_db(cliente_id: str, df_movs: pd.DataFrame):
    """
    Consolida os itens do DataFrame por (Data_Emissao, SKU) em memória e faz merge
    no documento JSONB diário (movimentacoes_diarias), além de registrar as chaves
    fiscais na stage xmls_processados.
    """
    if df_movs is None or df_movs.empty:
        return

    df = df_movs.copy()
    df["dt_norm"] = pd.to_datetime(df.get("Data_Emissao"), errors="coerce").dt.strftime("%Y-%m-%d")
    df = df[df["dt_norm"].notna()].copy()
    if df.empty:
        return

    chaves_para_registrar = set()
    por_dia: dict[str, dict[str, dict]] = {}

    for idx, r in df.iterrows():
        sku = str(r.get("SKU", "")).strip()
        if not sku or sku.lower() == "nan":
            continue

        data_str = str(r["dt_norm"])
        tipo = str(r.get("Tipo", "Saída")).strip()
        modelo = str(r.get("Modelo", "55") or "55").strip()
        chave_nfe = str(r.get("Chave_NFe", f"SEM_CHAVE_{idx}")).strip()
        desc = str(r.get("Descrição", "") or "").strip()
        un = str(r.get("Unidade", "UN") or "UN").strip().upper()
        qtd_orig = float(pd.to_numeric(r.get("Quantidade_Original_XML", r.get("Quantidade", 0.0)), errors="coerce") or 0.0)
        fator = float(pd.to_numeric(r.get("Fator_Aplicado", 1.0), errors="coerce") or 1.0)
        qtd = float(pd.to_numeric(r.get("Quantidade", 0.0), errors="coerce") or 0.0)
        val_tot = float(pd.to_numeric(r.get("Valor_Total", 0.0), errors="coerce") or 0.0)

        if modelo != "AJ" and chave_nfe and not chave_nfe.startswith("SEM_CHAVE_"):
            chaves_para_registrar.add((chave_nfe, tipo, data_str))

        dia_skus = por_dia.setdefault(data_str, {})
        entry = dia_skus.setdefault(sku, _garantir_estrutura_sku(None))
        if desc and not entry["desc"]:
            entry["desc"] = desc

        if modelo == "AJ":
            motivo = str(r.get("Participante", "Ajuste") or "Ajuste").strip()
            entry["ajustes"].append({
                "tipo": tipo,
                "qtd": qtd,
                "motivo": motivo,
                "desc": desc,
            })
        elif tipo == "Entrada":
            if un and un != "UN":
                entry["un_ent"] = un
            entry["fator"] = fator
            entry["ent_orig"] += qtd_orig
            entry["ent_un"] += qtd
            entry["val_ent"] += val_tot
            entry["_docs_set"] = entry.get("_docs_set", set()) | {chave_nfe}
        else:
            entry["sai_un"] += qtd
            entry["val_sai"] += val_tot
            entry["_docs_set"] = entry.get("_docs_set", set()) | {chave_nfe}

    with get_conn() as conn, conn.cursor() as cur:
        for data_str, novos_skus in por_dia.items():
            cur.execute(
                """
                SELECT resumo_skus
                FROM public.movimentacoes_diarias
                WHERE cliente_id = %s::uuid
                  AND data_emissao = %s::date
                  AND ciclo_fechado = FALSE
                FOR UPDATE;
                """,
                (cliente_id, data_str),
            )
            row = cur.fetchone()
            atual_json = row["resumo_skus"] if row and isinstance(row["resumo_skus"], dict) else {}
            if isinstance(atual_json, str):
                atual_json = json.loads(atual_json)

            for sku, novo in novos_skus.items():
                docs_novos = len(novo.pop("_docs_set", set()))
                existente = _garantir_estrutura_sku(atual_json.get(sku))

                if novo["desc"]:
                    existente["desc"] = novo["desc"]
                if novo["un_ent"] and novo["un_ent"] != "UN":
                    existente["un_ent"] = novo["un_ent"]
                if novo["ent_orig"] > 0:
                    existente["fator"] = novo["fator"]

                existente["ent_orig"] = round(existente["ent_orig"] + novo["ent_orig"], 4)
                existente["ent_un"] = round(existente["ent_un"] + novo["ent_un"], 4)
                existente["val_ent"] = round(existente["val_ent"] + novo["val_ent"], 4)
                existente["sai_un"] = round(existente["sai_un"] + novo["sai_un"], 4)
                existente["val_sai"] = round(existente["val_sai"] + novo["val_sai"], 4)
                existente["qtd_docs"] = int(existente["qtd_docs"] + docs_novos)
                existente["ajustes"].extend(novo["ajustes"])

                atual_json[sku] = existente

            cur.execute(
                """
                INSERT INTO public.movimentacoes_diarias (
                    cliente_id, data_emissao, ciclo_fechado, resumo_skus, atualizado_em
                )
                VALUES (%s::uuid, %s::date, FALSE, %s, now())
                ON CONFLICT (cliente_id, data_emissao, ciclo_fechado) DO UPDATE SET
                    resumo_skus = EXCLUDED.resumo_skus,
                    atualizado_em = now();
                """,
                (cliente_id, data_str, Jsonb(atual_json)),
            )

        if chaves_para_registrar:
            cur.executemany(
                """
                INSERT INTO public.xmls_processados (cliente_id, chave_nfe, tipo, data_emissao, ciclo_fechado)
                VALUES (%s::uuid, %s, %s, %s::date, FALSE)
                ON CONFLICT (cliente_id, chave_nfe, tipo) DO NOTHING;
                """,
                [(cliente_id, ch, tp, dt) for ch, tp, dt in chaves_para_registrar],
            )

        conn.commit()


def carregar_movimentacoes_cliente(cliente_id: str) -> pd.DataFrame:
    """
    Lê os registros JSONB de movimentacoes_diarias e reconstrói um DataFrame
    tabular compatível com todas as abas do MVP (Conversão, Indicadores, Kardex e Ajustes).
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT data_emissao::text AS data_emissao, resumo_skus
            FROM public.movimentacoes_diarias
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE
            ORDER BY data_emissao;
            """,
            (cliente_id,),
        )
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame()

    linhas = []
    for r in rows:
        data_str = r["data_emissao"]
        resumo = r["resumo_skus"]
        if isinstance(resumo, str):
            resumo = json.loads(resumo)
        if not isinstance(resumo, dict):
            continue

        for sku, info_raw in resumo.items():
            info = _garantir_estrutura_sku(info_raw)
            desc = info["desc"] or f"Produto {sku}"
            qtd_docs = max(1, int(info["qtd_docs"]))

            if info["ent_un"] > 0 or info["ent_orig"] > 0:
                val_unit_ent = (info["val_ent"] / info["ent_un"]) if info["ent_un"] > 0 else 0.0
                linhas.append(
                    {
                        "Chave_NFe": f"DIA_{data_str}_{sku}_ENT",
                        "Item": "1",
                        "Tipo": "Entrada",
                        "Modelo": "55",
                        "Data_Emissao": data_str,
                        "Data": data_str,
                        "SKU": str(sku),
                        "Descrição": desc,
                        "Unidade": info["un_ent"],
                        "Quantidade_Original_XML": info["ent_orig"],
                        "Fator_Aplicado": info["fator"],
                        "Quantidade": info["ent_un"],
                        "Valor_Unitario": val_unit_ent,
                        "Valor_Total": info["val_ent"],
                        "Qtd_Docs_Dia": qtd_docs,
                        "Participante": "",
                    }
                )

            if info["sai_un"] > 0:
                val_unit_sai = (info["val_sai"] / info["sai_un"]) if info["sai_un"] > 0 else 0.0
                linhas.append(
                    {
                        "Chave_NFe": f"DIA_{data_str}_{sku}_SAI",
                        "Item": "1",
                        "Tipo": "Saída",
                        "Modelo": "65",
                        "Data_Emissao": data_str,
                        "Data": data_str,
                        "SKU": str(sku),
                        "Descrição": desc,
                        "Unidade": "UN",
                        "Quantidade_Original_XML": info["sai_un"],
                        "Fator_Aplicado": 1.0,
                        "Quantidade": info["sai_un"],
                        "Valor_Unitario": val_unit_sai,
                        "Valor_Total": info["val_sai"],
                        "Qtd_Docs_Dia": qtd_docs,
                        "Participante": "",
                    }
                )

            for idx_aj, aj in enumerate(info["ajustes"], start=1):
                linhas.append(
                    {
                        "Chave_NFe": f"AJ_{data_str}_{sku}_{idx_aj}",
                        "Item": str(idx_aj),
                        "Tipo": str(aj.get("tipo", "Saída")),
                        "Modelo": "AJ",
                        "Data_Emissao": data_str,
                        "Data": data_str,
                        "SKU": str(sku),
                        "Descrição": str(aj.get("desc", desc) or desc),
                        "Unidade": "UN",
                        "Quantidade_Original_XML": float(aj.get("qtd", 0.0)),
                        "Fator_Aplicado": 1.0,
                        "Quantidade": float(aj.get("qtd", 0.0)),
                        "Valor_Unitario": 0.0,
                        "Valor_Total": 0.0,
                        "Qtd_Docs_Dia": 1,
                        "Participante": str(aj.get("motivo", "Ajuste")),
                    }
                )

    return pd.DataFrame(linhas) if linhas else pd.DataFrame()


def atualizar_fatores_conversao_db(cliente_id: str, mapa_fatores: dict[str, float]):
    """
    Atualiza o fator de conversão em public.produtos (via UPSERT para garantir
    persistência mesmo para SKUs oriundos apenas de XMLs) e recalcula ent_un
    diretamente dentro do JSONB de movimentacoes_diarias abertas.
    """
    if not cliente_id or not mapa_fatores:
        return 0

    mapa_limpo = {
        str(k).strip(): max(1.0, float(v or 1.0))
        for k, v in mapa_fatores.items()
        if str(k).strip()
    }
    if not mapa_limpo:
        return 0

    with get_conn() as conn, conn.cursor() as cur:
        for sku, fator in mapa_limpo.items():
            cur.execute(
                """
                INSERT INTO public.produtos (
                    cliente_id, sku, descricao, categoria, marca,
                    fator_conversao, qtd_inicial, saldo_atual,
                    custo_unitario, preco_venda, atualizado_em
                )
                VALUES (%s::uuid, %s, 'Item sem descrição', 'Geral', 'Sem Marca', %s, 0.0, 0.0, 0.0, 0.0, now())
                ON CONFLICT (cliente_id, sku) DO UPDATE SET
                    fator_conversao = EXCLUDED.fator_conversao,
                    atualizado_em = now();
                """,
                (cliente_id, sku, fator),
            )

        cur.execute(
            """
            SELECT data_emissao, resumo_skus
            FROM public.movimentacoes_diarias
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE
            FOR UPDATE;
            """,
            (cliente_id,),
        )
        dias = cur.fetchall()

        for d in dias:
            resumo = d["resumo_skus"]
            if isinstance(resumo, str):
                resumo = json.loads(resumo)
            if not isinstance(resumo, dict):
                continue

            alterou = False
            for sku, novo_fator in mapa_limpo.items():
                if sku in resumo:
                    item = _garantir_estrutura_sku(resumo[sku])
                    if item["ent_orig"] > 0 or item["ent_un"] > 0:
                        base_orig = item["ent_orig"] if item["ent_orig"] > 0 else (item["ent_un"] / max(1.0, item["fator"]))
                        item["ent_orig"] = round(base_orig, 4)
                        item["fator"] = novo_fator
                        item["ent_un"] = round(base_orig * novo_fator, 4)
                        resumo[sku] = item
                        alterou = True

            if alterou:
                cur.execute(
                    """
                    UPDATE public.movimentacoes_diarias
                    SET resumo_skus = %s, atualizado_em = now()
                    WHERE cliente_id = %s::uuid
                      AND data_emissao = %s
                      AND COALESCE(ciclo_fechado, FALSE) = FALSE;
                    """,
                    (Jsonb(resumo), cliente_id, d["data_emissao"]),
                )

        conn.commit()
    return len(mapa_limpo)


# ==============================================================================
# FECHAMENTO E RESET DE CICLO (COM TRAVA ATÔMICA E CHAVE ÚNICA)
# ==============================================================================


def contar_movimentacoes_abertas_db(cliente_id: str) -> int:
    """
    Retorna a quantidade de dias com movimentações diárias abertas no banco.
    Útil para a interface verificar se existe algo pendente para encerrar.
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT COUNT(*)::int AS total
            FROM public.movimentacoes_diarias
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE;
            """,
            (cliente_id,),
        )
        row = cur.fetchone()
    return int(row["total"]) if row else 0


def registrar_fechamento_ciclo_db(cliente_id: str, df_ind: pd.DataFrame, resumo_kpi: dict) -> bool:
    """
    Encerra o ciclo de forma atômica e idempotente:
    1. Trava as linhas abertas em public.movimentacoes_diarias com FOR UPDATE.
    2. Se não houver nenhuma movimentação diária aberta (ex: duplo clique ou concorrência),
       aborta sem gravar duplicidade e retorna False.
    3. Verifica também a chave_unica_ciclo caso a coluna exista em public.fechamentos_ciclo.
    4. Grava o histórico, atualiza o saldo inicial dos produtos e limpa as movimentações abertas.
    """
    chave_unica = str(resumo_kpi.get("chave_unica_ciclo", "") or "").strip()

    with get_conn() as conn, conn.cursor() as cur:
        # 1. Bloqueia e verifica se ainda existem movimentações abertas para este cliente
        cur.execute(
            """
            SELECT data_emissao
            FROM public.movimentacoes_diarias
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE
            FOR UPDATE;
            """,
            (cliente_id,),
        )
        movs_abertas = cur.fetchall()

        if not movs_abertas:
            # Já foi encerrado por outra requisição/clique anterior -> evita duplicidade!
            conn.rollback()
            return False

        # 2. Verifica se a tabela fechamentos_ciclo possui a coluna chave_unica_ciclo
        cur.execute(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'fechamentos_ciclo'
              AND column_name = 'chave_unica_ciclo';
            """
        )
        tem_coluna_chave = cur.fetchone() is not None

        if tem_coluna_chave and chave_unica:
            cur.execute(
                """
                SELECT 1
                FROM public.fechamentos_ciclo
                WHERE cliente_id = %s::uuid
                  AND chave_unica_ciclo = %s
                LIMIT 1;
                """,
                (cliente_id, chave_unica),
            )
            if cur.fetchone():
                conn.rollback()
                return False

            cur.execute(
                """
                INSERT INTO public.fechamentos_ciclo (
                    cliente_id, chave_unica_ciclo, dias_periodo, faturamento_total,
                    valor_estoque_total, qtd_ruptura, perda_ruptura_total
                )
                VALUES (%s::uuid, %s, %s, %s, %s, %s, %s);
                """,
                (
                    cliente_id,
                    chave_unica,
                    int(resumo_kpi.get("dias_periodo", 30)),
                    float(resumo_kpi.get("faturamento_total", 0.0)),
                    float(resumo_kpi.get("valor_estoque_total", 0.0)),
                    int(resumo_kpi.get("qtd_ruptura", 0)),
                    float(resumo_kpi.get("perda_ruptura_total", 0.0)),
                ),
            )
        else:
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

        # 3. Atualiza os saldos de fechamento como novo saldo inicial do próximo ciclo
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

        # 4. Remove os documentos JSONB diários do ciclo encerrado para economizar espaço
        cur.execute(
            """
            DELETE FROM public.movimentacoes_diarias
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE;
            """,
            (cliente_id,),
        )

        # 5. Marca as chaves fiscais na stage como pertencentes a ciclo encerrado
        cur.execute(
            """
            UPDATE public.xmls_processados
            SET ciclo_fechado = TRUE
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE;
            """,
            (cliente_id,),
        )

        conn.commit()
        return True


def encerrar_ciclo_e_resetar_movimentacoes_db(cliente_id: str, df_ind: pd.DataFrame, resumo_kpi: dict) -> bool:
    return registrar_fechamento_ciclo_db(cliente_id, df_ind, resumo_kpi)


def arquivar_movimentacoes_abertas(cliente_id: str):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM public.movimentacoes_diarias
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE;
            """,
            (cliente_id,),
        )
        cur.execute(
            """
            UPDATE public.xmls_processados
            SET ciclo_fechado = TRUE
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE;
            """,
            (cliente_id,),
        )
        conn.commit()


# ==============================================================================
# CANCELAMENTO DE CICLO ABERTO (LIMPEZA DE MOVIMENTAÇÕES E LIBERAÇÃO DE XMLS)
# ==============================================================================


def obter_resumo_ciclo_aberto_db(cliente_id: str) -> dict:
    """
    Retorna resumo detalhado das movimentações e XMLs ainda não encerrados
    (ciclo_fechado = FALSE) para exibição na barra lateral e confirmação.
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                COUNT(*)::int AS dias_abertos,
                MIN(data_emissao)::text AS data_inicio,
                MAX(data_emissao)::text AS data_fim
            FROM public.movimentacoes_diarias
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE;
            """,
            (cliente_id,),
        )
        row_mov = cur.fetchone() or {}

        cur.execute(
            """
            SELECT COUNT(*)::int AS total_xmls
            FROM public.xmls_processados
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE;
            """,
            (cliente_id,),
        )
        row_xml = cur.fetchone() or {}

    return {
        "dias_abertos": int(row_mov.get("dias_abertos") or 0),
        "data_inicio": row_mov.get("data_inicio"),
        "data_fim": row_mov.get("data_fim"),
        "total_xmls": int(row_xml.get("total_xmls") or 0),
    }


def cancelar_ciclo_aberto_db(cliente_id: str) -> dict:
    """
    Cancela o ciclo em aberto de forma atômica:
    1. Apaga os registros em public.movimentacoes_diarias com ciclo_fechado = FALSE.
    2. Apaga os registros em public.xmls_processados com ciclo_fechado = FALSE,
       liberando os XMLs daquele período para serem reimportados novamente.
    3. Restaura saldo_atual = qtd_inicial na tabela public.produtos (preservando o
       fechamento do ciclo anterior).
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM public.movimentacoes_diarias
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE;
            """,
            (cliente_id,),
        )
        dias_removidos = cur.rowcount or 0

        cur.execute(
            """
            DELETE FROM public.xmls_processados
            WHERE cliente_id = %s::uuid
              AND COALESCE(ciclo_fechado, FALSE) = FALSE;
            """,
            (cliente_id,),
        )
        xmls_liberados = cur.rowcount or 0

        cur.execute(
            """
            UPDATE public.produtos
            SET saldo_atual = qtd_inicial,
                atualizado_em = now()
            WHERE cliente_id = %s::uuid;
            """,
            (cliente_id,),
        )

        conn.commit()

    return {
        "dias_removidos": int(dias_removidos),
        "xmls_liberados": int(xmls_liberados),
    }

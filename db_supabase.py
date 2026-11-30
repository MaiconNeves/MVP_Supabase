from datetime import datetime
from typing import Dict, List, Optional, Tuple
import json
import pandas as pd
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
import streamlit as st


# ==========================================
# CONEXÃO COM O SUPABASE (POSTGRESQL)
# ==========================================
def get_connection():
    """Retorna conexão ativa com o PostgreSQL do Supabase via st.secrets."""
    db_url = st.secrets["SUPABASE_DB_URL"]
    return psycopg.connect(db_url, row_factory=dict_row, prepare_threshold=None)


def testar_conexao() -> Tuple[bool, str]:
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS ok;")
                row = cur.fetchone()
                if row and row["ok"] == 1:
                    return True, "Conexão com Supabase ativa."
        return False, "Falha desconhecida ao testar conexão."
    except Exception as e:
        return False, f"Erro de conexão com o banco: {e}"


# ==========================================
# FUNÇÕES DE CLIENTES
# ==========================================
def listar_clientes() -> List[Dict]:
    sql = """
        SELECT id, nome_loja, cnpj, telefone_whatsapp, ativo, criado_em
        FROM public.clientes
        WHERE ativo = TRUE
        ORDER BY nome_loja ASC;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchall()


def criar_cliente(
    nome_loja: str, cnpj: Optional[str] = None, telefone: Optional[str] = None
) -> Dict:
    sql = """
        INSERT INTO public.clientes (nome_loja, cnpj, telefone_whatsapp)
        VALUES (%s, %s, %s)
        RETURNING id, nome_loja, cnpj, telefone_whatsapp, ativo, criado_em;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    nome_loja.strip(),
                    cnpj.strip() if cnpj else None,
                    telefone.strip() if telefone else None,
                ),
            )
            conn.commit()
            return cur.fetchone()


# ==========================================
# FUNÇÕES DE PRODUTOS (CATÁLOGO E CONTAGEM)
# ==========================================
def carregar_produtos_cliente(cliente_id: str) -> pd.DataFrame:
    sql = """
        SELECT
            sku AS "SKU",
            descricao AS "Descrição",
            unidade_estoque AS "Unidade",
            fator_conversao AS "Fator_Conversao",
            estoque_inicial AS "Estoque_Inicial",
            data_contagem AS "Data_Contagem",
            custo_unitario AS "Custo_Unitario",
            preco_venda AS "Preco_Venda",
            estoque_minimo AS "Estoque_Minimo",
            saidas_acumuladas AS "Saidas_Acumuladas",
            dias_disp_acumulados AS "Dias_Disp_Acumulados",
            origem_cadastro AS "Origem"
        FROM public.produtos
        WHERE cliente_id = %s
        ORDER BY descricao ASC;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (cliente_id,))
            rows = cur.fetchall()

    if not rows:
        return pd.DataFrame(
            columns=[
                "SKU",
                "Descrição",
                "Unidade",
                "Fator_Conversao",
                "Estoque_Inicial",
                "Data_Contagem",
                "Custo_Unitario",
                "Preco_Venda",
                "Estoque_Minimo",
                "Saidas_Acumuladas",
                "Dias_Disp_Acumulados",
                "Origem",
            ]
        )

    df = pd.DataFrame(rows)
    for col in [
        "Fator_Conversao",
        "Estoque_Inicial",
        "Custo_Unitario",
        "Preco_Venda",
        "Estoque_Minimo",
        "Saidas_Acumuladas",
        "Dias_Disp_Acumulados",
    ]:
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
    df["Fator_Conversao"] = df["Fator_Conversao"].replace(0, 1.0)
    return df


def salvar_produtos_upsert(cliente_id: str, df_produtos: pd.DataFrame) -> int:
    """Insere ou atualiza produtos no Supabase em lote."""
    if df_produtos is None or df_produtos.empty:
        return 0

    sql = """
        INSERT INTO public.produtos (
            cliente_id, sku, descricao, unidade_estoque, fator_conversao,
            estoque_inicial, data_contagem, custo_unitario, preco_venda,
            estoque_minimo, saidas_acumuladas, dias_disp_acumulados,
            origem_cadastro, atualizado_em
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
        ON CONFLICT (cliente_id, sku) DO UPDATE SET
            descricao = EXCLUDED.descricao,
            unidade_estoque = EXCLUDED.unidade_estoque,
            fator_conversao = EXCLUDED.fator_conversao,
            estoque_inicial = EXCLUDED.estoque_inicial,
            data_contagem = COALESCE(EXCLUDED.data_contagem, public.produtos.data_contagem),
            custo_unitario = CASE WHEN EXCLUDED.custo_unitario > 0 THEN EXCLUDED.custo_unitario ELSE public.produtos.custo_unitario END,
            preco_venda = CASE WHEN EXCLUDED.preco_venda > 0 THEN EXCLUDED.preco_venda ELSE public.produtos.preco_venda END,
            estoque_minimo = EXCLUDED.estoque_minimo,
            saidas_acumuladas = GREATEST(EXCLUDED.saidas_acumuladas, public.produtos.saidas_acumuladas),
            dias_disp_acumulados = GREATEST(EXCLUDED.dias_disp_acumulados, public.produtos.dias_disp_acumulados),
            atualizado_em = now();
    """

    registros = []
    for _, row in df_produtos.iterrows():
        sku = str(row.get("SKU", "")).strip()
        if not sku:
            continue

        dt_cont = row.get("Data_Contagem")
        if pd.isna(dt_cont) or str(dt_cont).strip() in ["", "None", "NaT"]:
            dt_cont_val = None
        else:
            dt_cont_val = pd.to_datetime(dt_cont).date()

        registros.append(
            (
                cliente_id,
                sku,
                str(row.get("Descrição", "PRODUTO SEM DESCRIÇÃO")).strip(),
                str(row.get("Unidade", "UN")).strip().upper(),
                float(row.get("Fator_Conversao", 1.0) or 1.0),
                float(row.get("Estoque_Inicial", 0.0) or 0.0),
                dt_cont_val,
                float(row.get("Custo_Unitario", 0.0) or 0.0),
                float(row.get("Preco_Venda", 0.0) or 0.0),
                float(row.get("Estoque_Minimo", 0.0) or 0.0),
                float(row.get("Saidas_Acumuladas", 0.0) or 0.0),
                int(row.get("Dias_Disp_Acumulados", 0) or 0),
                str(row.get("Origem", "MANUAL")).strip(),
            )
        )

    if not registros:
        return 0

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.executemany(sql, registros)
            conn.commit()
    return len(registros)


# ==========================================
# FUNÇÕES DE MOVIMENTAÇÃO CONSOLIDADA (JSONB + STAGE LEVE)
# ==========================================
def listar_chaves_existentes_cliente(cliente_id: str) -> set:
    """Retorna chaves já importadas da tabela leve xmls_processados para evitar duplicidade."""
    sql = """
        SELECT DISTINCT chave_nfe, tipo
        FROM public.xmls_processados
        WHERE cliente_id = %s;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (cliente_id,))
            rows = cur.fetchall()
    return {f"{r['chave_nfe']}_{r['tipo']}" for r in rows}


def carregar_movimentacoes_cliente(
    cliente_id: str, apenas_ciclo_aberto: bool = True
) -> pd.DataFrame:
    """
    Lê os registros consolidados por dia (JSONB) da tabela movimentacoes_diarias
    e expande em memória no formato DataFrame compatível com todas as abas.
    """
    sql = """
        SELECT data_emissao, resumo_skus
        FROM public.movimentacoes_diarias
        WHERE cliente_id = %s
    """
    if apenas_ciclo_aberto:
        sql += " AND ciclo_fechado = FALSE"
    sql += " ORDER BY data_emissao ASC;"

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (cliente_id,))
            rows = cur.fetchall()

    colunas_padrao = [
        "Data_Emissao",
        "Data",
        "Chave_NFe",
        "Tipo",
        "SKU",
        "Descrição",
        "Unidade_Original",
        "Fator_Aplicado",
        "Qtd_Original",
        "Qtd",
        "Valor_Unitario",
        "Valor_Total",
        "Qtd_Docs_Dia",
    ]

    if not rows:
        return pd.DataFrame(columns=colunas_padrao)

    linhas_expandidas = []
    for r in rows:
        dt_str = str(r["data_emissao"])
        resumo = r["resumo_skus"] or {}
        if isinstance(resumo, str):
            resumo = json.loads(resumo)

        for sku, dados in resumo.items():
            desc = dados.get("desc", "ITEM SEM DESCRIÇÃO")
            un_ent = dados.get("un_ent", "UN")
            fator = float(dados.get("fator", 1.0) or 1.0)
            ent_orig = float(dados.get("ent_orig", 0.0) or 0.0)
            ent_un = float(dados.get("ent_un", 0.0) or 0.0)
            val_ent = float(dados.get("val_ent", 0.0) or 0.0)
            sai_un = float(dados.get("sai_un", 0.0) or 0.0)
            val_sai = float(dados.get("val_sai", 0.0) or 0.0)
            qtd_docs = int(dados.get("qtd_docs", 1) or 1)

            if ent_un > 0 or ent_orig > 0:
                v_unit_ent = (val_ent / ent_un) if ent_un > 0 else 0.0
                linhas_expandidas.append(
                    {
                        "Data_Emissao": dt_str,
                        "Data": dt_str,
                        "Chave_NFe": f"DIA_{dt_str}_{sku}_ENT",
                        "Tipo": "Entrada",
                        "SKU": sku,
                        "Descrição": desc,
                        "Unidade_Original": un_ent,
                        "Fator_Aplicado": fator,
                        "Qtd_Original": ent_orig if ent_orig > 0 else ent_un,
                        "Qtd": ent_un,
                        "Valor_Unitario": v_unit_ent,
                        "Valor_Total": val_ent,
                        "Qtd_Docs_Dia": qtd_docs,
                    }
                )

            if sai_un > 0:
                v_unit_sai = (val_sai / sai_un) if sai_un > 0 else 0.0
                linhas_expandidas.append(
                    {
                        "Data_Emissao": dt_str,
                        "Data": dt_str,
                        "Chave_NFe": f"DIA_{dt_str}_{sku}_SAI",
                        "Tipo": "Saída",
                        "SKU": sku,
                        "Descrição": desc,
                        "Unidade_Original": "UN",
                        "Fator_Aplicado": 1.0,
                        "Qtd_Original": sai_un,
                        "Qtd": sai_un,
                        "Valor_Unitario": v_unit_sai,
                        "Valor_Total": val_sai,
                        "Qtd_Docs_Dia": qtd_docs,
                    }
                )

            for idx_aj, aj in enumerate(dados.get("ajustes", [])):
                q_aj = float(aj.get("qtd", 0.0) or 0.0)
                if q_aj > 0:
                    linhas_expandidas.append(
                        {
                            "Data_Emissao": dt_str,
                            "Data": dt_str,
                            "Chave_NFe": f"AJUSTE_{dt_str}_{sku}_{idx_aj}",
                            "Tipo": aj.get("tipo", "Saída"),
                            "SKU": sku,
                            "Descrição": f"{desc} ({aj.get('motivo', 'Ajuste')})",
                            "Unidade_Original": "UN",
                            "Fator_Aplicado": 1.0,
                            "Qtd_Original": q_aj,
                            "Qtd": q_aj,
                            "Valor_Unitario": 0.0,
                            "Valor_Total": 0.0,
                            "Qtd_Docs_Dia": 1,
                        }
                    )

    if not linhas_expandidas:
        return pd.DataFrame(columns=colunas_padrao)

    df = pd.DataFrame(linhas_expandidas)
    for col in ["Fator_Aplicado", "Qtd_Original", "Qtd", "Valor_Unitario", "Valor_Total"]:
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
    return df


def salvar_movimentacoes_db(
    cliente_id: str, df_movs: pd.DataFrame, ignorar_duplicadas: bool = True
) -> int:
    """
    Filtra notas inéditas via xmls_processados (stage leve) e consolida
    todos os itens por Data + SKU dentro do JSONB de movimentacoes_diarias.
    """
    if df_movs is None or df_movs.empty:
        return 0

    chaves_existentes = (
        listar_chaves_existentes_cliente(cliente_id) if ignorar_duplicadas else set()
    )

    novas_chaves_xml = {}
    agrupado_por_dia: Dict[str, Dict] = {}
    docs_por_dia_sku: Dict[Tuple[str, str], set] = {}
    itens_processados = 0

    for _, row in df_movs.iterrows():
        chave = str(row.get("Chave_NFe", "")).strip()
        tipo = str(row.get("Tipo", "")).strip()
        sku = str(row.get("SKU", "")).strip()
        if not chave or not tipo or not sku:
            continue

        # Ignora registros sintéticos já vindos de uma leitura anterior do JSONB
        if chave.startswith("DIA_") or chave.startswith("AJUSTE_"):
            continue

        id_unico = f"{chave}_{tipo}"
        if ignorar_duplicadas and id_unico in chaves_existentes:
            continue

        dt_raw = row.get("Data_Emissao") or row.get("Data")
        try:
            dt_emissao = pd.to_datetime(dt_raw).date()
        except Exception:
            dt_emissao = datetime.now().date()
        dt_str = str(dt_emissao)

        # Registra chave para a stage leve de controle (apenas XMLs reais)
        if not chave.startswith("MANUAL"):
            novas_chaves_xml[(chave, tipo)] = dt_emissao

        if dt_str not in agrupado_por_dia:
            agrupado_por_dia[dt_str] = {}

        if sku not in agrupado_por_dia[dt_str]:
            agrupado_por_dia[dt_str][sku] = {
                "desc": str(row.get("Descrição", "ITEM SEM DESCRIÇÃO")).strip(),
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

        item_json = agrupado_por_dia[dt_str][sku]
        qtd = float(row.get("Qtd", 0.0) or 0.0)
        qtd_orig = float(row.get("Qtd_Original", qtd) or qtd)
        v_tot = float(row.get("Valor_Total", 0.0) or 0.0)
        fator = float(row.get("Fator_Aplicado", 1.0) or 1.0)
        un_orig = str(row.get("Unidade_Original", "UN")).strip().upper()

        if chave.startswith("MANUAL"):
            item_json["ajustes"].append(
                {
                    "tipo": tipo,
                    "qtd": qtd,
                    "motivo": str(row.get("Descrição", "Ajuste Manual")).strip(),
                }
            )
        elif tipo == "Entrada":
            item_json["un_ent"] = un_orig
            item_json["fator"] = fator
            item_json["ent_orig"] += qtd_orig
            item_json["ent_un"] += qtd
            item_json["val_ent"] += v_tot
        else:
            item_json["sai_un"] += qtd
            item_json["val_sai"] += v_tot

        docs_por_dia_sku.setdefault((dt_str, sku), set()).add(chave)
        itens_processados += 1

    if itens_processados == 0:
        return 0

    for (dt_str, sku), chaves_set in docs_por_dia_sku.items():
        agrupado_por_dia[dt_str][sku]["qtd_docs"] = len(chaves_set)

    with get_connection() as conn:
        with conn.cursor() as cur:
            # 1. Grava as chaves únicas na stage leve xmls_processados
            if novas_chaves_xml:
                sql_xml = """
                    INSERT INTO public.xmls_processados (cliente_id, chave_nfe, tipo, data_emissao)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (cliente_id, chave_nfe, tipo) DO NOTHING;
                """
                regs_xml = [
                    (cliente_id, ch, tp, dt)
                    for (ch, tp), dt in novas_chaves_xml.items()
                ]
                cur.executemany(sql_xml, regs_xml)

            # 2. Faz merge dia a dia no JSONB de movimentacoes_diarias
            for dt_str, novos_skus in agrupado_por_dia.items():
                cur.execute(
                    """
                    SELECT resumo_skus FROM public.movimentacoes_diarias
                    WHERE cliente_id = %s AND data_emissao = %s AND ciclo_fechado = FALSE
                    FOR UPDATE;
                    """,
                    (cliente_id, dt_str),
                )
                row_db = cur.fetchone()
                atual_json = (row_db["resumo_skus"] if row_db else {}) or {}
                if isinstance(atual_json, str):
                    atual_json = json.loads(atual_json)

                for sku, novo in novos_skus.items():
                    if sku not in atual_json:
                        atual_json[sku] = novo
                    else:
                        existente = atual_json[sku]
                        if novo["ent_orig"] > 0 or novo["ent_un"] > 0:
                            existente["un_ent"] = novo["un_ent"]
                            existente["fator"] = novo["fator"]
                            existente["ent_orig"] = float(existente.get("ent_orig", 0)) + novo["ent_orig"]
                            existente["ent_un"] = float(existente.get("ent_un", 0)) + novo["ent_un"]
                            existente["val_ent"] = float(existente.get("val_ent", 0)) + novo["val_ent"]
                        if novo["sai_un"] > 0:
                            existente["sai_un"] = float(existente.get("sai_un", 0)) + novo["sai_un"]
                            existente["val_sai"] = float(existente.get("val_sai", 0)) + novo["val_sai"]
                        existente["qtd_docs"] = int(existente.get("qtd_docs", 0)) + novo["qtd_docs"]
                        if novo.get("ajustes"):
                            existente.setdefault("ajustes", []).extend(novo["ajustes"])

                cur.execute(
                    """
                    INSERT INTO public.movimentacoes_diarias (
                        cliente_id, data_emissao, ciclo_fechado, resumo_skus, atualizado_em
                    )
                    VALUES (%s, %s, FALSE, %s, now())
                    ON CONFLICT (cliente_id, data_emissao, ciclo_fechado) DO UPDATE SET
                        resumo_skus = EXCLUDED.resumo_skus,
                        atualizado_em = now();
                    """,
                    (cliente_id, dt_str, Jsonb(atual_json)),
                )
            conn.commit()

    return itens_processados


def atualizar_fatores_conversao_db(cliente_id: str, df_produtos: pd.DataFrame) -> None:
    """
    Atualiza fatores na tabela produtos e recalcula imediatamente ent_un
    diretamente dentro do JSONB de movimentacoes_diarias usando ent_orig.
    """
    if df_produtos is None or df_produtos.empty:
        return

    fatores_map = {}
    with get_connection() as conn:
        with conn.cursor() as cur:
            for _, row in df_produtos.iterrows():
                sku = str(row.get("SKU", "")).strip()
                fator = float(row.get("Fator_Conversao", 1.0) or 1.0)
                if not sku or fator <= 0:
                    continue
                fatores_map[sku] = fator

                cur.execute(
                    """
                    UPDATE public.produtos
                    SET fator_conversao = %s, atualizado_em = now()
                    WHERE cliente_id = %s AND sku = %s;
                    """,
                    (fator, cliente_id, sku),
                )

            # Atualiza o JSONB dos dias abertos onde os SKUs modificados aparecem
            cur.execute(
                """
                SELECT data_emissao, resumo_skus
                FROM public.movimentacoes_diarias
                WHERE cliente_id = %s AND ciclo_fechado = FALSE
                FOR UPDATE;
                """,
                (cliente_id,),
            )
            dias_abertos = cur.fetchall()

            for dia in dias_abertos:
                resumo = dia["resumo_skus"] or {}
                if isinstance(resumo, str):
                    resumo = json.loads(resumo)
                alterado = False

                for sku, novo_fator in fatores_map.items():
                    if sku in resumo:
                        item = resumo[sku]
                        ent_orig = float(item.get("ent_orig", 0.0) or 0.0)
                        if ent_orig > 0:
                            item["fator"] = novo_fator
                            item["ent_un"] = ent_orig * novo_fator
                            alterado = True

                if alterado:
                    cur.execute(
                        """
                        UPDATE public.movimentacoes_diarias
                        SET resumo_skus = %s, atualizado_em = now()
                        WHERE cliente_id = %s AND data_emissao = %s AND ciclo_fechado = FALSE;
                        """,
                        (Jsonb(resumo), cliente_id, dia["data_emissao"]),
                    )

            conn.commit()


# ==========================================
# FECHAMENTO DE CICLO E SNAPSHOT DE INDICADORES
# ==========================================
def encerrar_ciclo_e_resetar_movimentacoes_db(
    cliente_id: str,
    df_indicadores: pd.DataFrame,
    data_fechamento: str,
) -> Tuple[bool, str]:
    """
    1. Grava o histórico consolidado em ciclos_fechados.
    2. Atualiza produtos com o novo estoque inicial e os acumulados para Média Móvel.
    3. Deleta os registros consolidados de movimentacoes_diarias (ciclo encerrado)
       e limpa xmls_processados antigos (> 90 dias) para manter o banco enxuto.
    """
    if df_indicadores is None or df_indicadores.empty:
        return False, "Sem dados de indicadores para encerrar o ciclo."

    try:
        dt_fech = pd.to_datetime(data_fechamento).date()
        resumo_lista = []
        for _, r in df_indicadores.iterrows():
            resumo_lista.append(
                {
                    "sku": str(r.get("SKU", "")),
                    "descricao": str(r.get("Descrição", "")),
                    "estoque_final": float(r.get("Estoque_Final", 0.0)),
                    "saidas_ciclo": float(r.get("Saidas_Total", 0.0)),
                    "dias_ruptura": int(r.get("Dias_Ruptura", 0)),
                    "gmv_perdido": float(r.get("GMV_Perdido", 0.0)),
                    "status": str(r.get("Status_Ruptura", "")),
                }
            )

        gmv_total_perdido = float(
            df_indicadores.get("GMV_Perdido", pd.Series([0])).sum()
        )
        total_rupturas = int(
            (df_indicadores.get("Dias_Ruptura", pd.Series([0])) > 0).sum()
        )

        with get_connection() as conn:
            with conn.cursor() as cur:
                # 1. Salva snapshot do ciclo
                cur.execute(
                    """
                    INSERT INTO public.ciclos_fechados (
                        cliente_id, data_fechamento, total_skus,
                        total_rupturas, gmv_perdido_total, resumo_json
                    )
                    VALUES (%s, %s, %s, %s, %s, %s);
                    """,
                    (
                        cliente_id,
                        dt_fech,
                        len(df_indicadores),
                        total_rupturas,
                        gmv_total_perdido,
                        Jsonb(resumo_lista),
                    ),
                )

                # 2. Atualiza estoque inicial e acumulados na tabela produtos
                for _, r in df_indicadores.iterrows():
                    sku = str(r.get("SKU", "")).strip()
                    if not sku:
                        continue
                    est_final = float(r.get("Estoque_Final", 0.0) or 0.0)
                    sai_ciclo = float(r.get("Saidas_Total", 0.0) or 0.0)
                    dias_disp = int(r.get("Dias_Com_Estoque", 0) or 0)

                    cur.execute(
                        """
                        UPDATE public.produtos
                        SET
                            estoque_inicial = %s,
                            data_contagem = %s,
                            saidas_acumuladas = COALESCE(saidas_acumuladas, 0) + %s,
                            dias_disp_acumulados = COALESCE(dias_disp_acumulados, 0) + %s,
                            atualizado_em = now()
                        WHERE cliente_id = %s AND sku = %s;
                        """,
                        (est_final, dt_fech, sai_ciclo, dias_disp, cliente_id, sku),
                    )

                # 3. Remove as movimentações diárias consolidadas do ciclo encerrado
                cur.execute(
                    """
                    DELETE FROM public.movimentacoes_diarias
                    WHERE cliente_id = %s AND ciclo_fechado = FALSE;
                    """,
                    (cliente_id,),
                )

                # 4. Limpa chaves de XML com mais de 90 dias da stage leve
                cur.execute(
                    """
                    DELETE FROM public.xmls_processados
                    WHERE cliente_id = %s AND data_emissao < (%s - INTERVAL '90 days');
                    """,
                    (cliente_id, dt_fech),
                )

                conn.commit()
        return (
            True,
            "Ciclo encerrado! Saldos atualizados e histórico diário consolidado limpo com sucesso.",
        )
    except Exception as e:
        return False, f"Erro ao encerrar ciclo no banco: {e}"


def listar_ciclos_fechados(cliente_id: str) -> List[Dict]:
    sql = """
        SELECT id, data_fechamento, total_skus, total_rupturas, gmv_perdido_total, criado_em
        FROM public.ciclos_fechados
        WHERE cliente_id = %s
        ORDER BY data_fechamento DESC, criado_em DESC;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (cliente_id,))
            return cur.fetchall()

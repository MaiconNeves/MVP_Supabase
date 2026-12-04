from datetime import datetime
import unicodedata
import xml.etree.ElementTree as ET
import pandas as pd
import streamlit as st
from db_supabase import (
    salvar_produtos_upsert,
    salvar_movimentacoes_db,
    listar_chaves_existentes_cliente,
)


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _find_child(elem, tag_name: str):
    if elem is None:
        return None
    for child in elem:
        if _strip_ns(child.tag) == tag_name:
            return child
    return None


def _get_text(elem, tag_name: str, default: str = "") -> str:
    child = _find_child(elem, tag_name)
    if child is not None and child.text:
        return child.text.strip()
    return default


def _normalizar_texto_coluna(nome: str) -> str:
    texto = unicodedata.normalize("NFKD", str(nome)).encode("ASCII", "ignore").decode("ASCII")
    return texto.strip().lower()


def _normalizar_codigo(valor: str) -> str:
    if valor is None:
        return ""
    texto = str(valor).strip().upper()
    if not texto or texto == "SEM GTIN":
        return ""
    return texto.lstrip("0") or texto


def _converter_numero(serie: pd.Series) -> pd.Series:
    def _parse(val):
        if pd.isna(val):
            return 0.0
        if isinstance(val, (int, float)):
            return float(val)
        s = str(val).strip()
        if not s:
            return 0.0
        if "," in s and "." in s:
            s = s.replace(".", "").replace(",", ".")
        elif "," in s:
            s = s.replace(",", ".")
        try:
            return float(s)
        except ValueError:
            return 0.0

    return serie.apply(_parse)


def _padronizar_colunas_base(df: pd.DataFrame, origem: str) -> tuple[pd.DataFrame, str]:
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]
    mapa_norm = {_normalizar_texto_coluna(c): c for c in df.columns}

    if "SKU" not in df.columns:
        candidatos_sku = ["sku", "ean", "codigo", "sku / ean", "cod", "cprod", "cean"]
        col_sku = next((mapa_norm[k] for k in candidatos_sku if k in mapa_norm), None)
        if col_sku is None and len(df.columns) > 0:
            col_sku = df.columns[0]
        if col_sku:
            df = df.rename(columns={col_sku: "SKU"})

    df["SKU"] = df["SKU"].astype(str).str.strip()

    candidatos_desc = ["descricao", "produto", "nome", "item", "xprod"]
    col_desc = next((mapa_norm[k] for k in candidatos_desc if k in mapa_norm), None)
    if col_desc and col_desc != "Descrição":
        df = df.rename(columns={col_desc: "Descrição"})
    if "Descrição" not in df.columns:
        df["Descrição"] = "Item sem descrição"
    df["Descrição"] = df["Descrição"].fillna("Item sem descrição").astype(str).str.strip()

    candidatos_cat = ["categoria", "categoria / setor", "setor", "departamento", "grupo", "linha"]
    col_cat = next((mapa_norm[k] for k in candidatos_cat if k in mapa_norm), None)
    if col_cat and col_cat != "Categoria":
        df = df.rename(columns={col_cat: "Categoria"})
    if "Categoria" not in df.columns:
        df["Categoria"] = "Geral"
    df["Categoria"] = df["Categoria"].fillna("Geral").astype(str).str.strip()

    candidatos_marca = ["marca", "fabricante", "brand", "fornecedor"]
    col_marca = next((mapa_norm[k] for k in candidatos_marca if k in mapa_norm), None)
    if col_marca and col_marca != "Marca":
        df = df.rename(columns={col_marca: "Marca"})
    if "Marca" not in df.columns:
        df["Marca"] = "Sem Marca"
    df["Marca"] = df["Marca"].fillna("Sem Marca").astype(str).str.strip()

    candidatos_fator = ["fator_conversao", "fator conversao", "fator", "embalagem", "qtd_emb", "multiplicador"]
    col_fator = next((mapa_norm[k] for k in candidatos_fator if k in mapa_norm), None)
    if col_fator and col_fator != "Fator_Conversao":
        df = df.rename(columns={col_fator: "Fator_Conversao"})

    if "Fator_Conversao" in df.columns:
        fatores = _converter_numero(df["Fator_Conversao"])
        df["Fator_Conversao"] = fatores.where(fatores > 0, 1.0)
    else:
        df["Fator_Conversao"] = 1.0

    nome_alvo_qtd = "Qtd Inicial"
    if nome_alvo_qtd not in df.columns:
        candidatos_qtd = ["qtd fisica", "qtd inicial", "qtd_inicial", "quantidade", "qtd", "saldo", "estoque"]
        col_qtd = next((mapa_norm[k] for k in candidatos_qtd if k in mapa_norm), None)
        if col_qtd:
            df = df.rename(columns={col_qtd: nome_alvo_qtd})
        else:
            df[nome_alvo_qtd] = 0.0

    df[nome_alvo_qtd] = _converter_numero(df[nome_alvo_qtd])
    return df, nome_alvo_qtd


def _extrair_chaves_item(prod_elem) -> list[str]:
    candidatos = []
    for tag in ("cProd", "cEAN", "cEANTrib"):
        bruto = _get_text(prod_elem, tag)
        if bruto and bruto.upper() != "SEM GTIN":
            candidatos.append(bruto)
            norm = _normalizar_codigo(bruto)
            if norm and norm not in candidatos:
                candidatos.append(norm)
    return candidatos


def processar_arquivo_xml(arquivo_xml, codigos_monitorados_map: dict, cnpj_loja: str = ""):
    movimentacoes = []
    try:
        arquivo_xml.seek(0)
        conteudo = arquivo_xml.read()
        root = ET.fromstring(conteudo)
    except Exception as e:
        return [], f"Erro ao ler XML '{arquivo_xml.name}': {e}"

    inf_nfe = None
    for elem in root.iter():
        if _strip_ns(elem.tag) == "infNFe":
            inf_nfe = elem
            break

    if inf_nfe is None:
        return [], None

    chave_nfe = inf_nfe.attrib.get("Id", "").replace("NFe", "").strip() or arquivo_xml.name
    ide = _find_child(inf_nfe, "ide")
    emit = _find_child(inf_nfe, "emit")
    dest = _find_child(inf_nfe, "dest")

    modelo = _get_text(ide, "mod")
    tp_nf = _get_text(ide, "tpNF")
    fin_nfe = _get_text(ide, "finNFe")

    dh_emi_bruta = _get_text(ide, "dhEmi") or _get_text(ide, "dEmi")
    data_emissao = dh_emi_bruta[:10] if len(dh_emi_bruta) >= 10 else datetime.now().strftime("%Y-%m-%d")

    cnpj_emit = "".join(filter(str.isdigit, _get_text(emit, "CNPJ")))
    cnpj_dest = "".join(filter(str.isdigit, _get_text(dest, "CNPJ")))
    cnpj_loja_limpo = "".join(filter(str.isdigit, cnpj_loja))

    if cnpj_loja_limpo:
        if cnpj_dest == cnpj_loja_limpo and cnpj_emit != cnpj_loja_limpo:
            tipo_mov = "Entrada"
        elif cnpj_emit == cnpj_loja_limpo:
            tipo_mov = "Entrada" if tp_nf == "0" or fin_nfe == "4" else "Saída"
        else:
            tipo_mov = "Entrada" if (modelo == "55" and tp_nf == "1") else "Saída"
    else:
        if modelo == "65":
            tipo_mov = "Entrada" if fin_nfe == "4" else "Saída"
        else:
            tipo_mov = "Entrada"

    for idx_det, elem in enumerate(inf_nfe, start=1):
        if _strip_ns(elem.tag) != "det":
            continue

        prod = _find_child(elem, "prod")
        if prod is None:
            continue

        chave_original_encontrada = None
        for candidato in _extrair_chaves_item(prod):
            if candidato in codigos_monitorados_map:
                chave_original_encontrada = codigos_monitorados_map[candidato]
                break

        if not chave_original_encontrada:
            continue

        qtd = float(_get_text(prod, "qCom", "0").replace(",", ".") or 0.0)
        valor_unit = float(_get_text(prod, "vUnCom", "0").replace(",", ".") or 0.0)
        valor_total = float(_get_text(prod, "vProd", "0").replace(",", ".") or 0.0)

        movimentacoes.append(
            {
                "Chave_NFe": chave_nfe,
                "Item": elem.attrib.get("nItem", str(idx_det)),
                "Modelo": modelo or "55",
                "SKU": chave_original_encontrada,
                "Tipo": tipo_mov,
                "Data_Emissao": data_emissao,
                "Unidade": _get_text(prod, "uCom", "UN"),
                "Quantidade": qtd,
                "Valor_Unitario": valor_unit,
                "Valor_Total": valor_total,
            }
        )

    return movimentacoes, None


def renderizar_aba_entradas_saidas():
    st.header("📄 Cruzamento Avulso de SKUs Monitorados x XMLs")

    df_base = st.session_state.get("df_xml_consolidado", pd.DataFrame())
    if df_base.empty:
        st.info("Carregue uma base na Etapa 1 ou colete itens na aba de Coleta primeiro.")
        return

    df_base, col_qtd_inicial = _padronizar_colunas_base(df_base, origem="ponto_partida")
    cnpj_loja = st.text_input("CNPJ da Loja (opcional):", key="cnpj_aba_es")
    arquivos_xml = st.file_uploader("Selecione arquivos .XML", type=["xml"], accept_multiple_files=True, key="up_xml_es")

    if arquivos_xml and st.button("⚙️ Cruzar e Salvar no Supabase", type="primary", use_container_width=True):
        cliente_id = st.session_state.get("cliente_id_ativo")
        chaves_existentes = listar_chaves_existentes_cliente(cliente_id) if cliente_id else {}

        codigos_map = {}
        for sku_val in df_base["SKU"].astype(str):
            sku_limpo = sku_val.strip()
            codigos_map[sku_limpo] = sku_limpo
            norm = _normalizar_codigo(sku_limpo)
            if norm:
                codigos_map[norm] = sku_limpo

        todas_movs = []
        ignorados_dup = 0
        for arq in arquivos_xml:
            movs, _ = processar_arquivo_xml(arq, codigos_map, cnpj_loja)
            if movs:
                chave_doc = movs[0]["Chave_NFe"]
                tipo_doc = movs[0]["Tipo"]
                if (chave_doc, tipo_doc) in chaves_existentes:
                    ignorados_dup += 1
                    continue
                chaves_existentes[(chave_doc, tipo_doc)] = False
                todas_movs.extend(movs)

        df_movs = pd.DataFrame(todas_movs)
        if not df_movs.empty:
            mapa_meta = df_base.drop_duplicates(subset=["SKU"]).set_index("SKU")[["Descrição", "Fator_Conversao"]].to_dict("index")
            df_movs["Descrição"] = df_movs["SKU"].map(lambda s: mapa_meta.get(s, {}).get("Descrição", ""))
            df_movs["Quantidade_Original_XML"] = df_movs["Quantidade"]
            df_movs["Fator_Aplicado"] = df_movs.apply(
                lambda r: mapa_meta.get(r["SKU"], {}).get("Fator_Conversao", 1.0) if r["Tipo"] == "Entrada" else 1.0,
                axis=1,
            )
            df_movs["Quantidade"] = df_movs["Quantidade_Original_XML"] * df_movs["Fator_Aplicado"]

            movs_anteriores = st.session_state.get("df_movs_detalhadas", pd.DataFrame())
            if movs_anteriores is not None and not movs_anteriores.empty:
                df_movs_total = pd.concat([movs_anteriores, df_movs], ignore_index=True)
            else:
                df_movs_total = df_movs.copy()
            st.session_state["df_movs_detalhadas"] = df_movs_total
            st.session_state["df_xml_consolidado"] = df_base

            for chave_cache in [
                "backup_consolidado_original",
                "backup_movs_original",
                "mapa_sugestoes_iniciais",
                "_Backup_Consolidado_Original",
                "_Backup_Movs_Original",
            ]:
                st.session_state.pop(chave_cache, None)

            if cliente_id:
                salvar_movimentacoes_db(cliente_id, df_movs)
                salvar_produtos_upsert(cliente_id, df_base)

            msg_extra = f" ({ignorados_dup} XML(s) duplicado(s) ignorado(s))" if ignorados_dup else ""
            st.success(f"{len(df_movs)} movimentação(ões) consolidada(s) em JSONB no Supabase!{msg_extra}")
            st.dataframe(df_movs, use_container_width=True, hide_index=True)
        elif ignorados_dup > 0:
            st.warning(f"Todos os {ignorados_dup} XML(s) enviados já foram processados anteriormente.")
        else:
            st.warning("Nenhuma movimentação correspondente encontrada nos XMLs.")

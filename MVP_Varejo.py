import io
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
import pandas as pd
import streamlit as st

from aba_conversao import renderizar_aba_conversao
from aba_indicadores import renderizar_aba_indicadores
from aba_whatsapp_db import renderizar_aba_fechamento
from db_supabase import (
    arquivar_movimentacoes_abertas,
    cancelar_ciclo_aberto_db,
    listar_clientes,
    criar_cliente,
    carregar_produtos_cliente,
    carregar_movimentacoes_cliente,
    listar_chaves_existentes_cliente,
    obter_resumo_ciclo_aberto_db,
    salvar_produtos_upsert,
    salvar_movimentacoes_db,
)

try:
    from aba_coleta import renderizar_aba_coleta
    TEM_ABA_COLETA = True
except Exception:
    TEM_ABA_COLETA = False

try:
    from aba_entradas_saidas import renderizar_aba_entradas_saidas
    TEM_ABA_ENTRADAS_SAIDAS = True
except Exception:
    TEM_ABA_ENTRADAS_SAIDAS = False


st.set_page_config(
    page_title="Varejo Inteligente | Copiloto de Compras e Estoque",
    page_icon="🛒",
    layout="wide",
    initial_sidebar_state="expanded",
)


def _limpar_cache_conversao():
    """Remove os caches temporários da aba de conversão para forçar recálculo atualizado."""
    for k_bak in [
        "_Backup_Movs_Original",
        "_Backup_Consolidado_Original",
        "backup_movs_original",
        "backup_consolidado_original",
        "mapa_sugestoes_iniciais",
    ]:
        st.session_state.pop(k_bak, None)


def _inicializar_estado():
    """Garante que todas as chaves necessárias existam no st.session_state."""
    defaults = {
        "cliente_id_ativo": None,
        "ponto_partida": None,
        "df_xml_consolidado": pd.DataFrame(),
        "df_movs_detalhadas": pd.DataFrame(),
        "chaves_xml_lidas": set(),
        "xml_uploader_iteracao": 0,
        "ciclo_encerrado_flag": False,
    }
    for chave, valor in defaults.items():
        if chave not in st.session_state:
            st.session_state[chave] = valor


def _carregar_dados_cliente_na_sessao(cliente_id: str):
    """Hidrata o st.session_state com os dados persistidos no Supabase para o cliente ativo."""
    _limpar_cache_conversao()
    st.session_state.pop("df_indicadores_calculados", None)

    st.session_state["itens_coletados"] = {}
    df_prod = carregar_produtos_cliente(cliente_id)
    df_movs = carregar_movimentacoes_cliente(cliente_id)

    st.session_state["df_movs_detalhadas"] = df_movs
    if not df_movs.empty and "Chave_NFe" in df_movs.columns and "Tipo" in df_movs.columns:
        st.session_state["chaves_xml_lidas"] = set(zip(df_movs["Chave_NFe"], df_movs["Tipo"]))
    else:
        st.session_state["chaves_xml_lidas"] = set()

    if not df_prod.empty:
        st.session_state["ponto_partida"] = {
            "origem": "supabase",
            "data_corte": datetime.now().strftime("%Y-%m-%d"),
            "df_base_proximo_ciclo": df_prod.copy(),
        }
        df_cons, df_movs_atual = _recalcular_consolidado_cliente(cliente_id)
        st.session_state["df_xml_consolidado"] = df_cons
        st.session_state["df_movs_detalhadas"] = df_movs_atual
    else:
        st.session_state["ponto_partida"] = None
        st.session_state["df_xml_consolidado"] = pd.DataFrame()


def _limpar_texto_coluna(nome: str) -> str:
    texto = str(nome).strip().lower()
    texto = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("utf-8")
    for ch in ["-", "/", ".", "(", ")", ":"]:
        texto = texto.replace(ch, " ")
    return "_".join(texto.split())


def _padronizar_ean(valor) -> str:
    if pd.isna(valor):
        return ""
    s = str(valor).strip().upper()
    if s in ("", "NAN", "NONE", "SEM GTIN", "0"):
        return ""
    if "E+" in s or "E-" in s:
        try:
            s = f"{float(s.replace(',', '.')):.0f}"
        except Exception:
            pass
    if s.endswith(".0"):
        s = s[:-2]
    apenas_digitos = "".join(ch for ch in s if ch.isdigit())
    if len(apenas_digitos) == 14 and apenas_digitos.startswith("0"):
        apenas_digitos = apenas_digitos[1:]
    return apenas_digitos if len(apenas_digitos) >= 8 else ""


def _carregar_planilha_universal(arquivo) -> pd.DataFrame:
    nome = arquivo.name.lower()
    dados = arquivo.read()

    if nome.endswith((".xlsx", ".xls", ".ods")):
        return pd.read_excel(io.BytesIO(dados), dtype=str)

    for enc in ["utf-8-sig", "utf-8", "latin-1", "cp1252"]:
        try:
            texto = dados.decode(enc)
            linhas = texto.splitlines()
            primeira_linha = linhas[0] if linhas else ""
            if ";" in primeira_linha:
                sep = ";"
            elif "\t" in primeira_linha:
                sep = "\t"
            else:
                sep = ","
            return pd.read_csv(io.StringIO(texto), sep=sep, dtype=str)
        except Exception:
            continue

    raise ValueError("Não foi possível decodificar o arquivo. Salve como .xlsx ou .csv.")


def _normalizar_colunas_planilha(df_raw: pd.DataFrame) -> pd.DataFrame:
    df = df_raw.copy()

    mapa_sinonimos = {
        "SKU": {
            "ean", "gtin", "cean", "cod_barras", "codigo_de_barras", "codigo_barras",
            "sku", "codigo", "cod", "cod_produto", "codigo_produto", "cprod", "id_produto", "item_id"
        },
        "Descrição": {
            "descricao", "produto", "nome", "nome_produto", "xprod", "item",
            "mercadoria", "desc", "descricao_produto", "titulo"
        },
        "Qtd Inicial": {
            "qtd_inicial", "qtde_inicial", "quantidade_inicial", "saldo_inicial",
            "estoque_inicial", "estoque", "saldo", "qtd", "qtde", "quantidade",
            "qtd_fisica", "qtde_fisica", "estoque_atual", "saldo_atual", "fisico", "contagem"
        },
        "Categoria": {
            "categoria", "depto", "departamento", "secao", "grupo", "familia", "linha"
        },
        "Marca": {
            "marca", "fabricante", "fornecedor", "brand"
        },
        "Fator_Conversao": {
            "fator_conversao", "fator", "conversao", "qtd_cx", "un_cx", "embalagem", "multiplo"
        },
        "Ref_Data": {
            "ref_data", "data_ref", "data_corte", "data", "data_inventario", "data_contagem"
        },
    }

    renomear = {}
    colunas_ja_mapeadas = set()

    for col_original in df.columns:
        col_norm = _limpar_texto_coluna(col_original)
        for destino, sinonimos in mapa_sinonimos.items():
            if destino not in colunas_ja_mapeadas and col_norm in sinonimos:
                renomear[col_original] = destino
                colunas_ja_mapeadas.add(destino)
                break

    df = df.rename(columns=renomear)

    if "Qtd Inicial" in df.columns:
        def _parse_qtd(v):
            if pd.isna(v):
                return 0.0
            s = str(v).strip()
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

        df["Qtd Inicial"] = df["Qtd Inicial"].apply(_parse_qtd)

    if "SKU" in df.columns:
        ean_pad = df["SKU"].apply(_padronizar_ean)
        raw_pad = df["SKU"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
        df["SKU"] = ean_pad.where(ean_pad != "", raw_pad)
        df = df[df["SKU"].notna() & (df["SKU"] != "") & (df["SKU"].str.lower() != "nan")]

    return df


def _ler_xml_nfe_nfce(conteudo_bytes: bytes, nome_arquivo: str) -> tuple[str | None, list[dict]]:
    try:
        root = ET.fromstring(conteudo_bytes)
    except ET.ParseError:
        return None, []

    for elem in root.iter():
        if "}" in elem.tag:
            elem.tag = elem.tag.split("}", 1)[-1]

    inf_cfe = root.find(".//infCFe")
    if inf_cfe is not None:
        chave_acesso = inf_cfe.attrib.get("Id", "").replace("CFe", "").strip() or nome_arquivo
        ide = inf_cfe.find("ide")
        d_emi = ide.findtext("dEmi", default="") if ide is not None else ""
        if len(d_emi) == 8 and d_emi.isdigit():
            data_emissao = f"{d_emi[:4]}-{d_emi[4:6]}-{d_emi[6:8]}"
        else:
            data_emissao = datetime.now().strftime("%Y-%m-%d")

        itens = []
        for idx_det, det in enumerate(inf_cfe.findall("det"), start=1):
            prod = det.find("prod")
            if prod is None:
                continue

            num_item = det.attrib.get("nItem", str(idx_det))
            c_ean = _padronizar_ean(prod.findtext("cEAN"))
            c_prod = (prod.findtext("cProd") or "").strip()
            sku = c_ean if c_ean else c_prod
            if not sku:
                continue

            descricao = (prod.findtext("xProd") or "Produto sem descrição").strip()
            u_com = (prod.findtext("uCom") or "UN").strip().upper()
            q_com = float(prod.findtext("qCom") or 0.0)
            v_un_com = float(prod.findtext("vUnCom") or 0.0)
            v_prod = float(prod.findtext("vProd") or (q_com * v_un_com))

            itens.append(
                {
                    "Chave_NFe": chave_acesso,
                    "Item": num_item,
                    "Modelo": "59",
                    "Tipo": "Saída",
                    "Data_Emissao": data_emissao,
                    "Data": data_emissao,
                    "SKU": sku,
                    "Codigo_Fornecedor": c_prod,
                    "EAN": c_ean,
                    "Descrição": descricao,
                    "Unidade": u_com,
                    "Quantidade": q_com,
                    "Valor_Unitario": v_un_com,
                    "Valor_Total": v_prod,
                }
            )
        return chave_acesso, itens

    inf_nfe = root.find(".//infNFe")
    if inf_nfe is None:
        return None, []

    chave_acesso = inf_nfe.attrib.get("Id", "").replace("NFe", "").strip()
    if not chave_acesso:
        chave_acesso = nome_arquivo

    ide = inf_nfe.find("ide")
    tp_nf = ide.findtext("tpNF", default="1") if ide is not None else "1"
    mod = ide.findtext("mod", default="55") if ide is not None else "55"
    dh_emi = ide.findtext("dhEmi") or ide.findtext("dEmi") or ""
    data_emissao = dh_emi[:10] if len(dh_emi) >= 10 else datetime.now().strftime("%Y-%m-%d")
    tipo_mov = "Saída" if (mod == "65" or tp_nf == "1") else "Entrada"

    itens = []
    for idx_det, det in enumerate(inf_nfe.findall("det"), start=1):
        prod = det.find("prod")
        if prod is None:
            continue

        num_item = det.attrib.get("nItem", str(idx_det))
        c_ean = _padronizar_ean(prod.findtext("cEAN"))
        c_ean_trib = _padronizar_ean(prod.findtext("cEANTrib"))
        c_prod = (prod.findtext("cProd") or "").strip()
        ean_valido = c_ean or c_ean_trib
        sku = ean_valido if ean_valido else c_prod
        if not sku:
            continue

        descricao = (prod.findtext("xProd") or "Produto sem descrição").strip()
        u_com = (prod.findtext("uCom") or "UN").strip().upper()
        q_com = float(prod.findtext("qCom") or 0.0)
        v_un_com = float(prod.findtext("vUnCom") or 0.0)
        v_prod = float(prod.findtext("vProd") or 0.0)

        itens.append(
            {
                "Chave_NFe": chave_acesso,
                "Item": num_item,
                "Modelo": mod,
                "Tipo": tipo_mov,
                "Data_Emissao": data_emissao,
                "Data": data_emissao,
                "SKU": sku,
                "Codigo_Fornecedor": c_prod,
                "EAN": ean_valido,
                "Descrição": descricao,
                "Unidade": u_com,
                "Quantidade": q_com,
                "Valor_Unitario": v_un_com,
                "Valor_Total": v_prod,
            }
        )
    return chave_acesso, itens


def _extrair_arquivos_xml(arquivos_enviados) -> list[tuple[str, bytes]]:
    xmls = []
    for arq in arquivos_enviados:
        nome = arq.name.lower()
        dados = arq.read()
        if nome.endswith(".xml"):
            xmls.append((arq.name, dados))
        elif nome.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(dados)) as zf:
                for item_zip in zf.namelist():
                    if item_zip.lower().endswith(".xml") and not item_zip.startswith("__MACOSX"):
                        xmls.append((item_zip, zf.read(item_zip)))
    return xmls


def _processar_upload_planilha(arquivo_enviado, origem_label: str, key_prefix: str):
    try:
        df_bruto = _carregar_planilha_universal(arquivo_enviado)
        df_norm = _normalizar_colunas_planilha(df_bruto)

        if "SKU" not in df_norm.columns or "Qtd Inicial" not in df_norm.columns:
            st.warning(
                "Algumas colunas vieram com nomes diferentes do padrão. "
                "Selecione abaixo quais colunas correspondem ao EAN / Código de Barras e ao Saldo Inicial:"
            )
            colunas_originais = list(df_bruto.columns)
            c_m1, c_m2, c_m3 = st.columns(3)
            col_sku = c_m1.selectbox("Coluna de EAN / Código de Barras:", colunas_originais, key=f"{key_prefix}_sku")
            col_qtd = c_m2.selectbox("Coluna de Qtd Inicial / Saldo:", colunas_originais, key=f"{key_prefix}_qtd")
            col_desc = c_m3.selectbox(
                "Coluna de Descrição (opcional):",
                ["(Nenhuma)"] + colunas_originais,
                key=f"{key_prefix}_desc",
            )
            if st.button("✅ Confirmar Mapeamento de Colunas", key=f"{key_prefix}_btn"):
                mapa_manual = {col_sku: "SKU", col_qtd: "Qtd Inicial"}
                if col_desc != "(Nenhuma)":
                    mapa_manual[col_desc] = "Descrição"
                df_norm = _normalizar_colunas_planilha(df_bruto.rename(columns=mapa_manual))
            else:
                st.dataframe(df_bruto.head(5), use_container_width=True, hide_index=True)
                return

        if "SKU" in df_norm.columns and "Qtd Inicial" in df_norm.columns:
            st.session_state["ponto_partida"] = {
                "origem": origem_label,
                "data_corte": str(df_norm["Ref_Data"].iloc[0]) if "Ref_Data" in df_norm.columns and len(df_norm) > 0 else "",
                "df_base_proximo_ciclo": df_norm,
            }
            cliente_id = st.session_state.get("cliente_id_ativo")
            if cliente_id:
                if origem_label in ("ciclo_anterior", "contagem_inicial"):
                    arquivar_movimentacoes_abertas(cliente_id)
                salvar_produtos_upsert(cliente_id, df_norm)
                _carregar_dados_cliente_na_sessao(cliente_id)

            msg_extra = (
                "Ciclo atual mantido sem arquivar XMLs anteriores!"
                if origem_label == "adicionar_itens"
                else "Base reiniciada para o novo ciclo!"
            )
            st.success(f"Planilha salva no Supabase ({len(df_norm)} EANs reconhecidos) — {msg_extra} Avance para a Etapa 2.")
            st.dataframe(df_norm.head(15), use_container_width=True, hide_index=True)
    except Exception as e:
        st.error(f"Erro ao ler a planilha: {e}")


def _renderizar_etapa_1_ponto_partida():
    st.header("1. Ponto de Partida (Banco na Nuvem ou Planilha Inicial)")
    st.caption(
        "Os dados deste cliente já ficam salvos no Supabase. Você também pode importar uma planilha para iniciar um novo ciclo ou apenas adicionar novos itens."
    )

    if not st.session_state["df_xml_consolidado"].empty:
        st.info(
            f"☁️ Base ativa carregada da nuvem: {len(st.session_state['df_xml_consolidado'])} produtos cadastrados para este cliente."
        )

    opcao = st.radio(
        "Deseja importar alguma planilha agora?",
        options=[
            "➕ Adicionar / Atualizar Produtos (Mantém XMLs do Ciclo Atual)",
            "📄 Subir Planilha de Contagem Inicial (Inicia Novo Ciclo)",
            "📂 Continuar do Ciclo Anterior via Arquivo (.CSV ou .XLSX)",
        ],
        horizontal=True,
    )

    if opcao.startswith("📂 Continuar"):
        arq_ciclo = st.file_uploader(
            "Suba o arquivo do fechamento anterior (.CSV, .XLSX, .XLS ou .ODS):",
            type=["csv", "xlsx", "xls", "ods"],
            key="up_ciclo_anterior",
        )
        if arq_ciclo is not None:
            _processar_upload_planilha(arq_ciclo, "ciclo_anterior", "ciclo")
    else:
        col1, col2 = st.columns(2)
        label_uploader = (
            "Planilha com Novos Produtos / Atualização de Saldo (.XLSX, .XLS, .CSV ou .ODS):"
            if opcao.startswith("➕")
            else "Planilha de Contagem Inicial para Novo Ciclo (.XLSX, .XLS, .CSV ou .ODS):"
        )
        arq_ini = col1.file_uploader(
            label_uploader,
            type=["csv", "xlsx", "xls", "ods"],
            key="up_estoque_inicial",
        )
        modelo_df = pd.DataFrame(
            [
                {"EAN": "7891000100103", "Descrição": "LEITE INTEGRAL 1L", "Categoria": "Laticínios", "Marca": "Marca A", "Qtd Inicial": 48},
                {"EAN": "7891991010856", "Descrição": "CERVEJA LATA 350ML", "Categoria": "Bebidas", "Marca": "Marca B", "Qtd Inicial": 120},
            ]
        )
        col2.download_button(
            label="📥 Baixar Modelo de Planilha Inicial (.CSV)",
            data=modelo_df.to_csv(index=False, sep=";").encode("utf-8-sig"),
            file_name="modelo_estoque_inicial.csv",
            mime="text/csv",
        )
        if arq_ini is not None:
            origem_planilha = "adicionar_itens" if opcao.startswith("➕") else "contagem_inicial"
            _processar_upload_planilha(arq_ini, origem_planilha, "inicial")


def _renderizar_etapa_2_xmls():
    st.header("2. Processamento de XMLs (Cruzamento por EAN)")
    st.caption(
        "Suba os arquivos XML individuais ou pacotes (.ZIP). As notas são gravadas no Supabase sem duplicar notas já importadas."
    )

    if "msg_sucesso_xml" in st.session_state:
        st.success(st.session_state.pop("msg_sucesso_xml"))
    if "msg_aviso_xml" in st.session_state:
        st.warning(st.session_state.pop("msg_aviso_xml"))

    iter_up = st.session_state.get("xml_uploader_iteracao", 0)
    c_ent, c_sai = st.columns(2)
    files_entrada = c_ent.file_uploader(
        "📦 XMLs / ZIPs de ENTRADA (Compras de Fornecedores):",
        type=["xml", "zip"],
        accept_multiple_files=True,
        key=f"up_xml_entradas_{iter_up}",
    )
    files_saida = c_sai.file_uploader(
        "🧾 XMLs / ZIPs de SAÍDA (Vendas / NFC-e / SAT):",
        type=["xml", "zip"],
        accept_multiple_files=True,
        key=f"up_xml_saidas_{iter_up}",
    )

    if st.button("🚀 Processar XMLs e Salvar no Supabase", type="primary", use_container_width=True):
        if not files_entrada and not files_saida:
            st.warning("Envie pelo menos um arquivo XML ou ZIP de entrada ou saída.")
            return

        cliente_id = st.session_state.get("cliente_id_ativo")
        if not cliente_id:
            st.error("Selecione um cliente na barra lateral primeiro.")
            return

        with st.spinner("Verificando notas já importadas, salvando no Supabase e consolidando..."):
            chaves_no_banco = listar_chaves_existentes_cliente(cliente_id)
            todos_itens = []
            chaves_vistas_lote = set()
            qtd_duplicadas_abertas = 0
            qtd_duplicadas_arquivadas = 0

            for arq_nome, arq_bytes in _extrair_arquivos_xml(files_entrada or []):
                chave, itens = _ler_xml_nfe_nfce(arq_bytes, arq_nome)
                chave_grupo = (chave, "Entrada")
                if not chave or chave_grupo in chaves_vistas_lote:
                    continue
                chaves_vistas_lote.add(chave_grupo)

                if chave_grupo in chaves_no_banco:
                    if chaves_no_banco[chave_grupo]:
                        qtd_duplicadas_arquivadas += 1
                    else:
                        qtd_duplicadas_abertas += 1
                    continue

                for it in itens:
                    it["Tipo"] = "Entrada"
                    todos_itens.append(it)

            for arq_nome, arq_bytes in _extrair_arquivos_xml(files_saida or []):
                chave, itens = _ler_xml_nfe_nfce(arq_bytes, arq_nome)
                chave_grupo = (chave, "Saída")
                if not chave or chave_grupo in chaves_vistas_lote:
                    continue
                chaves_vistas_lote.add(chave_grupo)

                if chave_grupo in chaves_no_banco:
                    if chaves_no_banco[chave_grupo]:
                        qtd_duplicadas_arquivadas += 1
                    else:
                        qtd_duplicadas_abertas += 1
                    continue

                for it in itens:
                    it["Tipo"] = "Saída"
                    todos_itens.append(it)

            total_duplicadas = qtd_duplicadas_abertas + qtd_duplicadas_arquivadas

            if not todos_itens:
                st.session_state["xml_uploader_iteracao"] = iter_up + 1
                if total_duplicadas > 0:
                    detalhes = []
                    if qtd_duplicadas_abertas > 0:
                        detalhes.append(f"{qtd_duplicadas_abertas} já ativa(s) no ciclo atual")
                    if qtd_duplicadas_arquivadas > 0:
                        detalhes.append(f"{qtd_duplicadas_arquivadas} já encerrada(s) em ciclo anterior")
                    st.session_state["msg_aviso_xml"] = (
                        f"Nenhuma nota nova foi importada: todas as {total_duplicadas} nota(s) enviada(s) "
                        f"já constam no Supabase ({', '.join(detalhes)}). Os campos foram limpos."
                    )
                else:
                    st.session_state["msg_aviso_xml"] = (
                        "Nenhum item válido foi encontrado nos arquivos XML enviados."
                    )
                st.rerun()

            df_novas_movs = pd.DataFrame(todos_itens)
            df_novas_movs = df_novas_movs.drop_duplicates(
                subset=["Chave_NFe", "Tipo", "Item"], keep="first"
            )
            df_novas_movs["SKU"] = df_novas_movs["SKU"].astype(str).str.strip()

            df_prod_banco = carregar_produtos_cliente(cliente_id)
            mapa_fatores_banco = {}
            if not df_prod_banco.empty and "Fator_Conversao" in df_prod_banco.columns:
                mapa_fatores_banco = dict(
                    zip(df_prod_banco["SKU"], df_prod_banco["Fator_Conversao"])
                )

            df_novas_movs["Quantidade_Original_XML"] = df_novas_movs["Quantidade"]
            df_novas_movs["Fator_Aplicado"] = df_novas_movs.apply(
                lambda r: float(mapa_fatores_banco.get(r["SKU"], 1.0)) if r["Tipo"] == "Entrada" else 1.0,
                axis=1,
            )
            df_novas_movs["Quantidade"] = (
                df_novas_movs["Quantidade_Original_XML"] * df_novas_movs["Fator_Aplicado"]
            )
            mask_ent = df_novas_movs["Tipo"] == "Entrada"
            df_novas_movs.loc[mask_ent, "Valor_Unitario"] = (
                df_novas_movs.loc[mask_ent, "Valor_Unitario"] / df_novas_movs.loc[mask_ent, "Fator_Aplicado"]
            )

            salvar_movimentacoes_db(cliente_id, df_novas_movs)
            df_cons, df_movs = _recalcular_consolidado_cliente(cliente_id)

            if df_movs.empty or "Tipo" not in df_movs.columns:
                st.session_state["xml_uploader_iteracao"] = iter_up + 1
                st.session_state["msg_aviso_xml"] = (
                    "As notas foram lidas, mas nenhuma movimentação ficou ativa no ciclo atual. "
                    "Verifique as datas de emissão dos XMLs."
                )
                st.rerun()

            _limpar_cache_conversao()

            st.session_state["df_xml_consolidado"] = df_cons
            st.session_state["df_movs_detalhadas"] = df_movs
            st.session_state["chaves_xml_lidas"] = set(
                zip(df_movs["Chave_NFe"], df_movs["Tipo"])
            )

            qtd_itens_saida = len(df_movs[df_movs["Tipo"] == "Saída"])
            qtd_itens_entrada = len(df_movs[df_movs["Tipo"] == "Entrada"])
            st.session_state["xml_uploader_iteracao"] = iter_up + 1
            st.session_state["msg_sucesso_xml"] = (
                f"Salvo no Supabase! {len(st.session_state['chaves_xml_lidas'])} nota(s) "
                f"({qtd_itens_entrada} linhas de entrada e {qtd_itens_saida} linhas de saída) — {len(df_cons)} EANs consolidados."
            )
            if total_duplicadas > 0:
                st.session_state["msg_aviso_xml"] = (
                    f"{total_duplicadas} nota(s) repetida(s) foram ignoradas automaticamente por já estarem registradas no banco."
                )
            st.rerun()


# ==============================================================================
# MÓDULO INTEGRADO: ABA DE AJUSTES DE ESTOQUE, QUEBRAS E PERDAS
# ==============================================================================


def _recalcular_consolidado_cliente(cliente_id: str):
    """Recalcula saldos e médias separando vendas reais de ajustes (Modelo == 'AJ')."""
    df_movs = carregar_movimentacoes_cliente(cliente_id)
    df_prod_banco = carregar_produtos_cliente(cliente_id)

    if df_movs.empty:
        return df_prod_banco, df_movs

    df_movs["Modelo"] = df_movs.get("Modelo", "55").fillna("55").astype(str)

    entradas_todas = df_movs[df_movs["Tipo"] == "Entrada"].groupby("SKU", as_index=False).agg(
        Total_Entradas_Geral=("Quantidade", "sum"),
    )
    entradas_fiscais = df_movs[
        (df_movs["Tipo"] == "Entrada") & (df_movs["Modelo"] != "AJ")
    ].groupby("SKU", as_index=False).agg(
        Valor_Entradas=("Valor_Total", "sum"),
        Custo_Unitario=("Valor_Unitario", "mean"),
    )

    saidas_todas = df_movs[df_movs["Tipo"] == "Saída"].groupby("SKU", as_index=False).agg(
        Total_Saidas_Geral=("Quantidade", "sum"),
    )
    saidas_vendas = df_movs[
        (df_movs["Tipo"] == "Saída") & (df_movs["Modelo"] != "AJ")
    ].groupby("SKU", as_index=False).agg(
        Total_Saidas=("Quantidade", "sum"),
        Valor_Saidas=("Valor_Total", "sum"),
        Preco_Venda=("Valor_Unitario", "mean"),
        Ultima_Saida=("Data_Emissao", "max"),
    )

    cadastro = df_movs.groupby("SKU", as_index=False).agg(Descrição=("Descrição", "first"))
    df_cons = (
        cadastro.merge(entradas_todas, on="SKU", how="left")
        .merge(entradas_fiscais, on="SKU", how="left")
        .merge(saidas_todas, on="SKU", how="left")
        .merge(saidas_vendas, on="SKU", how="left")
    )

    for col in [
        "Total_Entradas_Geral",
        "Valor_Entradas",
        "Custo_Unitario",
        "Total_Saidas_Geral",
        "Total_Saidas",
        "Valor_Saidas",
        "Preco_Venda",
    ]:
        df_cons[col] = df_cons[col].fillna(0.0)

    df_cons["Total_Entradas"] = df_cons["Total_Entradas_Geral"]
    df_cons["Categoria"] = "Geral"
    df_cons["Marca"] = "Sem Marca"
    df_cons["Qtd Inicial"] = 0.0
    df_cons["Fator_Conversao"] = 1.0

    if not df_prod_banco.empty:
        cols_merge = [
            c
            for c in ["SKU", "Qtd Inicial", "Categoria", "Marca", "Fator_Conversao", "Descrição"]
            if c in df_prod_banco.columns
        ]
        df_cons = df_cons.drop(
            columns=[c for c in cols_merge if c not in ("SKU", "Descrição") and c in df_cons.columns]
        )
        df_cons = df_cons.merge(df_prod_banco[cols_merge], on="SKU", how="outer")
        if "Descrição_x" in df_cons.columns and "Descrição_y" in df_cons.columns:
            df_cons["Descrição"] = df_cons["Descrição_y"].fillna(df_cons["Descrição_x"])
            df_cons = df_cons.drop(columns=["Descrição_x", "Descrição_y"])

    df_cons["Descrição"] = df_cons["Descrição"].fillna("Item do Saldo Inicial")
    for col in [
        "Qtd Inicial",
        "Total_Entradas",
        "Total_Entradas_Geral",
        "Valor_Entradas",
        "Custo_Unitario",
        "Total_Saidas",
        "Total_Saidas_Geral",
        "Valor_Saidas",
        "Preco_Venda",
    ]:
        if col in df_cons.columns:
            df_cons[col] = df_cons[col].fillna(0.0)

    df_cons["Categoria"] = df_cons["Categoria"].fillna("Geral")
    df_cons["Marca"] = df_cons["Marca"].fillna("Sem Marca")
    df_cons["Fator_Conversao"] = df_cons["Fator_Conversao"].fillna(1.0)
    df_cons = df_cons.drop_duplicates(subset=["SKU"], keep="first").reset_index(drop=True)

    df_cons["Saldo_Calculado"] = (
        df_cons["Qtd Inicial"] + df_cons["Total_Entradas_Geral"] - df_cons["Total_Saidas_Geral"]
    )
    df_cons = df_cons.drop(columns=["Total_Entradas_Geral", "Total_Saidas_Geral"], errors="ignore")

    salvar_produtos_upsert(cliente_id, df_cons)
    return df_cons, df_movs


def _obter_data_padrao_ajuste(df_movs: pd.DataFrame):
    """Retorna a última data dos XMLs fiscais carregados (ou hoje se não houver XMLs)."""
    if df_movs is not None and not df_movs.empty and "Data_Emissao" in df_movs.columns:
        df_xmls = df_movs[df_movs.get("Modelo", "55").astype(str) != "AJ"] if "Modelo" in df_movs.columns else df_movs
        datas_validas = pd.to_datetime(df_xmls["Data_Emissao"], errors="coerce").dropna()
        if not datas_validas.empty:
            return datas_validas.max().date()
    return datetime.now().date()


def _gravar_ajuste_estoque(
    cliente_id: str,
    sku: str,
    desc: str,
    tipo_mov: str,
    qtd: float,
    motivo: str,
    obs: str,
    data_ajuste_str: str,
):
    """Registra movimentação de ajuste (Modelo='AJ') no Supabase com a data escolhida."""
    agora = datetime.now()
    chave_aj = f"AJ-{agora.strftime('%Y%m%d%H%M%S%f')[:18]}"
    texto_obs = f"[{motivo}] {obs}".strip()
    nova_linha = pd.DataFrame(
        [
            {
                "Chave_NFe": chave_aj,
                "Numero_NF": "AJUSTE",
                "Modelo": "AJ",
                "Data_Emissao": data_ajuste_str,
                "Tipo": tipo_mov,
                "Item": "1",
                "SKU": sku,
                "Descrição": f"{desc} | {texto_obs}"[:180],
                "NCM": "",
                "CFOP": "5927" if tipo_mov == "Saída" else "1949",
                "Unidade": "UN",
                "Quantidade": float(qtd),
                "Valor_Unitario": 0.0,
                "Valor_Total": 0.0,
                "Participante": motivo,
            }
        ]
    )
    salvar_movimentacoes_db(cliente_id, nova_linha)
    df_cons, df_movs = _recalcular_consolidado_cliente(cliente_id)
    st.session_state["df_xml_consolidado"] = df_cons
    st.session_state["df_movs_detalhadas"] = df_movs


@st.dialog("Confirmar Lançamento de Ajuste")
def _modal_confirmar_ajuste(
    cliente_id: str,
    sku: str,
    desc: str,
    saldo_atual: float,
    tipo_mov: str,
    qtd: float,
    motivo: str,
    obs: str,
    data_ajuste_str: str,
):
    novo_saldo = saldo_atual + qtd if tipo_mov == "Entrada" else saldo_atual - qtd
    data_br = datetime.strptime(data_ajuste_str, "%Y-%m-%d").strftime("%d/%m/%Y")
    st.markdown(f"**Produto:** {sku} — {desc}")
    st.markdown(f"**Data do Ajuste:** {data_br}")
    st.markdown(f"**Operação:** {tipo_mov} ({motivo}) de {qtd:,.2f} UN")
    if obs:
        st.caption(f"Observação: {obs}")
    c1, c2 = st.columns(2)
    c1.metric("Saldo Atual", f"{saldo_atual:,.2f}")
    c2.metric("Novo Saldo Previsto", f"{novo_saldo:,.2f}", delta=f"{'+' if tipo_mov == 'Entrada' else '-'}{qtd:,.2f}")
    if tipo_mov == "Saída":
        st.info("Este ajuste abaterá o estoque físico sem alterar a Venda Média Diária (DMD).")
    col_ok, col_cancel = st.columns(2)
    if col_ok.button("✅ Confirmar e Gravar", type="primary", use_container_width=True):
        _gravar_ajuste_estoque(cliente_id, sku, desc, tipo_mov, qtd, motivo, obs, data_ajuste_str)
        st.session_state["msg_sucesso_ajuste"] = (
            f"Ajuste registrado em {data_br}: {tipo_mov} de {qtd:,.2f} un. em {sku} ({motivo})."
        )
        st.rerun()
    if col_cancel.button("Cancelar", use_container_width=True):
        st.rerun()


def renderizar_aba_ajustes():
    st.header("⚖️ Ajustes de Estoque, Quebras e Perdas")
    st.caption(
        "Registre avarias, vencimentos, furtos, bonificações ou acertos de inventário. "
        "As baixas por quebra reduzem o saldo físico sem inflar sua média de vendas (DMD)."
    )

    if "msg_sucesso_ajuste" in st.session_state:
        st.success(st.session_state.pop("msg_sucesso_ajuste"))

    cliente_id = st.session_state.get("cliente_id_ativo")
    df_cons = st.session_state.get("df_xml_consolidado", pd.DataFrame())
    df_movs = st.session_state.get("df_movs_detalhadas", pd.DataFrame())

    if not cliente_id or df_cons.empty:
        st.info("Carregue os produtos na Etapa 1 ou importe XMLs na Etapa 2 antes de lançar ajustes.")
        return

    opcoes_sku = {
        f"{row['SKU']} — {row['Descrição']} (Saldo: {row.get('Saldo_Calculado', 0):,.2f})": (
            row["SKU"],
            row["Descrição"],
            float(row.get("Saldo_Calculado", 0.0)),
        )
        for _, row in df_cons.sort_values("Descrição").iterrows()
    }

    data_padrao_xml = _obter_data_padrao_ajuste(df_movs)

    with st.container(border=True):
        st.subheader("Novo Lançamento")
        sel_label = st.selectbox("Selecione o Produto (EAN / Descrição):", list(opcoes_sku.keys()))
        sku_sel, desc_sel, saldo_sel = opcoes_sku[sel_label]

        c1, c2, c3, c4 = st.columns([1.1, 1.2, 0.9, 1.0])
        tipo_aj = c1.selectbox("Tipo de Movimentação:", ["Saída (Baixa)", "Entrada (Sobra)"])
        motivo_aj = c2.selectbox(
            "Motivo:",
            [
                "Quebra / Avaria",
                "Produto Vencido",
                "Furto / Extravio",
                "Consumo Interno",
                "Acerto de Inventário",
                "Bonificação / Amostra",
            ],
        )
        qtd_aj = c3.number_input("Quantidade (UN):", min_value=0.01, step=1.0, value=1.0)
        data_aj = c4.date_input(
            "Data do Ajuste:",
            value=data_padrao_xml,
            format="DD/MM/YYYY",
            help="Por padrão inicia com a última data dos XMLs carregados para não distorcer a janela de dias do Kardex. Altere se quiser lançar em outra data específica.",
        )

        obs_aj = st.text_input("Observação (opcional):", placeholder="Ex.: Garrafa caiu no corredor / Lote vencido em novembro")

        if st.button("Registrar Ajuste", type="primary"):
            tipo_limpo = "Saída" if "Saída" in tipo_aj else "Entrada"
            data_aj_str = data_aj.strftime("%Y-%m-%d")
            _modal_confirmar_ajuste(
                cliente_id,
                sku_sel,
                desc_sel,
                saldo_sel,
                tipo_limpo,
                qtd_aj,
                motivo_aj,
                obs_aj,
                data_aj_str,
            )

    st.subheader("Histórico de Ajustes no Ciclo Atual")
    if not df_movs.empty and "Modelo" in df_movs.columns:
        df_aj = df_movs[df_movs["Modelo"].astype(str) == "AJ"].copy()
    else:
        df_aj = pd.DataFrame()

    if df_aj.empty:
        st.caption("Nenhum ajuste ou quebra registrado neste ciclo até o momento.")
    else:
        col_m1, col_m2 = st.columns(2)
        total_baixas = df_aj[df_aj["Tipo"] == "Saída"]["Quantidade"].sum()
        total_sobras = df_aj[df_aj["Tipo"] == "Entrada"]["Quantidade"].sum()
        col_m1.metric("Total Baixado (Quebras/Perdas)", f"{total_baixas:,.2f} UN")
        col_m2.metric("Total Adicionado (Sobras)", f"{total_sobras:,.2f} UN")

        cols_exibir = [
            c for c in ["Data_Emissao", "Tipo", "SKU", "Descrição", "Quantidade", "Participante"]
            if c in df_aj.columns
        ]
        st.dataframe(
            df_aj[cols_exibir].rename(columns={"Data_Emissao": "Data", "Participante": "Motivo"}),
            use_container_width=True,
            hide_index=True,
        )


# ==============================================================================
# APLICAÇÃO PRINCIPAL
# ==============================================================================


def main():
    _inicializar_estado()
    with st.sidebar:
        st.title("🛒 Varejo Inteligente")
        st.caption("Copiloto Multi-Loja (Supabase Cloud)")
        st.divider()

        try:
            clientes = listar_clientes()
        except Exception as e:
            st.error(f"Erro ao conectar no Supabase: {e}")
            st.stop()

        with st.expander("➕ Cadastrar Novo Cliente / Loja", expanded=not bool(clientes)):
            novo_nome = st.text_input("Nome da Loja:", key="cad_nome_loja")
            novo_cnpj = st.text_input("CNPJ (opcional):", key="cad_cnpj_loja")
            novo_whats = st.text_input("WhatsApp (opcional):", key="cad_whats_loja")
            if st.button("Salvar Cliente", use_container_width=True):
                if novo_nome.strip():
                    novo_id = criar_cliente(novo_nome, novo_cnpj, novo_whats)
                    st.session_state["cliente_id_ativo"] = novo_id
                    _carregar_dados_cliente_na_sessao(novo_id)
                    st.rerun()

        if not clientes:
            st.warning("Cadastre o primeiro cliente acima para começar.")
            st.stop()

        mapa_clientes = {c["nome_loja"]: c for c in clientes}
        nomes_lojas = list(mapa_clientes.keys())
        loja_nome = st.selectbox("Cliente / Unidade Ativa:", options=nomes_lojas)
        cliente_atual = mapa_clientes[loja_nome]
        cliente_id = cliente_atual["id"]

        if st.session_state.get("cliente_id_ativo") != cliente_id:
            st.session_state["cliente_id_ativo"] = cliente_id
            _carregar_dados_cliente_na_sessao(cliente_id)
            st.rerun()

        # Sincroniza automaticamente a sessão caso a Aba 6 tenha encerrado o ciclo
        if st.session_state.get("ciclo_encerrado_flag"):
            st.session_state["ciclo_encerrado_flag"] = False
            _carregar_dados_cliente_na_sessao(cliente_id)
            st.rerun()

        if "msg_cancelamento_ciclo" in st.session_state:
            st.success(st.session_state.pop("msg_cancelamento_ciclo"))

        # Indicador visual do status do ciclo atual e botão Cancelar Ciclo Aberto
        resumo_aberto = obter_resumo_ciclo_aberto_db(cliente_id)
        dias_abertos = resumo_aberto.get("dias_abertos", 0)
        total_xmls_abertos = resumo_aberto.get("total_xmls", 0)

        if dias_abertos > 0:
            dt_min_raw = resumo_aberto.get("data_min", "")
            dt_max_raw = resumo_aberto.get("data_max", "")
            periodo_txt = ""
            if dt_min_raw and dt_max_raw:
                try:
                    d1 = datetime.strptime(dt_min_raw[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
                    d2 = datetime.strptime(dt_max_raw[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
                    periodo_txt = f" ({d1} a {d2})"
                except Exception:
                    periodo_txt = f" ({dt_min_raw} a {dt_max_raw})"

            st.success(
                f"🟢 **Ciclo Aberto:** {dias_abertos} dia(s){periodo_txt} | {total_xmls_abertos} XML(s)"
            )

            with st.expander("🗑️ Cancelar Ciclo Aberto", expanded=False):
                st.caption(
                    "Remove todas as movimentações em aberto (ciclo_fechado = FALSE), "
                    "libera os XMLs deste período para reimportação e restaura o saldo inicial anterior."
                )
                confirmar_cancel = st.checkbox(
                    "Confirmar exclusão do ciclo aberto",
                    key=f"chk_cancelar_ciclo_{cliente_id}",
                )
                if st.button(
                    "🗑️ Cancelar Ciclo Aberto",
                    type="secondary",
                    use_container_width=True,
                    disabled=not confirmar_cancel,
                    key=f"btn_cancelar_ciclo_{cliente_id}",
                ):
                    with st.spinner("Cancelando ciclo aberto e liberando XMLs..."):
                        resultado = cancelar_ciclo_aberto_db(cliente_id)
                        _carregar_dados_cliente_na_sessao(cliente_id)
                        st.session_state["xml_uploader_iteracao"] = (
                            st.session_state.get("xml_uploader_iteracao", 0) + 1
                        )
                        st.session_state["msg_cancelamento_ciclo"] = (
                            f"Ciclo cancelado! {resultado['dias_removidos']} dia(s) removido(s) "
                            f"e {resultado['xmls_liberados']} XML(s) liberado(s) para reimportação."
                        )
                    st.rerun()
        else:
            st.info("🔒 Ciclo Fechado / Aguardando novos XMLs")

        st.divider()
        st.info(
            "Fluxo Recomendado:\n"
            "1. Defina o Ponto de Partida (EAN)\n"
            "2. Processe os XMLs\n"
            "3. Ajuste Caixas → Unidades\n"
            "4. Analise Compras e Rupturas\n"
            "5. Registre Ajustes e Quebras\n"
            "6. Feche o Ciclo na Nuvem"
        )

    st.title(f"Gestão Inteligente de Estoque — {loja_nome}")

    nomes_abas = [
        "1. Ponto de Partida",
        "2. Processar XMLs",
        "3. De-Para (Conversão CX→UN)",
        "4. Indicadores e Kardex",
        "5. Ajustes & Quebras",
        "6. Fechamento e Resumo",
    ]
    if TEM_ABA_ENTRADAS_SAIDAS:
        nomes_abas.append("7. Entradas x Saídas")
    if TEM_ABA_COLETA:
        nomes_abas.append("8. Coleta Rápida")

    abas = st.tabs(nomes_abas)

    with abas[0]:
        _renderizar_etapa_1_ponto_partida()
    with abas[1]:
        _renderizar_etapa_2_xmls()
    with abas[2]:
        renderizar_aba_conversao()
    with abas[3]:
        renderizar_aba_indicadores()
    with abas[4]:
        renderizar_aba_ajustes()
    with abas[5]:
        renderizar_aba_fechamento(loja_nome)

    idx_extra = 6
    if TEM_ABA_ENTRADAS_SAIDAS:
        with abas[idx_extra]:
            renderizar_aba_entradas_saidas()
        idx_extra += 1
    if TEM_ABA_COLETA:
        with abas[idx_extra]:
            renderizar_aba_coleta()


if __name__ == "__main__":
    main()

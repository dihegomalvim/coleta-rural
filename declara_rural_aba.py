# -*- coding: utf-8 -*-

"""Aba "Declara Rural" do plugin Coleta Rural.

Traz para o QGIS os polígonos do Declara Rural (app de declaração de posse) e,
para o polígono selecionado no mapa, gera um relatório em PDF com a sobreposição
dele com as outras camadas de polígonos do projeto (SIGEF, CAR, assentamentos etc.).

Dois modos de acesso, escolhidos na própria aba:

* PÚBLICO: os contornos do mapa público do Declara Rural (declarações assinadas;
  o nome do declarante só aparece como primeiro nome, e só com aceite). Usa a mesma
  função pública do site (dr_mapa_publico), sem senha.
* ADMINISTRADOR: o repositório cadastral (schema dr_admin, usuário de leitura
  dr_leitor), por conexão direta ao banco. A senha é digitada pelo próprio usuário
  e NUNCA é gravada em disco; o relatório não imprime nome nem CPF de ninguém.

Arquivo independente: o diálogo principal só precisa de duas linhas para usá-lo:

    from . import declara_rural_aba
    declara_rural_aba.instalar(self)      # no fim do __init__ do diálogo
"""

import json
import os
import re
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime

from qgis.PyQt import QtCore, QtGui, QtWidgets
from qgis.PyQt.QtCore import QSettings, Qt
from qgis.PyQt.QtPrintSupport import QPrinter

from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDataSourceUri,
    QgsFeature,
    QgsFeatureRequest,
    QgsField,
    QgsFillSymbol,
    QgsGeometry,
    QgsJsonUtils,
    QgsMapRendererParallelJob,
    QgsMapSettings,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
    QgsSpatialIndex,
    QgsTask,
    QgsVectorLayer,
    QgsWkbTypes,
)

# ---------------------------------------------------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------------------------------------------------
# Endereço e chave PÚBLICA (publishable) do Declara Rural: os mesmos que o site e o app já expõem a qualquer visitante.
DR_URL = "https://ewpsdivrwfyainqmaujx.supabase.co"
DR_CHAVE = "sb_publishable_kpE35UyIBn-lrXMu5OTFDw_-Xy9HdnU"  # pragma: allowlist secret (chave pública, não é segredo)
DR_REF = "ewpsdivrwfyainqmaujx"

TIMEOUT_S = 40
LADO_MAXIMO_GRAUS = 5.0        # a função pública recusa áreas maiores que 6° de lado
LIMITE_POR_CHAMADA = 800       # máximo que a função pública devolve por chamada
PROFUNDIDADE_MAXIMA = 4        # quantas vezes divide uma área que veio cheia
AREA_MINIMA_HA = 0.01          # sobreposição menor que isso (100 m²) é só a linha da divisa encostando
CRS_AREA = "EPSG:5880"         # SIRGAS 2000 / Brasil Policônica: boa para medir área no país todo
ESRI_SATELITE = ("type=xyz&url=https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/"
                 "{z}/{y}/{x}&zmax=17&zmin=0")
CREDITO_SATELITE = "Imagem: Esri, Maxar, Earthstar Geographics e comunidade GIS"

# retângulo [oeste, sul, leste, norte] aproximado de cada UF (só decide a região a consultar; o filtro final é pelo campo uf)
BBOX_UF = {
    "AC": (-74.0, -11.15, -66.6, -7.1), "AL": (-38.25, -10.5, -35.15, -8.8), "AP": (-54.9, -1.25, -49.85, 4.5),
    "AM": (-73.8, -9.85, -56.1, 2.25), "BA": (-46.65, -18.35, -37.3, -8.5), "CE": (-41.45, -7.9, -37.25, -2.75),
    "DF": (-48.3, -16.05, -47.3, -15.5), "ES": (-41.9, -21.3, -39.65, -17.9), "GO": (-53.25, -19.5, -45.9, -12.4),
    "MA": (-48.75, -10.25, -41.8, -1.05), "MT": (-61.65, -17.9, -50.2, -7.35), "MS": (-58.2, -24.1, -50.9, -17.15),
    "MG": (-51.05, -22.95, -39.85, -14.2), "PA": (-58.9, -9.85, -46.05, 2.6), "PB": (-38.8, -8.3, -34.8, -6.0),
    "PR": (-54.65, -26.75, -48.0, -22.5), "PE": (-41.4, -9.5, -34.8, -7.15), "PI": (-45.99, -10.95, -40.35, -2.75),
    "RJ": (-44.9, -23.4, -40.95, -20.75), "RN": (-38.6, -6.95, -34.95, -4.8), "RS": (-57.65, -33.75, -49.7, -27.05),
    "RO": (-66.8, -13.7, -59.75, -7.95), "RR": (-64.8, -1.0, -58.9, 5.3), "SC": (-53.85, -29.4, -48.35, -25.95),
    "SP": (-53.15, -25.35, -44.15, -19.75), "SE": (-38.25, -11.6, -36.4, -9.5), "TO": (-50.75, -13.5, -45.65, -5.15),
}

# nomes de campo que costumam trazer o rótulo e o código de cada feição (SIGEF, CAR, Declara etc.)
CAMPOS_NOME = ("nome_area", "nome_imovel", "imovel", "nome_proje", "nome_assentamento", "nome", "no_ti", "denominacao")
CAMPOS_CODIGO = ("cod_imovel", "parcela_codigo", "codigo_imovel", "codigo", "cod_car", "id")
CAMPOS_MUNICIPIO = ("municipio", "nom_munici", "nm_mun", "municipios")
CAMPOS_UF = ("uf", "sigla_uf", "estado")


# ---------------------------------------------------------------------------------------------------------------------
# Utilidades sem Qt (testáveis à parte)
# ---------------------------------------------------------------------------------------------------------------------
def sem_acento(texto):
    s = unicodedata.normalize("NFD", str(texto or ""))
    return "".join(c for c in s if unicodedata.category(c) != "Mn").lower().strip()


def _chamar_rpc(nome, corpo):
    req = urllib.request.Request(
        "{}/rest/v1/rpc/{}".format(DR_URL, nome), data=json.dumps(corpo).encode("utf-8"), method="POST",
        headers={"apikey": DR_CHAVE, "Content-Type": "application/json", "User-Agent": "ColetaRural-QGIS"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        return json.loads(resp.read().decode("utf-8"))


def dividir_caixa(caixa, lado_maximo=LADO_MAXIMO_GRAUS):
    """Quebra [oeste, sul, leste, norte] em pedaços de no máximo `lado_maximo` graus."""
    oeste, sul, leste, norte = caixa
    colunas = max(1, int(-(-(leste - oeste) // lado_maximo)))
    linhas = max(1, int(-(-(norte - sul) // lado_maximo)))
    dx, dy = (leste - oeste) / colunas, (norte - sul) / linhas
    return [(oeste + c * dx, sul + l * dy, oeste + (c + 1) * dx, sul + (l + 1) * dy)
            for l in range(linhas) for c in range(colunas)]


def buscar_publico(caixa, chamar=None, cancelado=lambda: False, nivel=0):
    """Contornos públicos do Declara Rural dentro da caixa. Se uma chamada vem cheia, divide a área em quatro e repete,
    para não perder nenhum. Devolve {id: feição GeoJSON}. Falha de rede levanta exceção (nunca devolve lista incompleta
    como se estivesse completa)."""
    chamar = chamar or _chamar_rpc
    achados = {}
    for oeste, sul, leste, norte in dividir_caixa(caixa):
        if cancelado():
            break
        r = chamar("dr_mapa_publico", {"p_min_lon": oeste, "p_min_lat": sul, "p_max_lon": leste, "p_max_lat": norte,
                                       "p_limite": LIMITE_POR_CHAMADA})
        feicoes = r.get("features") or []
        if len(feicoes) >= LIMITE_POR_CHAMADA and nivel < PROFUNDIDADE_MAXIMA:
            mx, my = (oeste + leste) / 2, (sul + norte) / 2
            for sub in ((oeste, sul, mx, my), (mx, sul, leste, my), (oeste, my, mx, norte), (mx, my, leste, norte)):
                achados.update(buscar_publico(sub, chamar, cancelado, nivel + 1))
        else:
            for f in feicoes:
                achados[(f.get("properties") or {}).get("id") or json.dumps(f.get("geometry"))[:60]] = f
    return achados


def filtrar_feicoes(feicoes, uf="", municipio=""):
    municipio = sem_acento(municipio)
    for f in feicoes:
        p = f.get("properties") or {}
        if uf and str(p.get("uf") or "").upper() != uf.upper():
            continue
        if municipio and municipio not in sem_acento(p.get("municipio")):
            continue
        yield f


def _primeiro_valor(feicao, campos):
    nomes = {c.name().lower(): c.name() for c in feicao.fields()}
    for campo in campos:
        real = nomes.get(campo)
        if real:
            valor = feicao[real]
            if valor not in (None, "") and str(valor) != "NULL":
                return str(valor).strip()
    return ""


def rotulo_do_poligono(feicao):
    """Rótulo para o relatório: imóvel — município/UF (ou código). NUNCA nome de pessoa nem CPF."""
    imovel = _primeiro_valor(feicao, ("nome_imovel", "imovel", "nome_area", "nome_proje", "nome"))
    municipio = _primeiro_valor(feicao, CAMPOS_MUNICIPIO)
    uf = _primeiro_valor(feicao, CAMPOS_UF)
    local = "/".join(x for x in (municipio, uf) if x)
    base = " — ".join(x for x in (imovel, local) if x)
    return base or _primeiro_valor(feicao, CAMPOS_CODIGO) or "polígono {}".format(feicao.id())


def descricao_da_feicao(feicao):
    nome = _primeiro_valor(feicao, CAMPOS_NOME)
    codigo = _primeiro_valor(feicao, CAMPOS_CODIGO)
    return nome or codigo or "feição {}".format(feicao.id()), (codigo if nome else "")


# ---------------------------------------------------------------------------------------------------------------------
# Camadas
# ---------------------------------------------------------------------------------------------------------------------
try:  # QGIS 3 / PyQt5
    _TEXTO, _REAL = QtCore.QVariant.String, QtCore.QVariant.Double
except AttributeError:  # PyQt6 (QGIS 4): os tipos de campo são QMetaType
    _TEXTO, _REAL = QtCore.QMetaType.Type.QString, QtCore.QMetaType.Type.Double

CAMPOS_PUBLICOS = (("id", _TEXTO), ("nome", _TEXTO), ("imovel", _TEXTO),
                   ("municipio", _TEXTO), ("uf", _TEXTO), ("area_ha", _REAL))


def camada_publica(feicoes, nome):
    camada = QgsVectorLayer("MultiPolygon?crs=EPSG:4326", nome, "memory")
    provedor = camada.dataProvider()
    provedor.addAttributes([QgsField(n, t) for n, t in CAMPOS_PUBLICOS])
    camada.updateFields()
    novas = []
    for f in feicoes:
        geom = QgsGeometry.fromWkt(_geojson_para_wkt(f.get("geometry")))
        if geom is None or geom.isNull():
            continue
        if not geom.isMultipart():
            geom.convertToMultiType()
        p = f.get("properties") or {}
        nova = QgsFeature(camada.fields())
        nova.setGeometry(geom)
        for n, _ in CAMPOS_PUBLICOS:
            nova[n] = p.get(n)
        novas.append(nova)
    provedor.addFeatures(novas)
    camada.updateExtents()
    camada.setCustomProperty("declara_rural", "publico")
    _estilo_declara(camada)
    return camada


def substituir_feicoes(camada, feicoes):
    """Troca o conteúdo de uma camada pública já carregada pelos polígonos recém-buscados, mantendo a mesma camada
    (nome, estilo e posição na árvore do projeto). Devolve a quantidade de feições."""
    nova = camada_publica(feicoes, camada.name())
    provedor = camada.dataProvider()
    provedor.deleteFeatures(list(provedor.allFeatureIds()))
    provedor.addFeatures([QgsFeature(f) for f in nova.getFeatures()])
    camada.updateExtents()
    camada.triggerRepaint()
    return camada.featureCount()


def _geojson_para_wkt(geometria):
    """GeoJSON Polygon/MultiPolygon -> WKT (sem depender da versão do QGIS)."""
    if not geometria:
        return ""
    def anel(a):
        return "(" + ", ".join("{!r} {!r}".format(float(x), float(y)) for x, y, *_ in a) + ")"
    def poligono(p):
        return "(" + ", ".join(anel(a) for a in p) + ")"
    if geometria.get("type") == "Polygon":
        return "POLYGON " + poligono(geometria["coordinates"])
    if geometria.get("type") == "MultiPolygon":
        return "MULTIPOLYGON (" + ", ".join(poligono(p) for p in geometria["coordinates"]) + ")"
    return ""


def _estilo_declara(camada):
    camada.renderer().setSymbol(QgsFillSymbol.createSimple({
        "color": "255,212,0,60", "outline_color": "#D4A800", "outline_width": "0.7"}))


def camada_administrador(host, porta, banco, usuario, senha, visao, filtro=""):
    """Camada PostGIS do schema dr_admin. A senha só vai para o objeto da camada na memória (nunca é gravada por nós)."""
    uri = QgsDataSourceUri()
    uri.setConnection(host, str(porta), banco, usuario, senha, QgsDataSourceUri.SslMode.SslRequire)
    uri.setDataSource("dr_admin", visao, "geom", filtro, "id")
    camada = QgsVectorLayer(uri.uri(False), "Declara Rural — administrador ({})".format(visao), "postgres")
    if camada.isValid():
        camada.setCustomProperty("declara_rural", "administrador")
        # o QGIS pode guardar a senha no projeto: a fonte salva sem ela (o QGIS volta a perguntar ao reabrir)
        camada.setCustomProperty("declara_rural_sem_senha", True)
    return camada


def condicao_sql(uf, municipio):
    partes = []
    if uf:
        partes.append("\"uf\" = '{}'".format(re.sub(r"[^A-Za-z]", "", uf)[:2].upper()))
    if municipio.strip():
        partes.append("unaccent(\"municipio\") ILIKE unaccent('%{}%')".format(municipio.strip().replace("'", "''")))
    return " AND ".join(partes)


# ---------------------------------------------------------------------------------------------------------------------
# Sobreposição
# ---------------------------------------------------------------------------------------------------------------------
def analisar_sobreposicao(fonte, comparadas, somente_selecionadas=False, progresso=None, cancelado=lambda: False,
                          area_minima_ha=AREA_MINIMA_HA):
    """Para cada polígono da camada `fonte`, mede a sobreposição com cada camada de `comparadas`.
    Devolve (resultados, resumo): resultados = lista de dicts; resumo = {id da feição: {rotulo, area_ha, geom4326}}."""
    crs_area = QgsCoordinateReferenceSystem(CRS_AREA)
    ctx = QgsProject.instance().transformContext()
    para_area_fonte = QgsCoordinateTransform(fonte.crs(), crs_area, ctx)
    resultados, resumo = [], {}

    fontes = list(fonte.getSelectedFeatures() if somente_selecionadas and fonte.selectedFeatureCount()
                  else fonte.getFeatures())
    caixa_fontes = QgsRectangle()
    caixa_fontes.setMinimal()
    for feicao in fontes:
        if not feicao.geometry().isNull():
            caixa_fontes.combineExtentWith(feicao.geometry().boundingBox())

    indices = []
    for camada in comparadas:
        # camadas nacionais (SIGEF, CAR) são enormes: só entram no índice as
        # feições que tocam a área dos polígonos analisados
        pedido = QgsFeatureRequest()
        if not caixa_fontes.isNull():
            caixa_camada = QgsCoordinateTransform(fonte.crs(), camada.crs(), ctx).transformBoundingBox(caixa_fontes)
            pedido.setFilterRect(caixa_camada)
        indice = QgsSpatialIndex(camada.getFeatures(pedido))
        indices.append((camada, indice, QgsCoordinateTransform(camada.crs(), crs_area, ctx),
                        QgsCoordinateTransform(fonte.crs(), camada.crs(), ctx)))

    total = max(1, len(fontes))
    for n, feicao in enumerate(fontes):
        if cancelado():
            break
        if progresso:
            progresso(int(100 * n / total))
        geom = QgsGeometry(feicao.geometry())
        if geom.isNull() or geom.isEmpty():
            continue
        geom_area = QgsGeometry(geom)
        geom_area.transform(para_area_fonte)
        area_poligono_ha = geom_area.area() / 10000.0
        resumo[feicao.id()] = {"rotulo": rotulo_do_poligono(feicao), "area_ha": area_poligono_ha, "geom": QgsGeometry(geom)}
        for camada, indice, para_area, para_camada in indices:
            geom_na_camada = QgsGeometry(geom)
            geom_na_camada.transform(para_camada)
            for fid in indice.intersects(geom_na_camada.boundingBox()):
                outra = camada.getFeature(fid)
                og = outra.geometry()
                if og.isNull() or not og.intersects(geom_na_camada):
                    continue
                inter = geom_na_camada.intersection(og)
                if inter.isNull() or inter.isEmpty():
                    continue
                inter_area = QgsGeometry(inter)
                inter_area.transform(para_area)
                ha = inter_area.area() / 10000.0
                if ha < area_minima_ha:
                    continue
                nome, codigo = descricao_da_feicao(outra)
                para_wgs = QgsCoordinateTransform(camada.crs(), QgsCoordinateReferenceSystem("EPSG:4326"), ctx)
                inter_wgs = QgsGeometry(inter)
                inter_wgs.transform(para_wgs)
                resultados.append({
                    "poligono_id": feicao.id(), "poligono": resumo[feicao.id()]["rotulo"], "camada": camada.name(),
                    "feicao": nome, "codigo": codigo, "area_ha": ha,
                    "percentual": (100.0 * ha / area_poligono_ha) if area_poligono_ha > 0 else 0.0,
                    "geom": inter_wgs})
    if progresso:
        progresso(100)
    resultados.sort(key=lambda r: (-r["percentual"], r["poligono"]))
    return resultados, resumo


# ---------------------------------------------------------------------------------------------------------------------
# Relatório em PDF
# ---------------------------------------------------------------------------------------------------------------------
def _esc(texto):
    return (str(texto or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _fmt_ha(v):
    return "{:,.2f}".format(v).replace(",", "X").replace(".", ",").replace("X", ".")


def croqui_png(geom_poligono, geoms_sobrepostas, largura=1000, altura=640, com_satelite=True):
    """Imagem (QImage) do polígono do Declara (contorno amarelo) com as sobreposições em vermelho."""
    crs = QgsCoordinateReferenceSystem("EPSG:4326")
    def temporaria(geoms, cor, contorno, largura_linha):
        c = QgsVectorLayer("MultiPolygon?crs=EPSG:4326", "t", "memory")
        novas = []
        for g in geoms:
            gg = QgsGeometry(g)
            if not gg.isMultipart():
                gg.convertToMultiType()
            f = QgsFeature(c.fields())
            f.setGeometry(gg)
            novas.append(f)
        c.dataProvider().addFeatures(novas)
        c.renderer().setSymbol(QgsFillSymbol.createSimple({
            "color": cor, "outline_color": contorno, "outline_width": largura_linha}))
        return c
    camadas = [temporaria(geoms_sobrepostas, "220,38,38,120", "#B91C1C", "0.5"),
               temporaria([geom_poligono], "255,212,0,25", "#FFD400", "0.9")]
    satelite = None
    if com_satelite:
        satelite = QgsRasterLayer(ESRI_SATELITE, "Satélite", "wms")
        if satelite.isValid():
            camadas.append(satelite)
    config = QgsMapSettings()
    config.setDestinationCrs(crs)
    config.setOutputSize(QtCore.QSize(largura, altura))
    config.setBackgroundColor(QtGui.QColor(236, 240, 236))
    extensao = geom_poligono.boundingBox()
    extensao.scale(1.35)
    # mantém a proporção da imagem: sem isso o QGIS encaixa por conta própria
    config.setExtent(extensao)
    config.setLayers(camadas)
    trabalho = QgsMapRendererParallelJob(config)
    trabalho.start()
    trabalho.waitForFinished()
    return trabalho.renderedImage()


def gerar_relatorio_pdf(caminho, resultados, resumo, nome_fonte, nomes_comparadas, modo, com_satelite=True, progresso=None):
    """Relatório de sobreposição: resumo, uma seção por polígono com sobreposição (croqui + tabela) e a lista dos sem."""
    documento = montar_documento(resultados, resumo, nome_fonte, nomes_comparadas, modo, com_satelite, progresso)
    impressora = QPrinter(QPrinter.PrinterMode.HighResolution)
    impressora.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    impressora.setOutputFileName(caminho)
    try:
        impressora.setPageSize(QtGui.QPageSize(QtGui.QPageSize.PageSizeId.A4))
        impressora.setPageMargins(QtCore.QMarginsF(14, 14, 14, 14), QtGui.QPageLayout.Unit.Millimeter)
    except Exception:  # versões antigas do Qt
        impressora.setPaperSize(QPrinter.PageSize.A4)
        impressora.setPageMargins(14, 14, 14, 14, QPrinter.Unit.Millimeter)
    documento.print_(impressora)
    return caminho


def montar_documento(resultados, resumo, nome_fonte, nomes_comparadas, modo, com_satelite=True, progresso=None):
    documento = QtGui.QTextDocument()
    por_poligono = {}
    for r in resultados:
        por_poligono.setdefault(r["poligono_id"], []).append(r)
    com_sobreposicao = [i for i in resumo if i in por_poligono]
    sem_sobreposicao = [i for i in resumo if i not in por_poligono]
    agora = datetime.now().strftime("%d/%m/%Y %H:%M")

    html = [
        "<style>body{font-family:Arial;font-size:9.5pt;color:#1b241d} h1{color:#16803a;font-size:17pt;margin-bottom:0}"
        " h2{color:#16803a;font-size:12pt;border-bottom:1px solid #16803a;margin-top:14pt} table{border-collapse:collapse;width:100%}"
        " th{background:#16803a;color:#fff;font-size:8.5pt;padding:3px;border:1px solid #16803a}"
        " td{border:1px solid #bbb;padding:3px;font-size:8.5pt} .aviso{background:#fff8e1;border:1px solid #e0c060;padding:6px;font-size:8.5pt}"
        " .mudo{color:#555;font-size:8.5pt}</style>",
        "<h1>Relatório de sobreposição</h1>",
        "<p class='mudo'>Declara Rural × camadas do projeto QGIS · gerado em {} · plugin Coleta Rural</p>".format(agora),
        "<h2>Resumo</h2>",
        "<table><tr><td width='38%'><b>Polígonos analisados (Declara Rural)</b></td><td>{} — camada “{}”</td></tr>"
        "<tr><td><b>Origem dos polígonos</b></td><td>{}</td></tr>"
        "<tr><td><b>Camadas comparadas</b></td><td>{}</td></tr>"
        "<tr><td><b>Polígonos com sobreposição</b></td><td>{} de {}</td></tr>"
        "<tr><td><b>Ocorrências de sobreposição</b></td><td>{}</td></tr></table>".format(
            len(resumo), _esc(nome_fonte), _esc(modo), _esc("; ".join(nomes_comparadas) or "—"),
            len(com_sobreposicao), len(resumo), len(resultados)),
        "<p class='aviso'>Referência técnica, não é certificação nem prova de irregularidade. A sobreposição foi calculada entre os "
        "contornos como estão nas camadas carregadas no projeto (dados públicos do INCRA/SIGEF, SICAR e outros, na data em que foram "
        "baixados) e os contornos informados pelo declarante no Declara Rural, que não têm valor de georreferenciamento. "
        "Sobreposições pequenas entre vizinhos são comuns. Áreas medidas em SIRGAS 2000 / Brasil Policônica (EPSG:5880); "
        "sobreposições menores que {} ha não são listadas.</p>".format(str(AREA_MINIMA_HA).replace(".", ",")),
    ]

    for n, pid in enumerate(com_sobreposicao):
        if progresso:
            progresso(int(100 * n / max(1, len(com_sobreposicao))))
        info = resumo[pid]
        linhas = por_poligono[pid]
        html.append("<h2>{}</h2><p class='mudo'>Área do polígono: {} ha · {} sobreposição(ões)</p>".format(
            _esc(info["rotulo"]), _fmt_ha(info["area_ha"]), len(linhas)))
        imagem = croqui_png(info["geom"], [r["geom"] for r in linhas], com_satelite=com_satelite)
        nome_recurso = "croqui-{}".format(n)
        documento.addResource(QtGui.QTextDocument.ResourceType.ImageResource, QtCore.QUrl(nome_recurso), imagem)
        html.append("<p><img src='{}' width='640'></p><p class='mudo'>Contorno amarelo: polígono do Declara Rural · vermelho: "
                    "sobreposição.{}</p>".format(nome_recurso, " " + CREDITO_SATELITE if com_satelite else ""))
        html.append("<table><tr><th>Camada</th><th>Feição</th><th>Código</th><th>Área sobreposta (ha)</th><th>% do polígono</th></tr>")
        for r in linhas:
            html.append("<tr><td>{}</td><td>{}</td><td>{}</td><td align='right'>{}</td><td align='right'>{}%</td></tr>".format(
                _esc(r["camada"]), _esc(r["feicao"]), _esc(r["codigo"]), _fmt_ha(r["area_ha"]),
                "{:.1f}".format(r["percentual"]).replace(".", ",")))
        html.append("</table>")

    if sem_sobreposicao:
        html.append("<h2>Sem sobreposição ({})</h2><p class='mudo'>{}</p>".format(
            len(sem_sobreposicao), _esc("; ".join(resumo[i]["rotulo"] for i in sem_sobreposicao))))
    html.append("<p class='mudo'>Relatório gerado pelo plugin Coleta Rural a partir dos dados do Declara Rural. "
                "Não contém nome completo nem CPF de ninguém.</p>")

    documento.setHtml("".join(html))
    return documento


# ---------------------------------------------------------------------------------------------------------------------
# Aba (interface)
# ---------------------------------------------------------------------------------------------------------------------
class AbaDeclaraRural(QtWidgets.QWidget):

    def __init__(self, iface=None, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.camada_declara = None
        self._consultas = {}  # id da camada pública -> (caixa, uf, município) da busca, para atualizar
        self._tarefa = None
        self._montar()

    # ---- interface
    def _montar(self):
        raiz = QtWidgets.QVBoxLayout(self)
        rolagem = QtWidgets.QScrollArea()
        rolagem.setWidgetResizable(True)
        conteudo = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(conteudo)
        rolagem.setWidget(conteudo)
        raiz.addWidget(rolagem)

        # 1) acesso
        caixa1 = QtWidgets.QGroupBox("1. Trazer polígonos do Declara Rural")
        l1 = QtWidgets.QFormLayout(caixa1)
        self.modo = QtWidgets.QComboBox()
        self.modo.addItems(["Público (mapa público, sem senha)", "Administrador (repositório cadastral, com senha)"])
        l1.addRow("Acesso:", self.modo)
        self.uf = QtWidgets.QComboBox()
        self.uf.addItem("— área visível no mapa do QGIS —", "")
        for sigla in sorted(BBOX_UF):
            self.uf.addItem(sigla, sigla)
        l1.addRow("Estado:", self.uf)
        self.municipio = QtWidgets.QLineEdit()
        self.municipio.setPlaceholderText("opcional: parte do nome do município")
        l1.addRow("Município:", self.municipio)

        self.caixa_admin = QtWidgets.QGroupBox("Conexão do administrador (a senha não é gravada)")
        la = QtWidgets.QFormLayout(self.caixa_admin)
        cfg = QSettings()
        self.host = QtWidgets.QLineEdit(cfg.value("coleta_rural/declara/host", ""))
        self.host.setPlaceholderText("servidor do Supabase (Session pooler)")
        self.porta = QtWidgets.QLineEdit(cfg.value("coleta_rural/declara/porta", "5432"))
        self.banco = QtWidgets.QLineEdit(cfg.value("coleta_rural/declara/banco", "postgres"))
        self.usuario = QtWidgets.QLineEdit(cfg.value("coleta_rural/declara/usuario", "dr_leitor.{}".format(DR_REF)))
        self.senha = QtWidgets.QLineEdit()
        self.senha.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.senha.setPlaceholderText("digite aqui; não fica salva")
        self.visao = QtWidgets.QComboBox()
        self.visao.addItem("poligonos — contornos assinados (com mais atributos)", "poligonos")
        self.visao.addItem("cadastro — repositório cadastral completo", "cadastro")
        for rotulo, campo in (("Servidor:", self.host), ("Porta:", self.porta), ("Banco:", self.banco),
                              ("Usuário:", self.usuario), ("Senha:", self.senha), ("Visão:", self.visao)):
            la.addRow(rotulo, campo)
        l1.addRow(self.caixa_admin)
        self.modo.currentIndexChanged.connect(self._modo_alterado)

        self.botao_carregar = QtWidgets.QPushButton("Carregar como camada no projeto")
        self.botao_carregar.clicked.connect(self.carregar)
        self.botao_atualizar = QtWidgets.QPushButton("Atualizar camada (buscar de novo no banco)")
        self.botao_atualizar.clicked.connect(self.atualizar)
        l1.addRow(self.botao_carregar)
        l1.addRow(self.botao_atualizar)
        lay.addWidget(caixa1)

        # 2) relatório do polígono selecionado
        caixa2 = QtWidgets.QGroupBox("2. Relatório de sobreposição de um polígono")
        l2 = QtWidgets.QVBoxLayout(caixa2)
        explicacao = QtWidgets.QLabel(
            "Selecione UM polígono do Declara Rural no mapa. O relatório compara esse polígono com as outras camadas "
            "de polígonos do projeto (SIGEF, CAR, assentamentos...).")
        explicacao.setWordWrap(True)
        l2.addWidget(explicacao)
        self.botao_selecionar = QtWidgets.QPushButton("Selecionar polígono no mapa")
        self.botao_selecionar.clicked.connect(self.selecionar_no_mapa)
        l2.addWidget(self.botao_selecionar)
        self.satelite = QtWidgets.QCheckBox("Croqui com satélite (precisa de internet)")
        self.satelite.setChecked(True)
        l2.addWidget(self.satelite)
        self.botao_pdf = QtWidgets.QPushButton("Gerar relatório em PDF do polígono selecionado")
        self.botao_pdf.clicked.connect(self.gerar_pdf)
        l2.addWidget(self.botao_pdf)
        lay.addWidget(caixa2)

        self.barra = QtWidgets.QProgressBar()
        self.barra.setVisible(False)
        lay.addWidget(self.barra)
        self.estado = QtWidgets.QLabel("")
        self.estado.setWordWrap(True)
        lay.addWidget(self.estado)
        lay.addStretch(1)

        self._modo_alterado()

    def _modo_alterado(self):
        self.caixa_admin.setVisible(self.modo.currentIndex() == 1)

    def _dizer(self, texto, erro=False):
        self.estado.setStyleSheet("color:#b42318" if erro else "color:#16803a")
        self.estado.setText(texto)
        if self.iface is not None:
            try:
                nivel = 2 if erro else 3
                self.iface.messageBar().pushMessage("Declara Rural", texto, level=nivel, duration=8)
            except Exception:
                pass

    def _ocupado(self, sim):
        for b in (self.botao_carregar, self.botao_atualizar, self.botao_selecionar, self.botao_pdf):
            b.setEnabled(not sim)
        self.barra.setVisible(sim)
        if sim:
            self.barra.setRange(0, 0)
        QtWidgets.QApplication.processEvents()

    # ---- camadas do projeto
    def _camadas_poligono(self):
        return [c for c in QgsProject.instance().mapLayers().values()
                if isinstance(c, QgsVectorLayer) and c.isValid() and c.geometryType() == QgsWkbTypes.GeometryType.PolygonGeometry]

    @staticmethod
    def _eh_declara(camada):
        return camada.customProperty("declara_rural") is not None

    # ---- 1) carregar
    def _caixa_pedida(self):
        uf = self.uf.currentData()
        if uf:
            return BBOX_UF[uf]
        if self.iface is not None:
            e = self.iface.mapCanvas().extent()
            destino = QgsCoordinateReferenceSystem("EPSG:4326")
            t = QgsCoordinateTransform(self.iface.mapCanvas().mapSettings().destinationCrs(), destino, QgsProject.instance())
            e = t.transformBoundingBox(e)
            return (e.xMinimum(), e.yMinimum(), e.xMaximum(), e.yMaximum())
        return None

    def carregar(self):
        if self.modo.currentIndex() == 1:
            return self._carregar_administrador()
        caixa = self._caixa_pedida()
        if caixa is None:
            self._dizer("Escolha um estado.", erro=True)
            return
        if (caixa[2] - caixa[0]) > 25 or (caixa[3] - caixa[1]) > 25:
            self._dizer("A área visível é grande demais. Escolha um estado ou aproxime o mapa.", erro=True)
            return
        self._buscar_publico(caixa, self.uf.currentData() or "", self.municipio.text())

    def _buscar_publico(self, caixa, uf, municipio, camada=None):
        """Busca os polígonos públicos; cria a camada no projeto, ou (se `camada` vier) atualiza o conteúdo dela."""
        self._ocupado(True)
        self._dizer("Buscando os polígonos públicos do Declara Rural...")

        def trabalho(tarefa):
            return buscar_publico(caixa, cancelado=tarefa.isCanceled)

        def terminou(excecao, resultado=None):
            self._ocupado(False)
            if excecao is not None:
                self._dizer("Não foi possível buscar agora (internet ou serviço do Declara Rural): {}".format(excecao), erro=True)
                return
            feicoes = list(filtrar_feicoes(resultado.values(), uf, municipio))
            if camada is not None:
                total = substituir_feicoes(camada, feicoes)
                self._dizer("Camada “{}” atualizada: {} polígono(s) público(s) agora.".format(camada.name(), total))
                return
            if not feicoes:
                self._dizer("Nenhum polígono público do Declara Rural nessa região"
                            + (" (município {})".format(municipio) if municipio else "") + ".", erro=True)
                return
            nome = "Declara Rural — públicos{}".format(" " + uf if uf else "")
            nova = camada_publica(feicoes, nome)
            QgsProject.instance().addMapLayer(nova)
            self.camada_declara = nova
            self._consultas[nova.id()] = (caixa, uf, municipio)
            self._dizer("{} polígono(s) público(s) do Declara Rural adicionados ao projeto.".format(len(feicoes)))

        self._executar(trabalho, terminou, "Declara Rural: buscar polígonos públicos")

    # ---- atualizar uma camada já carregada
    def _camada_para_atualizar(self):
        """A camada do Declara Rural ativa no QGIS; senão a última carregada; senão a primeira que houver."""
        projeto = QgsProject.instance()
        ativa = self.iface.activeLayer() if self.iface is not None else None
        if ativa is not None and self._eh_declara(ativa):
            return ativa
        try:
            if self.camada_declara is not None and projeto.mapLayer(self.camada_declara.id()) is not None:
                return self.camada_declara
        except RuntimeError:  # a camada foi removida do projeto
            self.camada_declara = None
        return next((c for c in self._camadas_poligono() if self._eh_declara(c)), None)

    def atualizar(self):
        camada = self._camada_para_atualizar()
        if camada is None:
            self._dizer("Não há camada do Declara Rural no projeto. Use “Carregar como camada no projeto”.", erro=True)
            return
        if camada.customProperty("declara_rural") == "administrador":
            # camada ligada direto ao PostGIS: basta reler (usa a conexão já aberta, sem pedir a senha de novo)
            camada.dataProvider().reloadData()
            camada.updateExtents()
            camada.triggerRepaint()
            if self.iface is not None:
                self.iface.mapCanvas().refresh()
            self._dizer("Camada “{}” atualizada a partir do banco: {} polígono(s).".format(camada.name(), camada.featureCount()))
            return
        consulta = self._consultas.get(camada.id())
        if consulta is None:
            self._dizer("Não sei qual busca gerou a camada “{}”. Carregue de novo pelo passo 1.".format(camada.name()), erro=True)
            return
        self._buscar_publico(*consulta, camada=camada)

    def _carregar_administrador(self):
        if not self.host.text().strip() or not self.senha.text():
            self._dizer("Informe o servidor e a senha do administrador (a senha não é gravada).", erro=True)
            return
        cfg = QSettings()
        cfg.setValue("coleta_rural/declara/host", self.host.text().strip())
        cfg.setValue("coleta_rural/declara/porta", self.porta.text().strip() or "5432")
        cfg.setValue("coleta_rural/declara/banco", self.banco.text().strip() or "postgres")
        cfg.setValue("coleta_rural/declara/usuario", self.usuario.text().strip())
        # a senha NUNCA vai para QSettings nem para o projeto
        camada = camada_administrador(self.host.text().strip(), self.porta.text().strip() or "5432",
                                      self.banco.text().strip() or "postgres", self.usuario.text().strip(),
                                      self.senha.text(), self.visao.currentData(),
                                      condicao_sql(self.uf.currentData() or "", self.municipio.text()))
        if not camada.isValid():
            self._dizer("Não consegui abrir a visão no banco. Confira servidor, porta, usuário (dr_leitor.<projeto>) e senha.", erro=True)
            return
        QgsProject.instance().addMapLayer(camada)
        self.camada_declara = camada
        self._dizer("Camada do administrador adicionada ao projeto ({} feições). Ao salvar o projeto, a senha não é gravada.".format(
            camada.featureCount()))

    def _executar(self, trabalho, terminou, descricao):
        def corpo(tarefa):
            return trabalho(tarefa)

        def fim(excecao, resultado=None):
            terminou(excecao, resultado)

        self._tarefa = QgsTask.fromFunction(descricao, lambda tarefa: corpo(tarefa), on_finished=fim)
        QgsApplication.taskManager().addTask(self._tarefa)

    # ---- 2) polígono selecionado -> relatório
    def selecionar_no_mapa(self):
        """Ativa a camada do Declara Rural e a ferramenta de seleção do QGIS."""
        if self.iface is None:
            return
        camada = self.camada_declara
        if camada is None or QgsProject.instance().mapLayer(camada.id()) is None:
            camada = next((c for c in self._camadas_poligono() if self._eh_declara(c)), None)
        if camada is None:
            self._dizer("Carregue os polígonos do Declara Rural primeiro (passo 1).", erro=True)
            return
        self.iface.setActiveLayer(camada)
        self.iface.actionSelect().trigger()
        self._dizer("Clique no polígono desejado no mapa do QGIS e depois gere o relatório.")

    def _poligono_selecionado(self):
        """(camada, feição) do único polígono selecionado, ou None (e avisa o motivo)."""
        com_selecao = [c for c in self._camadas_poligono() if c.selectedFeatureCount() > 0]
        ativa = self.iface.activeLayer() if self.iface is not None else None
        if ativa in com_selecao:
            camada = ativa
        else:
            declaras = [c for c in com_selecao if self._eh_declara(c)]
            candidatas = declaras or com_selecao
            if not candidatas:
                self._dizer("Selecione um polígono do Declara Rural no mapa (botão \u201cSelecionar polígono no mapa\u201d).", erro=True)
                return None
            if len(candidatas) > 1:
                self._dizer("Há polígonos selecionados em mais de uma camada. Deixe selecionado só o do Declara Rural.", erro=True)
                return None
            camada = candidatas[0]
        if camada.selectedFeatureCount() != 1:
            self._dizer("Há {} polígonos selecionados em \u201c{}\u201d. Selecione apenas um.".format(
                camada.selectedFeatureCount(), camada.name()), erro=True)
            return None
        return camada, next(camada.getSelectedFeatures())

    def _camadas_para_comparar(self, fonte):
        """Todas as outras camadas de polígonos do projeto (menos as do próprio Declara Rural)."""
        return [c for c in self._camadas_poligono()
                if c != fonte and not self._eh_declara(c) and c.featureCount() > 0]

    def gerar_pdf(self):
        escolhido = self._poligono_selecionado()
        if escolhido is None:
            return
        fonte, _ = escolhido
        comparadas = self._camadas_para_comparar(fonte)
        if not comparadas:
            self._dizer("Carregue no projeto ao menos uma camada de polígonos para comparar (por exemplo, o SIGEF ou o CAR).", erro=True)
            return
        sugestao = os.path.join(os.path.expanduser("~"), "Relatorio-sobreposicao-Declara-Rural-{}.pdf".format(
            datetime.now().strftime("%Y%m%d-%H%M")))
        caminho, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Salvar relatório em PDF", sugestao, "PDF (*.pdf)")
        if not caminho:
            return
        self._ocupado(True)
        self.barra.setRange(0, 100)
        self._dizer("Calculando a sobreposição e gerando o relatório...")
        try:
            resultados, resumo = analisar_sobreposicao(
                fonte, comparadas, somente_selecionadas=True,
                progresso=lambda p: (self.barra.setValue(p // 2), QtWidgets.QApplication.processEvents()))
            modo = ("Administrador (repositório cadastral)" if fonte.customProperty("declara_rural") == "administrador"
                    else "Público (mapa público do Declara Rural)")
            gerar_relatorio_pdf(caminho, resultados, resumo, fonte.name(), [c.name() for c in comparadas], modo,
                                self.satelite.isChecked(),
                                progresso=lambda p: (self.barra.setValue(50 + p // 2), QtWidgets.QApplication.processEvents()))
        except Exception as erro:  # camada com geometria inválida, sem internet no croqui etc.
            self._ocupado(False)
            self._dizer("Não foi possível gerar o relatório: {}".format(erro), erro=True)
            return
        self._ocupado(False)
        com = len({r["poligono_id"] for r in resultados})
        self._dizer("Relatório salvo em {} — {} (comparado com {} camada(s)).".format(
            caminho, "com sobreposição" if com else "sem sobreposição", len(comparadas)))
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(caminho))


def instalar(dialogo, titulo="Declara Rural"):
    """Acrescenta a aba ao QTabWidget do diálogo principal do plugin (dialogo.tabWidget). Devolve a aba."""
    aba = AbaDeclaraRural(getattr(dialogo, "iface", None), dialogo)
    dialogo.tabWidget.addTab(aba, titulo)
    return aba

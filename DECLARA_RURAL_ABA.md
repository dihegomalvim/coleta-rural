# Aba "Declara Rural" (módulo `declara_rural_aba.py`)

Arquivo novo e independente: não altera nenhum outro arquivo do plugin. Para ligar a aba ao diálogo principal,
acrescente estas duas linhas no fim do `__init__` de `coleta_rural_dialog.py` (depois de `self.tabWidget` existir):

```python
from . import declara_rural_aba
declara_rural_aba.instalar(self)
```

Se o plugin for empacotado (zip), inclua `declara_rural_aba.py` na lista de arquivos.

## O que a aba faz

1. **Trazer polígonos do Declara Rural** como camada do projeto:
   * **Público**: contornos do mapa público (função `dr_mapa_publico`, a mesma do site; sem senha). Região = estado
     escolhido ou área visível no mapa; filtro opcional por município. A busca divide a região e repete quando vem cheia.
     Atributos: id, nome (só o primeiro nome, e só com aceite), imovel, municipio, uf, area_ha.
   * **Administrador**: conexão direta ao PostGIS do Supabase com o usuário de leitura `dr_leitor.<projeto>` (schema
     `dr_admin`, visões `poligonos` ou `cadastro`). A senha é digitada na aba, fica só na memória e **não é gravada** nem
     em configurações nem no projeto. Servidor/porta/banco/usuário ficam lembrados (QSettings).
   * **Atualizar camada**: o botão busca de novo no banco e atualiza a mesma camada (polígonos criados, alterados ou
     removidos lá aparecem). No público repete a busca de origem (mesmo estado/área/município) e troca o conteúdo da
     camada; no administrador relê a conexão já aberta, sem pedir a senha de novo. Vale para a camada ativa do Declara
     Rural no QGIS ou, se não houver, a última carregada.
2. **Relatório de sobreposição de um polígono**: o usuário seleciona **um** polígono do Declara Rural no mapa (o botão
   "Selecionar polígono no mapa" ativa a camada e a ferramenta de seleção do QGIS) e clica em "Gerar relatório em PDF
   do polígono selecionado". O polígono é comparado automaticamente com **todas as outras camadas de polígonos do
   projeto** (SIGEF, CAR, assentamentos...; as camadas do próprio Declara Rural ficam de fora), sem escolher camadas.
   Áreas medidas em EPSG:5880, sobreposições abaixo de 0,01 ha ignoradas. Só as feições das camadas que tocam o
   polígono entram no cálculo (camadas nacionais não são varridas inteiras).
3. **PDF**: resumo, croqui sobre satélite Esri com o contorno amarelo e a sobreposição em vermelho, tabela com camada,
   feição, código, área sobreposta e % do polígono (ou a indicação de que não há sobreposição).

## Cuidados (LGPD)

* O relatório identifica o polígono por **imóvel — município/UF** (ou código). Nunca imprime nome de pessoa nem CPF,
  mesmo no modo administrador.
* No modo público só aparecem os contornos que o declarante aceitou publicar.
* O relatório é referência técnica, não certificação; a aba avisa isso no PDF.

## Testado

QGIS 3.40.8 (Python do próprio QGIS): busca real no mapa público (versão anterior da aba); fluxo atual com camadas
fictícias (um polígono selecionado, camada com sobreposição conhecida, camada distante): mensagens de erro (nenhum,
dois polígonos, sem camada para comparar), PDF gerado e área sobreposta conferida por cálculo independente
(31,9575 ha = 25,0%); botão Atualizar camada (público com busca simulada e administrador simulado com GeoPackage). O modo administrador foi testado só até a recusa sem senha: a conexão real exige a senha do
`dr_leitor`, que só o administrador tem.

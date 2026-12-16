import csv
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from src.loader import load_csv, load_json
from src.norm import (
    converter_data,
    converter_valor,
    normalizar_nome,
    normalizar_processo,
    valor_foi_normalizado,
)
from src.prazo import calcular_prazo
from src.validacao import classificar_eventos

DIRETORIO_PROJETO = Path(__file__).resolve().parent.parent
DIRETORIO_DADOS = DIRETORIO_PROJETO / "dados"
DIRETORIO_SAIDA = DIRETORIO_PROJETO / "saida"

ARQUIVOS = {
    "pagamentos": DIRETORIO_DADOS / "pagamentos.json",
    "apresentacoes": DIRETORIO_DADOS / "apresentacoes.json",
    "tribunal": DIRETORIO_DADOS / "tribunal.csv",
    "hub": DIRETORIO_DADOS / "hub.csv",
}

# Os formatos documentados e os formatos encontrados
# nos arquivos podem ser diferentes.
CONTRATOS_DOCUMENTADOS = {
    "tribunal": {"delimitador": ",", "encoding": "utf-8"},
}
ARQUIVOS_NAO_DOCUMENTADOS = {"apresentacoes", "hub"}

ARQUIVOS_JSON = {"pagamentos", "apresentacoes"}

CATEGORIAS = (
    "importaveis",
    "corrigidos",
    "descartados",
    "pendentes",
    "aprovados_sem_alteracao",
)


def _converter_saida(valor):
    """Converte Decimal e datas para texto na hora de gravar."""
    if isinstance(valor, Decimal):
        return str(valor)

    if isinstance(valor, (date, datetime)):
        return valor.isoformat()

    return valor


def serializar_json(valor):
    """Converte tipos não nativos em texto para serialização em JSON."""
    if isinstance(valor, (date, datetime, Decimal)):
        return _converter_saida(valor)

    raise TypeError(
        f"Tipo não serializável: {type(valor).__name__}"
    )


def salvar_json(caminho, conteudo):
    """Grava um conteúdo JSON em UTF-8, criando o diretório de destino."""
    caminho.parent.mkdir(parents=True, exist_ok=True)

    with caminho.open("w", encoding="utf-8") as arquivo:
        json.dump(
            conteudo,
            arquivo,
            ensure_ascii=False,
            indent=4,
            default=serializar_json,
        )


def salvar_csv(caminho, registros):
    """Grava registros em CSV com vírgula, convertendo datas e decimais."""
    caminho.parent.mkdir(parents=True, exist_ok=True)

    if not registros:
        caminho.write_text("", encoding="utf-8")
        return

    colunas = list(registros[0].keys())

    with caminho.open("w", encoding="utf-8", newline="") as arquivo:
        escritor = csv.DictWriter(
            arquivo,
            fieldnames=colunas,
            delimiter=",",
            extrasaction="ignore",
        )
        escritor.writeheader()

        for registro in registros:
            escritor.writerow({
                coluna: _converter_saida(registro.get(coluna))
                for coluna in colunas
            })


def carregar_json(caminho):
    """Lê um arquivo JSON em UTF-8, ignorando eventual BOM."""
    caminho = Path(caminho)
    if not caminho.exists():
        raise FileNotFoundError(
            f"Arquivo não encontrado: {caminho}"
        )

    return load_json(caminho)


def carregar_csv_com_metadados(caminho):
    """Lê um CSV via ``src.loader.load_csv`` e retorna registros e metadados."""
    caminho = Path(caminho)
    if not caminho.exists():
        raise FileNotFoundError(
            f"Arquivo não encontrado: {caminho}"
        )

    df = load_csv(caminho)
    return df.to_dict(orient="records"), dict(df.attrs)


def carregar_csv(caminho):
    """Lê um CSV detectando a codificação e o delimitador."""
    registros, attrs = carregar_csv_com_metadados(caminho)
    return registros, attrs["delimiter"]


def preparar_resultado():
    """Cria a estrutura vazia de classificação de uma fonte de dados."""
    return {categoria: [] for categoria in CATEGORIAS}


def registrar_pendente(resultado, indice, registro, motivos):
    """Registra um registro que não pôde ser importado, com os motivos."""
    resultado["pendentes"].append({
        "indice": indice,
        "registro": registro,
        "motivos": motivos,
    })


def obter_campo(registro, alternativas):
    """Procura um campo aceitando nomes alternativos."""
    for nome in alternativas:
        if nome in registro:
            return nome, registro[nome]

    return None, None


def resumir_resultado(resultado):
    """Conta quantos registros caíram em cada categoria."""
    return {
        categoria: len(resultado[categoria])
        for categoria in CATEGORIAS
    }


def _classificar(registros, normalizar, motivo_duplicata, motivo_conflito):
    """Aplica a normalização de cada registro e resolve duplicatas por processo.

    Agrupa todos os registros válidos pela chave antes de decidir: se todas as
    ocorrências normalizadas forem idênticas, mantém a primeira e descarta as
    demais; se houver divergência de conteúdo, envia todas para pendências.
    """
    resultado = preparar_resultado()
    grupos = {}

    for indice, registro in enumerate(registros):
        if not isinstance(registro, dict):
            registrar_pendente(
                resultado,
                indice,
                registro,
                ["Registro não é um objeto JSON."],
            )
            continue

        processo, normalizado, motivos, ajustes = normalizar(registro)

        if motivos:
            registrar_pendente(resultado, indice, registro, motivos)
            continue

        grupos.setdefault(processo, []).append({
            "indice": indice,
            "original": registro,
            "normalizado": normalizado,
            "ajustes": ajustes,
        })

    for itens in grupos.values():
        primeiro = itens[0]
        todos_identicos = all(
            item["normalizado"] == primeiro["normalizado"]
            for item in itens[1:]
        )

        if not todos_identicos:
            for item in itens:
                registrar_pendente(
                    resultado,
                    item["indice"],
                    item["original"],
                    [motivo_conflito],
                )
            continue

        resultado["importaveis"].append(primeiro["normalizado"])

        if primeiro["ajustes"]:
            resultado["corrigidos"].append({
                "indice": primeiro["indice"],
                "original": primeiro["original"],
                "normalizado": primeiro["normalizado"],
                "ajustes": primeiro["ajustes"],
            })
        else:
            resultado["aprovados_sem_alteracao"].append({
                "indice": primeiro["indice"],
            })

        for item in itens[1:]:
            resultado["descartados"].append({
                "indice": item["indice"],
                "registro": item["original"],
                "motivo": motivo_duplicata,
            })

    return resultado


def _normalizar_apresentacao(registro):
    """Normaliza processo e data de um registro de apresentação."""
    motivos = []
    ajustes = []

    campo_processo, processo_original = obter_campo(
        registro,
        ["processo", "numero_processo"],
    )
    campo_data, data_original = obter_campo(
        registro,
        ["apresentado_em", "data_apresentacao", "data_apresentação"],
    )

    processo = normalizar_processo(processo_original)
    data_apresentacao = converter_data(data_original)

    if campo_processo is None:
        motivos.append("Coluna de número do processo ausente.")
    elif processo is None:
        motivos.append("Número do processo inválido.")
    elif processo_original != processo:
        ajustes.append("Número CNJ normalizado.")

    if campo_data is None:
        motivos.append("Coluna de data de apresentação ausente.")
    elif data_apresentacao is None:
        motivos.append("Data de apresentação inválida.")
    elif str(data_original) != data_apresentacao.isoformat():
        ajustes.append("Data de apresentação normalizada.")

    normalizado = dict(registro)

    if campo_processo and processo is not None:
        normalizado[campo_processo] = processo

    if campo_data and data_apresentacao is not None:
        normalizado[campo_data] = data_apresentacao

    return processo, normalizado, motivos, ajustes


def _normalizar_csv(registro, origem):
    """Normaliza processo, ente, valor e (no hub) as datas de um registro CSV."""
    motivos = []
    ajustes = []

    campo_processo, processo_original = obter_campo(
        registro,
        ["numero_processo", "processo"],
    )
    campo_ente, ente_original = obter_campo(
        registro,
        ["ente_devedor", "ente"],
    )
    campo_valor, valor_original = obter_campo(
        registro,
        ["valor_face", "valor"],
    )

    if campo_processo is None:
        motivos.append("Coluna de número do processo ausente.")

    if campo_ente is None:
        motivos.append("Coluna ente_devedor ausente.")

    if campo_valor is None:
        motivos.append("Coluna de valor ausente.")

    processo = normalizar_processo(processo_original)
    ente = normalizar_nome(ente_original)
    valor = converter_valor(valor_original)

    if campo_processo and processo is None:
        motivos.append("Número do processo inválido.")
    elif processo is not None and processo != processo_original:
        ajustes.append("Número CNJ normalizado.")

    if campo_ente and not ente:
        motivos.append("Ente devedor ausente ou inválido.")
    elif campo_ente and ente != ente_original:
        ajustes.append("Nome do ente devedor normalizado.")

    if campo_valor and valor is None:
        motivos.append("Valor ausente ou inválido.")
    elif valor is not None and valor < 0:
        motivos.append("Valor negativo.")
    elif valor is not None and valor_foi_normalizado(valor_original, valor):
        ajustes.append("Valor monetário normalizado.")

    normalizado = dict(registro)

    if campo_processo and processo is not None:
        normalizado[campo_processo] = processo

    if campo_ente and ente:
        normalizado[campo_ente] = ente

    if campo_valor and valor is not None:
        normalizado[campo_valor] = valor

    if origem == "hub":
        _normalizar_hub(registro, normalizado, motivos, ajustes)

    return processo, normalizado, motivos, ajustes


def _normalizar_hub(registro, normalizado, motivos, ajustes):
    """Normaliza as datas e recalcula o prazo constitucional do hub."""
    campo_data, data_original = obter_campo(
        registro,
        ["apresentado_em", "data_apresentacao", "data_apresentação"],
    )
    campo_prazo, prazo_original = obter_campo(
        registro,
        ["prazo_pagamento", "data_prazo"],
    )

    apresentado_em = None

    if campo_data is not None:
        apresentado_em = converter_data(data_original)

        if apresentado_em is None:
            motivos.append(f"Data inválida na coluna {campo_data}.")
        else:
            normalizado[campo_data] = apresentado_em

            if str(data_original) != apresentado_em.isoformat():
                ajustes.append(f"Data da coluna {campo_data} normalizada.")

    if apresentado_em is not None:
        esperado = calcular_prazo(apresentado_em)
        chave_prazo = campo_prazo or "prazo_pagamento"
        prazo_atual = converter_data(prazo_original) if campo_prazo else None

        normalizado[chave_prazo] = esperado

        if prazo_atual != esperado:
            ajustes.append(
                "Prazo de pagamento recalculado pela regra constitucional."
            )
        elif campo_prazo and str(prazo_original) != esperado.isoformat():
            ajustes.append(f"Data da coluna {chave_prazo} normalizada.")

        return

    if campo_prazo is not None:
        prazo = converter_data(prazo_original)

        if prazo is None:
            motivos.append(f"Data inválida na coluna {campo_prazo}.")
        else:
            normalizado[campo_prazo] = prazo

            if str(prazo_original) != prazo.isoformat():
                ajustes.append(f"Data da coluna {campo_prazo} normalizada.")


def limpar_apresentacoes(registros):
    """Normaliza as datas de apresentação e resolve duplicatas por processo."""
    if not isinstance(registros, list):
        raise ValueError(
            "apresentacoes.json deve conter uma lista."
        )

    return _classificar(
        registros,
        _normalizar_apresentacao,
        "Duplicata idêntica de apresentação.",
        "Processo possui apresentações divergentes.",
    )


def limpar_csv(registros, origem):
    """Normaliza processo, ente e valor, e trata duplicatas de tribunal/hub."""
    return _classificar(
        registros,
        lambda registro: _normalizar_csv(registro, origem),
        "Registro duplicado idêntico.",
        "Processo possui registros divergentes na mesma fonte.",
    )


def limpar_pagamentos(registros):
    """Delega a validação e a classificação dos eventos de pagamento."""
    return classificar_eventos(registros)


def _processos(resultado):
    """Extrai os números de processo já normalizados de uma fonte."""
    return {
        registro.get("numero_processo") or registro.get("processo")
        for registro in resultado["importaveis"]
    }


def _indexar_por_processo(resultado):
    """Mapeia número de processo normalizado para o registro importável."""
    if not resultado:
        return {}

    return {
        registro.get("numero_processo") or registro.get("processo"): registro
        for registro in resultado["importaveis"]
        if registro.get("numero_processo") or registro.get("processo")
    }


def _reconciliar_conteudo(resultados):
    """Detecta divergências de ente, valor_face e apresentado_em entre fontes."""
    tribunal = _indexar_por_processo(resultados.get("tribunal"))
    hub = _indexar_por_processo(resultados.get("hub"))
    apresentacoes = _indexar_por_processo(resultados.get("apresentacoes"))

    divergencias = []

    for processo in sorted(set(tribunal) & set(hub)):
        reg_tribunal = tribunal[processo]
        reg_hub = hub[processo]

        ente_tribunal = normalizar_nome(
            reg_tribunal.get("ente_devedor") or reg_tribunal.get("ente") or ""
        )
        ente_hub = normalizar_nome(
            reg_hub.get("ente") or reg_hub.get("ente_devedor") or ""
        )
        if ente_tribunal and ente_hub and ente_tribunal != ente_hub:
            divergencias.append({
                "processo": processo,
                "campo": "ente_devedor",
                "tribunal": ente_tribunal,
                "hub": ente_hub,
            })

        valor_tribunal = converter_valor(
            reg_tribunal.get("valor_face") if "valor_face" in reg_tribunal
            else reg_tribunal.get("valor")
        )
        valor_hub = converter_valor(
            reg_hub.get("valor_face") if "valor_face" in reg_hub
            else reg_hub.get("valor")
        )
        if (
            valor_tribunal is not None
            and valor_hub is not None
            and valor_tribunal != valor_hub
        ):
            divergencias.append({
                "processo": processo,
                "campo": "valor_face",
                "tribunal": valor_tribunal,
                "hub": valor_hub,
                "diferenca": valor_hub - valor_tribunal,
            })

    for processo in sorted(set(hub) & set(apresentacoes)):
        reg_hub = hub[processo]
        reg_apres = apresentacoes[processo]

        _, data_hub_raw = obter_campo(
            reg_hub,
            ["apresentado_em", "data_apresentacao", "data_apresentação"],
        )
        _, data_apres_raw = obter_campo(
            reg_apres,
            ["apresentado_em", "data_apresentacao", "data_apresentação"],
        )
        data_hub = converter_data(data_hub_raw)
        data_apres = converter_data(data_apres_raw)
        if data_hub and data_apres and data_hub != data_apres:
            divergencias.append({
                "processo": processo,
                "campo": "apresentado_em",
                "hub": data_hub,
                "apresentacoes": data_apres,
            })

    return divergencias


def reconciliar_processos(resultados):
    """Compara presença e conteúdo dos processos importados entre as fontes."""
    por_fonte = {
        nome: _processos(resultado)
        for nome, resultado in resultados.items()
    }
    tribunal = por_fonte.get("tribunal", set())

    return {
        "fora_do_tribunal": {
            nome: sorted(processos - tribunal)
            for nome, processos in por_fonte.items()
            if nome != "tribunal" and processos - tribunal
        },
        "tribunal_ausente_em": {
            nome: sorted(tribunal - processos)
            for nome, processos in por_fonte.items()
            if nome != "tribunal" and tribunal - processos
        },
        "divergencias_conteudo": _reconciliar_conteudo(resultados),
    }


def montar_relatorio(resultados, divergencias):
    """Consolida resumo, ajustes, pendências e reconciliação das fontes."""
    relatorio = {
        "arquivos_processados": [
            caminho.name for caminho in ARQUIVOS.values()
        ],
        "resumo": {
            nome: resumir_resultado(resultado)
            for nome, resultado in resultados.items()
        },
    }

    for categoria in ("corrigidos", "descartados", "pendentes",
                      "aprovados_sem_alteracao"):
        relatorio[categoria] = {
            nome: resultado[categoria]
            for nome, resultado in resultados.items()
        }

    relatorio["reconciliacao"] = reconciliar_processos(resultados)
    relatorio["divergencias_documentacao"] = divergencias

    return relatorio


def gravar_saidas(resultados, relatorio):
    """Grava a base limpa de cada fonte e os arquivos de relatório."""
    DIRETORIO_SAIDA.mkdir(parents=True, exist_ok=True)

    for nome, resultado in resultados.items():
        if nome in ARQUIVOS_JSON:
            caminho = DIRETORIO_SAIDA / f"{nome}_limpos.json"
            salvar_json(caminho, resultado["importaveis"])
        else:
            caminho = DIRETORIO_SAIDA / f"{nome}_limpos.csv"
            salvar_csv(caminho, resultado["importaveis"])

    artefatos = {
        "relatorio_limpeza.json": relatorio,
        "registros_descartados.json": relatorio["descartados"],
        "registros_pendentes.json": relatorio["pendentes"],
    }

    for nome, conteudo in artefatos.items():
        salvar_json(DIRETORIO_SAIDA / nome, conteudo)


def imprimir_resumo(resultados, divergencias):
    """Mostra no terminal o resumo da limpeza e os arquivos gerados."""
    print("\nRESUMO DO PROCESSAMENTO")
    print("-" * 60)

    for nome, resultado in resultados.items():
        print(f"\nArquivo: {nome}")

        for categoria, quantidade in resumir_resultado(resultado).items():
            print(f"  {categoria}: {quantidade}")

    print("\nDivergências de documentação:")
    for divergencia in divergencias:
        print(
            f"  {divergencia['arquivo']}: "
            f"{divergencia['problema']}"
        )

    print("\nArquivos gerados:")
    for arquivo in sorted(DIRETORIO_SAIDA.iterdir()):
        if arquivo.is_file():
            print(f"  {arquivo.name}")


def coletar_divergencias_documentacao(resultados, metadados_csv):
    """Resume divergências entre os arquivos recebidos e DOCUMENTACAO_TRIBUNAL.md."""
    divergencias = []

    for origem, contrato in CONTRATOS_DOCUMENTADOS.items():
        attrs = metadados_csv.get(origem)
        if not attrs:
            continue

        delimitador = attrs.get("delimiter")
        if delimitador and delimitador != contrato["delimitador"]:
            divergencias.append({
                "arquivo": ARQUIVOS[origem].name,
                "problema": "Delimitador diferente do documentado.",
                "delimitador_documentado": contrato["delimitador"],
                "delimitador_encontrado": delimitador,
            })

        encoding = attrs.get("encoding")
        if encoding and encoding != contrato["encoding"]:
            divergencias.append({
                "arquivo": ARQUIVOS[origem].name,
                "problema": "Codificação diferente da documentada.",
                "encoding_documentado": contrato["encoding"],
                "encoding_encontrado": encoding,
            })

    for origem in sorted(ARQUIVOS_NAO_DOCUMENTADOS):
        if origem in resultados:
            divergencias.append({
                "arquivo": ARQUIVOS[origem].name,
                "problema": (
                    "Arquivo ausente na documentação do tribunal "
                    "(DOCUMENTACAO_TRIBUNAL.md)."
                ),
            })

    pagamentos = resultados.get("pagamentos", {})
    if any(
        item["registro"].get("tipo") not in (None, "pagamento")
        for item in pagamentos.get("pendentes", [])
        if isinstance(item.get("registro"), dict)
    ):
        divergencias.append({
            "arquivo": ARQUIVOS["pagamentos"].name,
            "problema": (
                "Evento com tipo diferente de 'pagamento' "
                "(ex.: 'estorno'), contrariando a documentação."
            ),
        })

    for origem in ("pagamentos", "tribunal"):
        ajustes = [
            ajuste
            for item in resultados.get(origem, {}).get("corrigidos", [])
            for ajuste in item.get("ajustes", [])
        ]
        if any("CNJ" in a or "processo" in a for a in ajustes):
            divergencias.append({
                "arquivo": ARQUIVOS[origem].name,
                "problema": "Número do processo sem máscara CNJ documentada.",
            })
        if any("Valor" in a for a in ajustes):
            divergencias.append({
                "arquivo": ARQUIVOS[origem].name,
                "problema": (
                    "Valor monetário em texto/formato brasileiro em vez de "
                    "número com ponto decimal."
                ),
            })
        if any("Data" in a for a in ajustes):
            divergencias.append({
                "arquivo": ARQUIVOS[origem].name,
                "problema": "Data fora do padrão AAAA-MM-DD documentado.",
            })

    return divergencias


def executar_limpeza():
    """Executa a limpeza das quatro fontes e grava base e relatório na saída."""
    print("=" * 60)
    print("INICIANDO LIMPEZA DOS ARQUIVOS")
    print("=" * 60)

    resultados = {
        "pagamentos": limpar_pagamentos(
            carregar_json(ARQUIVOS["pagamentos"])
        ),
        "apresentacoes": limpar_apresentacoes(
            carregar_json(ARQUIVOS["apresentacoes"])
        ),
    }
    metadados_csv = {}

    for origem in ("tribunal", "hub"):
        registros, attrs = carregar_csv_com_metadados(ARQUIVOS[origem])
        resultados[origem] = limpar_csv(registros, origem)
        metadados_csv[origem] = attrs

    divergencias = coletar_divergencias_documentacao(resultados, metadados_csv)
    relatorio = montar_relatorio(resultados, divergencias)

    gravar_saidas(resultados, relatorio)
    imprimir_resumo(resultados, divergencias)

    print("\nLIMPEZA FINALIZADA")

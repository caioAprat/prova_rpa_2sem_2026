"""Processamento dos lotes conforme a ordem de regras do enunciado."""

from collections import Counter
from collections.abc import Mapping
import csv
from decimal import Decimal
from logging import Logger
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from config.configuracao import TIPO_CONFIG
from modules.normalizacao import (
    cnpj_valido, digitos_cnpj, formatar_cnpj, normalizar_data, normalizar_valor,
)
from modules.tipos import ResultadoEtapa, Situacao


ENTRADA = ("id_pagamento", "cnpj_fornecedor", "valor", "vencimento")
SAIDA = ("lote", "id_pagamento", "cnpj", "valor", "vencimento", "status")
LOTES = ("lote_01.csv", "lote_02.csv", "lote_03.csv")


def ler_categorias(caminho: Path) -> dict[str, str]:
    with caminho.open("rb") as arquivo:
        livro = load_workbook(arquivo, read_only=True, data_only=True, keep_links=False)
        try:
            aba = livro["fornecedores"] if "fornecedores" in livro.sheetnames else livro.active
            linhas = aba.values
            cabecalho = tuple(str(c or "").strip() for c in next(linhas, ()))
            doc = cabecalho.index("documento")
            cat = cabecalho.index("categoria")
            categorias = {}
            for linha in linhas:
                documento = digitos_cnpj(str(linha[doc] or ""))
                if not documento:
                    continue
                categoria = str(linha[cat] or "").strip().casefold()
                if not categoria or categorias.get(documento, categoria) != categoria:
                    raise ValueError("Categoria ausente ou conflitante no cadastro.")
                categorias[documento] = categoria
            return categorias
        finally:
            livro.close()


def avaliar_pagamento(
    registro: Mapping[str, str],
    categorias: Mapping[str, str],
    alcada: Decimal,
    marketing: Decimal,
) -> tuple[str, Decimal | None]:
    try:
        valor = normalizar_valor(registro["valor"])
    except ValueError:
        return "ERRO_CRITICO", None
    if valor <= 0:
        return "ERRO_CRITICO", None
    documento = registro["cnpj_fornecedor"]
    if not cnpj_valido(documento):
        return "REJEITADO_CADASTRO", valor
    if valor > alcada:
        return "AUDITORIA", valor
    if valor > marketing and categorias.get(digitos_cnpj(documento)) == "marketing":
        return "AUDITORIA", valor
    return "APROVADO", valor


def ler_registros(caminho: Path, logger: Logger) -> tuple[list[dict[str, str]], int]:
    with caminho.open(encoding="utf-8-sig", newline="") as arquivo:
        leitor = csv.DictReader(arquivo, delimiter=";", strict=True)
        cabecalho = [campo.strip() for campo in leitor.fieldnames or ()]
        if len(cabecalho) != len(set(cabecalho)) or not set(ENTRADA).issubset(cabecalho):
            raise ValueError("Cabeçalho inválido.")
        leitor.fieldnames = cabecalho
        registros = []
        omitidos = 0
        for registro in leitor:
            if None in registro or any(valor is None for valor in registro.values()):
                logger.error("%s linha %d: número de campos inválido.", caminho.name, leitor.line_num)
                omitidos += 1
                continue
            registros.append({campo: registro[campo].strip() for campo in ENTRADA})
        return registros, omitidos


def processar_lote(
    lote: str,
    registros: list[dict[str, str]],
    categorias: Mapping[str, str],
    alcada: Decimal,
    marketing: Decimal,
    logger: Logger,
) -> tuple[list[tuple[str, ...]], int]:
    resultados = []
    omitidos = 0
    linhas = enumerate(registros, 1)
    for indice, registro in linhas:
        pagamento = registro["id_pagamento"]
        status, valor = avaliar_pagamento(registro, categorias, alcada, marketing)
        if status == "ERRO_CRITICO":
            logger.info("%s registro %d: %s", lote, indice, status)
            resultados.append((lote, pagamento, "", "", "", status))
            break

        try:
            vencimento = normalizar_data(registro["vencimento"]).strftime("%d/%m/%Y")
        except ValueError:
            logger.info("%s registro %d: avaliado sem saída.", lote, indice)
            logger.error("%s registro %d: vencimento inválido; linha omitida.", lote, indice)
            omitidos += 1
            continue

        logger.info("%s registro %d: %s", lote, indice, status)
        documento = registro["cnpj_fornecedor"]
        if status == "REJEITADO_CADASTRO":
            resultados.append((lote, pagamento, documento, registro["valor"], vencimento, status))
            logger.warning("%s registro %d: %s", lote, indice, status)
            continue

        assert valor is not None
        resultados.append((lote, pagamento, formatar_cnpj(digitos_cnpj(documento)),
                           f"{valor:.2f}", vencimento, status))
        if status == "AUDITORIA":
            logger.warning("%s registro %d: %s", lote, indice, status)
            continue

    # Após break, o iterador ainda aponta para os pagamentos não avaliados.
    for indice, registro in linhas:
        resultados.append((lote, registro["id_pagamento"], "", "", "", "NAO_PROCESSADO"))
        logger.info("%s registro %d: NAO_PROCESSADO", lote, indice)
    return resultados, omitidos


def executar_lote(
    config: Mapping[str, TIPO_CONFIG], saida: Path, logger: Logger
) -> ResultadoEtapa:
    try:
        (saida / "lote_resultado.csv").unlink(missing_ok=True)
        categorias = ler_categorias(Path(str(config["ARQUIVO_FORNECEDORES"])))
    except (OSError, ValueError, KeyError, BadZipFile, InvalidFileException, ParseError):
        logger.error("Cadastro de fornecedores ausente, ilegível ou inválido.")
        return ResultadoEtapa(Situacao.FALHA, "Não foi possível ler o cadastro de fornecedores.")

    diretorio = Path(str(config["DIRETORIO_LOTES"]))
    alcada = Decimal(str(config["LIMITE_ALCADA"]))
    marketing = Decimal(str(config["LIMITE_MARKETING"]))
    resultados = []
    arquivos_com_erro = omitidos = 0
    for nome in LOTES:
        logger.info("Início da tentativa de leitura: %s", nome)
        try:
            registros, malformados = ler_registros(diretorio / nome, logger)
            omitidos += malformados
        except (OSError, ValueError, csv.Error) as erro:
            logger.error("Falha na leitura de %s (%s).", nome, type(erro).__name__)
            arquivos_com_erro += 1
            continue
        finally:
            logger.info("Fim da tentativa de leitura: %s", nome)
        linhas, pulados = processar_lote(Path(nome).stem, registros, categorias, alcada, marketing, logger)
        resultados.extend(linhas)
        omitidos += pulados

    try:
        saida.mkdir(parents=True, exist_ok=True)
        with (saida / "lote_resultado.csv").open("w", encoding="utf-8", newline="") as arquivo:
            escritor = csv.writer(arquivo, lineterminator="\n")
            escritor.writerow(SAIDA)
            escritor.writerows(resultados)
    except OSError:
        logger.error("Não foi possível gravar lote_resultado.csv.")
        return ResultadoEtapa(Situacao.FALHA, "Não foi possível gravar lote_resultado.csv.")

    contagem = Counter(linha[-1] for linha in resultados)
    resumo = ", ".join(f"{status}={quantidade}" for status, quantidade in sorted(contagem.items()))
    mensagem = (f"{len(resultados)} linha(s) no CSV; {arquivos_com_erro} arquivo(s) com erro; "
                f"{omitidos} linha(s) omitida(s).")
    if resumo:
        mensagem += f" {resumo}."
    situacao = Situacao.PARCIAL if arquivos_com_erro or omitidos else Situacao.CONCLUIDA
    return ResultadoEtapa(situacao, mensagem)

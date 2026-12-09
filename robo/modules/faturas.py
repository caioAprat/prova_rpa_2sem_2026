"""Extração de faturas, conversão cambial e relatório Excel."""

import asyncio
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException
from logging import Logger
from pathlib import Path
import re
from time import perf_counter
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from pypdf import PdfReader
from pypdf.errors import PyPdfError
import requests

from config.configuracao import TIPO_CONFIG
from modules.normalizacao import digitos_cnpj, formatar_cnpj, normalizar_data, normalizar_valor
from modules.tipos import ResultadoEtapa, Situacao


CABECALHOS = {
    "faturas": ("arquivo", "numero", "documento", "razao_social", "categoria", "emissao",
                "vencimento", "moeda", "valor_original", "cotacao", "valor_brl", "email_contato"),
    "pendencias": ("arquivo", "motivo"),
    "resumo_fornecedor": ("razao_social", "qtd_faturas", "total_brl"),
    "anomalias": ("arquivo", "tipo", "detalhe"),
}
PADROES = {
    "numero": r"^(?:N[uú]mero|Doc[ \t]+No\.?|Invoice[ \t]+number)[ \t]*:?[ \t]*(NF-[0-9]{4}-[0-9]{4})\b",
    "documento": r"^(?:CNPJ|Supplier[ \t]+ID|Tax[ \t]+ID|NIF)[ \t]*:?[ \t]*(\S+)",
    "emissao": r"^(?:Emiss[aã]o|Issue[ \t]+date|Date)[ \t]*:?[ \t]*(\S+)",
    "vencimento": r"\b(?:Vencimento|Due(?:[ \t]+date)?)[ \t]*:?[ \t]*(\S+)",
    "valor_original": r"^(?:Valor[ \t]+)?Total[ \t]*:[ \t]*([^\r\n]+)",
    "email_contato": r"^(?:Contato|E-?mail(?:[ \t]+para[ \t]+d[uú]vidas)?|Billing[ \t]+contact)[ \t]*:[ \t]*([^\s<>]+)",
}
MOEDAS = ("USD", "EUR")


class CampoAusente(ValueError):
    """Campo obrigatório sem valor extraível."""


@dataclass(frozen=True)
class Nota:
    numero: str
    documento: str
    emissao: date
    vencimento: date
    valor: Decimal
    moeda_explicita: str | None
    email: str


def _documento(texto: str) -> str:
    if re.fullmatch(r"[0-9]{9}", texto):
        return texto
    digitos = digitos_cnpj(texto)
    if not digitos:
        raise ValueError("Formato de documento inválido.")
    return digitos


def _valor_fatura(texto: str) -> tuple[Decimal, str | None]:
    texto = texto.strip()
    estrangeiro = re.fullmatch(r"(USD|EUR)[ \t]+(.+)", texto, re.IGNORECASE)
    if estrangeiro:
        moeda, bruto = estrangeiro.groups()
        if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", bruto):
            raise ValueError("Formato monetário estrangeiro inválido.")
        return Decimal(bruto.replace(",", "")), moeda.upper()
    valor = normalizar_valor(texto)
    if valor < 0:
        raise ValueError("Valor de fatura negativo.")
    return valor, "BRL" if texto.startswith("R$") else None


def extrair_campos(texto: str) -> Nota:
    # Normaliza espaços laterais preservando as linhas dos rótulos do PDF.
    texto = "\n".join(linha.strip() for linha in texto.splitlines())
    campos = {}
    for campo, padrao in PADROES.items():
        extraido = re.search(padrao, texto, flags=re.IGNORECASE | re.MULTILINE)
        if extraido is None or not extraido[1].strip():
            raise CampoAusente(campo)
        campos[campo] = extraido[1].strip()

    email = campos["email_contato"]
    if not re.fullmatch(r"[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+", email):
        raise ValueError("Formato de e-mail inválido.")
    valor, moeda = _valor_fatura(campos["valor_original"])
    return Nota(campos["numero"].upper(), _documento(campos["documento"]),
                normalizar_data(campos["emissao"]), normalizar_data(campos["vencimento"]),
                valor, moeda, email)


def ler_pdf(caminho: Path) -> str:
    with caminho.open("rb") as arquivo:
        leitor = PdfReader(arquivo, strict=True)
        return "\n".join(pagina.extract_text() or "" for pagina in leitor.pages)


def ler_fornecedores(caminho: Path) -> dict[str, tuple[str, str, str]]:
    with caminho.open("rb") as arquivo:
        livro = load_workbook(arquivo, read_only=True, data_only=True, keep_links=False)
        try:
            aba = livro["fornecedores"] if "fornecedores" in livro.sheetnames else livro.active
            linhas = aba.values
            titulos = tuple(str(x or "").strip() for x in next(linhas, ()))
            colunas = [titulos.index(campo) for campo in ("documento", "razao_social", "categoria", "moeda")]
            fornecedores = {}
            for linha in linhas:
                doc, nome, categoria, moeda = (str(linha[i] or "").strip() for i in colunas)
                if not any((doc, nome, categoria, moeda)):
                    continue
                chave = _documento(doc)
                dados = nome, categoria, moeda.upper()
                if not nome or not categoria or not moeda or fornecedores.get(chave, dados) != dados:
                    raise ValueError("Cadastro de fornecedores incompleto ou conflitante.")
                fornecedores[chave] = dados
            return fornecedores
        finally:
            livro.close()


def consultar_cotacao(base: str, moeda: str, timeout: float) -> Decimal:
    with requests.Session() as sessao:
        sessao.trust_env = False
        resposta = sessao.get(f"{base.rstrip('/')}/{moeda}-BRL", timeout=timeout,
                              allow_redirects=False)
        if resposta.status_code != 200:
            raise ValueError("Resposta HTTP inválida.")
        dados = resposta.json()
        par = dados.get(f"{moeda}BRL") if isinstance(dados, dict) else None
        bid = par.get("bid") if isinstance(par, dict) else None
        if isinstance(bid, bool) or not isinstance(bid, (str, int, float)):
            raise ValueError("Cotação ausente ou inválida.")
        taxa = Decimal(str(bid))
        if not taxa.is_finite() or taxa <= 0:
            raise ValueError("Cotação inválida.")
        return taxa


async def consultar_cotacoes(base: str, timeout: float, logger: Logger) -> dict[str, Decimal]:
    inicio = perf_counter()
    resultados = await asyncio.gather(
        *(asyncio.to_thread(consultar_cotacao, base, moeda, timeout) for moeda in MOEDAS),
        return_exceptions=True,
    )
    logger.info("Tempo total das cotações: %.3f s.", perf_counter() - inicio)
    cotacoes = {"BRL": Decimal(1)}
    for moeda, resultado in zip(MOEDAS, resultados):
        if isinstance(resultado, Exception):
            logger.error("Cotação %s-BRL indisponível ou inválida (%s).", moeda, type(resultado).__name__)
        elif isinstance(resultado, BaseException):
            raise resultado
        else:
            cotacoes[moeda] = resultado
    return cotacoes


def gerar_relatorio(
    caminho: Path,
    faturas: list[tuple],
    pendencias: list[tuple[str, str]],
    alcada: Decimal,
) -> None:
    totais = defaultdict(lambda: [0, Decimal(0)])
    numeros = Counter(f[1] for f in faturas)
    anomalias = []
    for arquivo, numero, _, nome, _, emissao, vencimento, _, _, _, valor_brl, _ in faturas:
        totais[nome][0] += 1
        totais[nome][1] += valor_brl
        if numeros[numero] > 1:
            anomalias.append((arquivo, "NUMERO_DUPLICADO", f"Número {numero} também consta em outro PDF."))
        if vencimento < emissao:
            anomalias.append((arquivo, "VENCIMENTO_ANTES_EMISSAO", "Vencimento anterior à emissão."))
        if valor_brl > alcada:
            anomalias.append((arquivo, "VALOR_ACIMA_ALCADA", "Valor em reais superior à alçada."))

    abas = {
        "faturas": [
            (*f[:5], f[5].strftime("%d/%m/%Y"), f[6].strftime("%d/%m/%Y"), *f[7:])
            for f in sorted(faturas, key=lambda item: (item[1], item[0]))
        ],
        "pendencias": sorted(pendencias),
        "resumo_fornecedor": sorted(
            ((nome, qtd, total) for nome, (qtd, total) in totais.items()),
            key=lambda item: (-item[2], item[0]),
        ),
        "anomalias": sorted(anomalias),
    }
    livro = Workbook()
    try:
        livro.remove(livro.active)
        for nome, cabecalho in CABECALHOS.items():
            aba = livro.create_sheet(nome)
            aba.append(cabecalho)
            for valores in abas[nome]:
                aba.append(valores)
                for celula, valor in zip(aba[aba.max_row], valores):
                    if isinstance(valor, str):
                        celula.data_type = "s"
                    if cabecalho[celula.column - 1] in {"valor_original", "valor_brl", "total_brl"}:
                        celula.number_format = "0.00"
        livro.save(caminho)
    finally:
        livro.close()


def executar_faturas(
    config: Mapping[str, TIPO_CONFIG], saida: Path, logger: Logger
) -> ResultadoEtapa:
    destino = saida / "relatorio_faturas.xlsx"
    temporario = saida / "relatorio_faturas.xlsx.tmp"
    try:
        destino.unlink(missing_ok=True)
        pasta = Path(str(config["DIRETORIO_FATURAS"]))
        pdfs = sorted(p for p in pasta.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
        fornecedores = ler_fornecedores(Path(str(config["ARQUIVO_FORNECEDORES"])))
        cotacoes = asyncio.run(consultar_cotacoes(str(config["COTACAO_URL"]),
                                                 float(str(config["TIMEOUT_SEGUNDOS"])), logger))
        faturas, pendencias = [], []
        falhas_tecnicas = 0

        for pdf in pdfs:
            try:
                texto = ler_pdf(pdf)
            except (PyPdfError, OSError, ValueError):
                pendencias.append((pdf.name, "ARQUIVO_ILEGIVEL"))
                logger.warning("%s: ARQUIVO_ILEGIVEL", pdf.name)
                continue
            try:
                nota = extrair_campos(texto)
            except CampoAusente as erro:
                motivo = f"CAMPO_AUSENTE:{erro}"
                pendencias.append((pdf.name, motivo))
                logger.warning("%s: %s", pdf.name, motivo)
                continue
            except (ValueError, DecimalException):
                falhas_tecnicas += 1
                logger.error("%s: formato de conteúdo inválido.", pdf.name)
                continue
            fornecedor = fornecedores.get(nota.documento)
            if fornecedor is None:
                pendencias.append((pdf.name, "FORNECEDOR_NAO_CADASTRADO"))
                logger.warning("%s: FORNECEDOR_NAO_CADASTRADO", pdf.name)
                continue

            nome, categoria, moeda = fornecedor
            if moeda not in cotacoes or nota.moeda_explicita not in (None, moeda):
                falhas_tecnicas += 1
                logger.error("%s: cotação indisponível ou moeda incompatível com o cadastro.", pdf.name)
                continue
            documento = formatar_cnpj(nota.documento) if len(nota.documento) == 14 else nota.documento
            taxa = cotacoes[moeda]
            try:
                valor_brl = round(nota.valor * taxa, 2)
            except DecimalException:
                falhas_tecnicas += 1
                logger.error("%s: falha no cálculo monetário.", pdf.name)
                continue
            faturas.append((pdf.name, nota.numero, documento, nome, categoria, nota.emissao,
                            nota.vencimento, moeda, nota.valor, taxa, valor_brl, nota.email))

        saida.mkdir(parents=True, exist_ok=True)
        gerar_relatorio(temporario, faturas, pendencias, Decimal(str(config["LIMITE_ALCADA"])))
        temporario.replace(destino)
    except (OSError, BadZipFile, InvalidFileException, ParseError, ValueError, KeyError):
        logger.error("Não foi possível ler as fontes ou gravar o relatório de faturas.")
        return ResultadoEtapa(Situacao.FALHA, "Falha nas fontes ou na gravação do relatório de faturas.")
    finally:
        try:
            temporario.unlink(missing_ok=True)
        except OSError:
            logger.warning("Não foi possível remover o relatório temporário.")

    resumo = (f"{len(pdfs)} PDF(s); {len(faturas)} fatura(s); {len(pendencias)} pendência(s); "
              f"{falhas_tecnicas} falha(s) técnica(s) em documentos.")
    parcial = falhas_tecnicas > 0 or any(moeda not in cotacoes for moeda in MOEDAS)
    return ResultadoEtapa(Situacao.PARCIAL if parcial else Situacao.CONCLUIDA, resumo)

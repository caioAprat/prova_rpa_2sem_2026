"""Coleta do catálogo respeitando a política de acesso do servidor."""

from collections.abc import Mapping
import csv
from logging import Logger
from pathlib import Path
import posixpath
import re
import time
from urllib.parse import unquote, urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup, Tag
import requests

from config.configuracao import TIPO_CONFIG
from modules.normalizacao import normalizar_valor
from modules.tipos import ResultadoEtapa, Situacao


COLUNAS = ("sku", "nome", "fornecedor", "preco", "em_promocao")
REDIRECIONAMENTOS = (301, 302, 303, 307, 308)


class ErroCatalogo(ValueError):
    """Coleta incompleta ou política de acesso indisponível."""


def interpretar_robots(texto: str) -> RobotFileParser:
    linhas = [linha.split("#", 1)[0].strip() for linha in texto.splitlines()]
    diretivas = [linha.partition(":") for linha in linhas if linha]
    if (any(not separador or not chave.strip() for chave, separador, _ in diretivas)
            or not any(chave.strip().lower() == "user-agent" and valor.strip()
                       for chave, _, valor in diretivas)):
        raise ErroCatalogo("robots.txt inválido.")
    for chave, _, valor in diretivas:
        chave, valor = chave.strip().lower(), valor.strip()
        if (chave == "crawl-delay" and not re.fullmatch(r"[0-9]+", valor)) or (
            chave == "user-agent" and not valor
        ):
            raise ErroCatalogo("robots.txt contém diretiva de acesso inválida.")
        if chave in ("allow", "disallow") and ("$" in valor or ("*" in valor and valor != "*")):
            # O leitor padrão desta versão não interpreta curingas em caminhos.
            raise ErroCatalogo("robots.txt usa padrão de caminho não suportado.")
    politica = RobotFileParser()
    politica.parse(linhas)
    return politica


def _texto(elemento: Tag | None) -> str:
    return " ".join(elemento.get_text(" ", strip=True).split()) if elemento else ""


def extrair_pagina(html: bytes) -> tuple[list[tuple[str, ...]], str | None, tuple[int, int] | None]:
    pagina = BeautifulSoup(html, "html.parser")
    produtos = []
    cards = pagina.select(".produto-card")
    if not cards:
        raise ErroCatalogo("Página sem produtos reconhecíveis.")
    for card in cards:
        sku = str(card.get("data-sku") or _texto(card.select_one(".sku"))).strip()
        nome = _texto(card.select_one(".produto-nome"))
        fornecedor = _texto(card.select_one(".fornecedor"))
        promocional = card.select_one(".preco--promocional")
        preco = promocional if promocional is not None else card.select_one(".preco--regular")
        if not (sku and nome and fornecedor and _texto(preco)):
            raise ErroCatalogo("Produto com dados obrigatórios ausentes.")
        try:
            valor = normalizar_valor(_texto(preco))
        except ValueError:
            raise ErroCatalogo("Produto com preço inválido.") from None
        if valor < 0:
            raise ErroCatalogo("Produto com preço negativo.")
        produtos.append((sku, nome, fornecedor, f"{valor:.2f}", "sim" if promocional else "nao"))

    link = pagina.select_one(".proxima")
    href = str(link.get("href", "")).strip() if link is not None else ""
    marcador = re.search(r"([0-9]+)\s+de\s+([0-9]+)", _texto(pagina.select_one(".pagina-atual")))
    posicao = None
    if marcador:
        atual, total = map(int, marcador.groups())
        posicao = (atual, total)
        if not 1 <= atual <= total or bool(href) != (atual < total):
            raise ErroCatalogo("Paginação incompleta ou inconsistente.")
    if (link is not None and not href) or (not href and not marcador):
        raise ErroCatalogo("Fim da paginação não confirmado.")
    return produtos, href or None, posicao


def _origem(url: str) -> tuple[str, str | None, int | None]:
    partes = urlsplit(url)
    return partes.scheme, partes.hostname, partes.port or {"http": 80, "https": 443}.get(partes.scheme)


def _validar_destino(url: str, inicial: str, politica: RobotFileParser, agente: str) -> None:
    partes = urlsplit(url)
    if (partes.username is not None or partes.password is not None
            or _origem(url) != _origem(inicial)):
        raise ErroCatalogo("Destino externo ou com credenciais bloqueado.")
    caminho = unquote(partes.path)
    if "\\" in caminho or caminho.startswith("//") or any(ord(c) < 32 for c in caminho):
        raise ErroCatalogo("Caminho de catálogo inválido.")
    normalizado = posixpath.normpath(caminho or "/")
    if caminho.endswith("/") and normalizado != "/":
        normalizado += "/"
    if not politica.can_fetch(agente, url) or not politica.can_fetch(agente, normalizado):
        raise ErroCatalogo("Caminho proibido pelo robots.txt.")


def coletar_catalogo(
    sessao: requests.Session, inicial: str, agente: str, timeout: float
) -> list[tuple[str, ...]]:
    cabecalho = {"User-Agent": agente}
    resposta = sessao.get(urljoin(inicial, "/robots.txt"), headers=cabecalho,
                         timeout=timeout, allow_redirects=False)
    if resposta.status_code != 200:
        raise ErroCatalogo(f"Não foi possível ler robots.txt (HTTP {resposta.status_code}).")
    politica = interpretar_robots(resposta.content.decode("utf-8-sig"))
    atraso = politica.crawl_delay(agente) or 0
    ultimo_fim = time.monotonic()

    produtos = {}
    visitadas = set()
    total_esperado = None
    paginas_lidas = 0
    url = urldefrag(inicial).url
    while url:
        _validar_destino(url, inicial, politica, agente)
        if url in visitadas:
            raise ErroCatalogo("Ciclo de paginação ou redirecionamento.")
        visitadas.add(url)
        if atraso:
            espera = atraso - (time.monotonic() - ultimo_fim)
            if espera > 0:
                time.sleep(espera)

        resposta = sessao.get(url, headers=cabecalho, timeout=timeout, allow_redirects=False)
        ultimo_fim = time.monotonic()
        if resposta.status_code in REDIRECIONAMENTOS:
            destino = resposta.headers.get("Location", "").strip()
            if not destino:
                raise ErroCatalogo("Redirecionamento sem destino.")
            url = urldefrag(urljoin(url, destino)).url
            continue
        if resposta.status_code != 200:
            raise ErroCatalogo(f"Página do catálogo indisponível (HTTP {resposta.status_code}).")

        linhas, proxima, posicao = extrair_pagina(resposta.content)
        paginas_lidas += 1
        if posicao is not None:
            atual, total = posicao
            if atual != paginas_lidas or (total_esperado is not None and total != total_esperado):
                raise ErroCatalogo("Sequência de paginação inconsistente.")
            total_esperado = total
        if total_esperado is not None and bool(proxima) != (paginas_lidas < total_esperado):
            raise ErroCatalogo("Sequência de paginação inconsistente.")
        for linha in linhas:
            if linha[0] in produtos:
                raise ErroCatalogo("SKU repetido na coleta.")
            produtos[linha[0]] = linha
        url = urldefrag(urljoin(url, proxima)).url if proxima else ""
    return [produtos[sku] for sku in sorted(produtos)]


def executar_catalogo(
    config: Mapping[str, TIPO_CONFIG], saida: Path, logger: Logger
) -> ResultadoEtapa:
    destino = saida / "catalogo.csv"
    temporario = saida / "catalogo.csv.tmp"
    try:
        destino.unlink(missing_ok=True)
        agente = f'{config["BOT_NAME"]}/1.0 (RA {config["RA"]})'
        with requests.Session() as sessao:
            sessao.trust_env = False
            produtos = coletar_catalogo(sessao, str(config["CATALOGO_URL"]), agente,
                                       float(str(config["TIMEOUT_SEGUNDOS"])))
        saida.mkdir(parents=True, exist_ok=True)
        with temporario.open("w", encoding="utf-8", newline="") as arquivo:
            escritor = csv.writer(arquivo, lineterminator="\n")
            escritor.writerow(COLUNAS)
            escritor.writerows(produtos)
        temporario.replace(destino)
    except ErroCatalogo as erro:
        logger.error("%s", erro)
        return ResultadoEtapa(Situacao.FALHA, str(erro))
    except requests.Timeout:
        logger.error("Tempo limite excedido ao consultar o catálogo.")
        return ResultadoEtapa(Situacao.FALHA, "Tempo limite excedido ao consultar o catálogo.")
    except (requests.RequestException, OSError, ValueError):
        logger.error("Falha de acesso, leitura ou gravação do catálogo.")
        return ResultadoEtapa(Situacao.FALHA, "Falha de acesso, leitura ou gravação do catálogo.")
    finally:
        if temporario.exists():
            try:
                temporario.unlink()
            except OSError:
                logger.warning("Não foi possível remover o arquivo temporário do catálogo.")

    logger.info("Catálogo coletado: %d produto(s).", len(produtos))
    return ResultadoEtapa(Situacao.CONCLUIDA, f"{len(produtos)} produto(s) no CSV.")

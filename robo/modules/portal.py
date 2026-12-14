"""Portal de fornecedores operado pela interface do navegador."""

from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement

from collections.abc import Callable, Iterable, Mapping
import csv
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from hashlib import sha256
import json
from logging import Logger
from os import environ
from pathlib import Path
import re
from shutil import which
from urllib.parse import parse_qs, urljoin, urlsplit

from selenium import webdriver
from selenium.common.exceptions import NoSuchElementException, WebDriverException
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.by import By
from selenium.webdriver.edge.service import Service as EdgeService
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select, WebDriverWait

from config.configuracao import TIPO_CONFIG
from modules.estado import ErroEstado, EstadoExecucao, bloquear_execucao
from modules.normalizacao import digitos_cnpj, formatar_cnpj, normalizar_data, normalizar_valor
from modules.tipos import APROVACOES_PORTAL as APROVACOES
from modules.tipos import PENDENCIAS_PORTAL as PENDENCIAS
from modules.tipos import ResultadoEtapa, Situacao


ARQUIVOS = {"portal_pendencias.csv": PENDENCIAS, "portal_aprovacoes.csv": APROVACOES}
CENTROS = {"Tecnologia": "CC-100", "Limpeza": "CC-200", "Logistica": "CC-300",
           "Escritorio": "CC-400", "Marketing": "CC-500"}
TETO_SIMULADOR = Decimal("10000.00")
TABELA = (By.CSS_SELECTOR, "#conteudo")
LOGIN = (By.CSS_SELECTOR, "#form-login")
PAGINA = (By.CSS_SELECTOR, "#info-pagina")


class ErroPortal(ValueError):
    """Falha controlada da operação pela interface."""


@dataclass(frozen=True)
class Pendencia:
    numero: str
    fornecedor: str
    cnpj: str
    categoria: str
    valor: Decimal
    vencimento: str
    link: str

    def linha(self) -> tuple[str, ...]:
        return (self.numero, self.fornecedor, self.cnpj, self.categoria,
                format(self.valor, ".2f"), self.vencimento)

    def impressao(self, centro: str) -> str:
        return sha256(json.dumps((*self.linha(), centro), ensure_ascii=False).encode()).hexdigest()


def abrir_navegador() -> WebDriver:
    """Usa somente um driver preexistente, sem ativar downloads do Selenium Manager."""
    configurado = environ.get("PORTAL_WEBDRIVER")
    cache = Path.home() / ".cache" / "selenium"
    nomes = ("chromedriver", "msedgedriver")
    candidatos = [Path(configurado)] if configurado else [
        *(Path(p) for n in nomes if (p := which(n))),
        *(p for n in nomes for p in sorted(cache.glob(f"{n}/**/{n}.exe"), reverse=True)),
    ]
    if not candidatos:
        raise ErroPortal("WebDriver local ausente. Configure PORTAL_WEBDRIVER para um driver compatível.")
    caminho = candidatos[0]
    if not caminho.is_file():
        raise ErroPortal("O WebDriver configurado não existe.")
    edge = "msedgedriver" in caminho.name.lower()
    opcoes = webdriver.EdgeOptions() if edge else webdriver.ChromeOptions()
    for arg in ("--headless=new", "--disable-background-networking", "--no-first-run",
                "--no-default-browser-check", "--disable-component-update", "--no-proxy-server"):
        opcoes.add_argument(arg)
    classe, servico = (webdriver.Edge, EdgeService) if edge else (webdriver.Chrome, ChromeService)
    return classe(service=servico(executable_path=str(caminho.resolve())), options=opcoes)


def _visivel(css: str) -> Callable:
    condicao = EC.visibility_of_element_located((By.CSS_SELECTOR, css))

    def encontrar(driver):
        try:
            return condicao(driver)
        except NoSuchElementException:
            return False
    return encontrar


def _sessao_expirada(driver: WebDriver) -> bool:
    return bool(driver.find_elements(*LOGIN))


def login(driver: WebDriver, espera: WebDriverWait, url: str, usuario: str, senha: str) -> None:
    driver.get(url)
    espera.until(_visivel("#usuario")).send_keys(usuario)
    espera.until(_visivel("#senha")).send_keys(senha)
    espera.until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#entrar"))).click()

    def resultado(d):
        if _visivel(TABELA[1])(d):
            return "ok"
        mensagem = _visivel("#mensagem")(d)
        if mensagem and "invalid" in mensagem.text.casefold():
            return "recusado"
        return False

    if espera.until(resultado) != "ok":
        raise ErroPortal("Login recusado pelo portal.")


def _pagina(driver: WebDriver, espera: WebDriverWait, atual: int, anterior: WebElement | None = None) -> tuple[int, int]:
    def carregada(d):
        if _sessao_expirada(d):
            raise ErroPortal("Sessão expirada durante a leitura.")
        if anterior is not None and not EC.staleness_of(anterior)(d):
            return False
        if not _visivel(TABELA[1])(d):
            return False
        rotulo = EC.visibility_of_element_located(PAGINA)(d)
        if not rotulo:
            return False
        m = re.search(r"([0-9]+)\s+de\s+([0-9]+)", rotulo.text)
        if not m:
            return False
        pos, total = map(int, m.groups())
        if pos != atual or total < atual:
            raise ErroPortal("Sequência de páginas inválida.")
        return pos, total
    return espera.until(carregada)


def _texto(linha: WebElement, classe: str) -> str:
    return " ".join(linha.find_element(By.CSS_SELECTOR, f"td.{classe}").text.split())


def coletar_pendencias(driver: WebDriver, espera: WebDriverWait) -> list[Pendencia]:
    numero_pagina, total = _pagina(driver, espera, 1)
    itens = {}
    while True:
        corpo = espera.until(EC.presence_of_element_located((By.CSS_SELECTOR, "#tabela-faturas tbody")))
        for linha in corpo.find_elements(By.CSS_SELECTOR, "tr"):
            numero = _texto(linha, "numero")
            fornecedor, categoria = _texto(linha, "fornecedor"), _texto(linha, "categoria")
            documento = digitos_cnpj(_texto(linha, "cnpj"))
            valor = normalizar_valor(_texto(linha, "valor"))
            data = normalizar_data(_texto(linha, "vencimento")).strftime("%d/%m/%Y")
            link = linha.find_element(By.CSS_SELECTOR, "a.aprovar").get_attribute("href")
            if not all((numero, fornecedor, categoria, documento, link)) or numero in itens or valor < 0:
                raise ErroPortal("Listagem incompleta ou fatura repetida.")
            itens[numero] = Pendencia(numero, fornecedor, formatar_cnpj(documento), categoria, valor, data, link)
        if numero_pagina == total:
            return list(itens.values())
        espera.until(EC.element_to_be_clickable((By.XPATH, "//button[@id='proxima']"))).click()
        numero_pagina, total_novo = _pagina(driver, espera, numero_pagina + 1, corpo)
        if total != total_novo:
            raise ErroPortal("Total de páginas mudou durante a leitura.")


def _texto_aguardado(css: str) -> Callable:
    def ler(driver):
        elemento = _visivel(css)(driver)
        return elemento.text.strip() if elemento else False
    return ler


def aprovar(
    driver: WebDriver, espera: WebDriverWait, url: str, item: Pendencia, centro: str, ra: str,
    iniciar: Callable[[], None], confirmar: Callable[[str], None],
) -> None:
    destino = urlsplit(item.link)
    esperado = urlsplit(urljoin(url, "aprovar.html"))
    if ((destino.scheme, destino.netloc, destino.path) != (esperado.scheme, esperado.netloc, esperado.path)
            or parse_qs(destino.query).get("numero") != [item.numero]):
        raise ErroPortal("Link de aprovação divergente.")
    driver.get(item.link)
    if _sessao_expirada(driver):
        raise ErroPortal("Sessão expirada antes da aprovação.")
    if espera.until(_texto_aguardado("#numero")) != item.numero:
        raise ErroPortal("Número divergente na tela de aprovação.")
    seletor = espera.until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#centro-custo")))
    Select(seletor).select_by_value(centro)
    espera.until(EC.frame_to_be_available_and_switch_to_it((By.CSS_SELECTOR, "#frame-observacao")))
    try:
        campo = espera.until(_visivel("#observacao"))
        campo.clear()
        campo.send_keys(f"Aprovado pelo robo - RA {ra}")
    finally:
        driver.switch_to.default_content()
    espera.until(EC.element_to_be_clickable((By.XPATH, "//button[@id='aprovar']"))).click()
    alerta = espera.until(EC.alert_is_present())
    try:
        iniciar()
    except OSError:
        alerta.dismiss()
        raise
    alerta.accept()

    def comprovante(d):
        if _visivel("#erro-aprovacao")(d):
            raise ErroPortal("O portal rejeitou a aprovação.")
        return EC.element_to_be_clickable((By.CSS_SELECTOR, "#link-comprovante"))(d)

    link = espera.until(comprovante)
    original, anteriores = driver.current_window_handle, set(driver.window_handles)
    try:
        link.click()
        espera.until(EC.new_window_is_opened(anteriores))
        novas = set(driver.window_handles) - anteriores
        if len(novas) != 1:
            raise ErroPortal("Não foi possível identificar a aba do comprovante.")
        driver.switch_to.window(novas.pop())
        protocolo = espera.until(_texto_aguardado("#protocolo"))
        if not protocolo or espera.until(_texto_aguardado("#comp-numero")) != item.numero or (
                espera.until(_texto_aguardado("#comp-centro-custo")) != centro):
            raise ErroPortal("Comprovante divergente.")
        confirmar(protocolo)
    finally:
        try:
            for aba in set(driver.window_handles) - anteriores:
                driver.switch_to.window(aba)
                driver.close()
        finally:
            driver.switch_to.window(original)


def processar_aprovacoes(
    itens: list[Pendencia], estado: EstadoExecucao, alcada: Decimal,
    executar: Callable, logger: Logger,
) -> tuple[list[tuple[str, ...]], int]:
    resultados = []
    falhas = 0
    for item in itens:
        centro = CENTROS.get(item.categoria)
        anterior = estado.consultar(item.numero)
        if anterior:
            if (anterior["fase"] == "concluido" and centro
                    and anterior["impressao"] == item.impressao(centro)):
                resultados.append((item.numero, anterior["centro_custo"], "APROVADA", anterior["protocolo"]))
                continue
            logger.error("%s: estado incerto ou divergente; conciliação necessária.", item.numero)
            falhas += 1
            continue
        if item.valor > min(alcada, TETO_SIMULADOR):
            resultados.append((item.numero, "", "AGUARDANDO_HUMANO", ""))
            if alcada > TETO_SIMULADOR and item.valor <= alcada:
                logger.warning("%s: acima do teto fixo do simulador.", item.numero)
            continue
        if not centro:
            logger.error("%s: categoria sem centro de custo cadastrado.", item.numero)
            falhas += 1
            continue

        impressao = item.impressao(centro)

        def iniciar():
            estado.guardar_aprovacao(item.numero, impressao, "enviando", centro)

        def confirmar(protocolo):
            estado.guardar_aprovacao(item.numero, impressao, "concluido", centro, protocolo)

        falhou = False
        try:
            executar(item, centro, iniciar, confirmar)
        except (ErroPortal, WebDriverException, OSError):
            falhou = True
            falhas += 1
            logger.error("%s: falha individual; confira a interface e o estado.", item.numero)
        registro = estado.consultar(item.numero)
        if registro and registro["fase"] == "concluido":
            resultados.append((item.numero, centro, "APROVADA", registro["protocolo"]))
        elif not falhou:
            falhas += 1
            logger.error("%s: não houve confirmação da aprovação.", item.numero)
        if registro and registro["fase"] == "enviando":
            try:
                estado.guardar_aprovacao(item.numero, impressao, "incerto", centro)
            except OSError:
                logger.error("%s: intenção persistida; atualização do estado falhou.", item.numero)

    presentes = {item.numero for item in itens}
    for numero, registro in estado.registros().items():
        if numero in presentes:
            continue
        if registro["fase"] == "concluido":
            resultados.append((numero, registro["centro_custo"], "APROVADA", registro["protocolo"]))
        else:
            logger.error("%s: operação não concluída ausente da listagem; conciliação necessária.", numero)
            falhas += 1
    return resultados, falhas


def invalidar_saidas(saida: Path) -> None:
    for nome in ARQUIVOS:
        (saida / nome).unlink(missing_ok=True)


def _gravar(saida: Path, nome: str, linhas: Iterable[tuple[str, ...]]) -> None:
    saida.mkdir(parents=True, exist_ok=True)
    temp = saida / f"{nome}.tmp"
    try:
        with temp.open("w", encoding="utf-8", newline="") as arquivo:
            writer = csv.writer(arquivo, lineterminator="\n")
            writer.writerow(ARQUIVOS[nome])
            writer.writerows(linhas)
        temp.replace(saida / nome)
    finally:
        temp.unlink(missing_ok=True)


def executar_portal(
    config: Mapping[str, TIPO_CONFIG], saida: Path, caminho_estado: Path, logger: Logger
) -> ResultadoEtapa:
    driver = None
    try:
        with bloquear_execucao(caminho_estado):
            invalidar_saidas(saida)
            url = str(config["PORTAL_URL"])
            partes = urlsplit(url)
            if partes.hostname not in ("localhost", "127.0.0.1", "::1") or config["MODO_PRODUCAO"]:
                raise ErroPortal("O portal financeiro desta simulação deve usar servidor local.")
            destino = urljoin(url, "./")
            estado = EstadoExecucao(caminho_estado, destino, dominio="portal")
            driver = abrir_navegador()
            timeout = float(str(config["TIMEOUT_SEGUNDOS"]))
            driver.set_page_load_timeout(timeout)
            espera = WebDriverWait(driver, timeout)
            usuario, senha = str(config["PORTAL_USUARIO"]), str(config["PORTAL_SENHA"])
            login(driver, espera, url, usuario, senha)
            itens = coletar_pendencias(driver, espera)
            _gravar(saida, "portal_pendencias.csv", (item.linha() for item in itens))

            def executar(item, centro, iniciar, confirmar):
                if _sessao_expirada(driver):
                    login(driver, espera, url, usuario, senha)
                aprovar(driver, espera, url, item, centro, str(config["RA"]), iniciar, confirmar)

            aprovacoes, falhas = processar_aprovacoes(
                itens, estado, Decimal(str(config["LIMITE_ALCADA"])), executar, logger)
            _gravar(saida, "portal_aprovacoes.csv", aprovacoes)
    except (ErroEstado, ErroPortal) as erro:
        logger.error("%s", erro)
        return ResultadoEtapa(Situacao.FALHA, str(erro))
    except (WebDriverException, OSError, ValueError, DecimalException):
        logger.error("Falha ao iniciar o navegador, ler a listagem ou gravar as saídas.")
        return ResultadoEtapa(Situacao.FALHA, "Falha ao iniciar o navegador, ler a listagem ou gravar as saídas.")
    finally:
        if driver is not None:
            try:
                driver.quit()
            except WebDriverException:
                logger.warning("O navegador retornou erro durante o encerramento.")
    aprovadas = sum(linha[2] == "APROVADA" for linha in aprovacoes)
    humanos = len(aprovacoes) - aprovadas
    return ResultadoEtapa(Situacao.PARCIAL if falhas else Situacao.CONCLUIDA,
                          f"{len(itens)} pendência(s); {aprovadas} aprovada(s) no relatório; "
                          f"{humanos} para revisão humana; {falhas} falha(s).")

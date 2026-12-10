"""Lançamento das faturas por fila, com registro local antes e depois do POST."""

from collections.abc import Mapping
import csv
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from hashlib import sha256
import json
from logging import Logger
from pathlib import Path
from queue import Queue
import re
from threading import Event, Thread
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
import requests

from config.configuracao import TIPO_CONFIG
from modules.estado import ErroEstado, EstadoExecucao, bloquear_execucao
from modules.normalizacao import digitos_cnpj, formatar_cnpj, normalizar_data
from modules.tipos import ResultadoEtapa, Situacao


CAMPOS = ("numero", "documento", "vencimento", "valor_brl")
COLUNAS = ("numero", "status", "id_erp", "tentativas")
Resultado = tuple[str, str, str, int]


@dataclass(frozen=True)
class Fatura:
    numero: str
    documento: str
    vencimento: str
    valor: Decimal

    def payload(self) -> dict:
        return dict(zip(CAMPOS, (self.numero, self.documento, self.vencimento, float(self.valor))))

    def impressao(self) -> str:
        dados = json.dumps([self.numero, self.documento, self.vencimento, format(self.valor, ".2f")])
        return sha256(dados.encode("utf-8")).hexdigest()


def _validar(numero: str, documento: object, vencimento: object, valor: object) -> Fatura:
    if not re.fullmatch(r"NF-[0-9]{4}-[0-9]{4}", numero):
        raise ValueError
    if not isinstance(documento, str) or not (
        re.fullmatch(r"[0-9]{9}", documento)
        or (digitos_cnpj(documento) and formatar_cnpj(digitos_cnpj(documento)) == documento)
    ):
        raise ValueError
    if not isinstance(vencimento, str) or normalizar_data(vencimento).strftime("%d/%m/%Y") != vencimento:
        raise ValueError
    if type(valor) not in (int, float, Decimal):
        raise ValueError
    monetario = Decimal(str(valor))
    if not monetario.is_finite() or monetario < 0 or monetario != round(monetario, 2):
        raise ValueError
    return Fatura(numero, documento, vencimento, monetario)


def ler_faturas(caminho: Path) -> list[tuple[str, Fatura | None]]:
    with caminho.open("rb") as arquivo:
        livro = load_workbook(arquivo, read_only=True, data_only=True, keep_links=False)
        try:
            linhas = livro["faturas"].values
            cabecalho = next(linhas, ())
            if any(cabecalho.count(campo) != 1 for campo in CAMPOS):
                raise ValueError("Colunas obrigatórias ausentes ou repetidas.")
            indices = [cabecalho.index(campo) for campo in CAMPOS]
            faturas = []
            for linha in linhas:
                if all(v is None for v in linha):
                    continue
                numero, documento, vencimento, valor = (linha[i] for i in indices)
                numero = numero if isinstance(numero, str) else ""
                try:
                    fatura = _validar(numero, documento, vencimento, valor)
                except (ValueError, DecimalException):
                    fatura = None
                faturas.append((numero, fatura))
            return faturas
        finally:
            livro.close()


def _conexao_recusada(erro: BaseException) -> bool:
    # A biblioteca pode encapsular a recusa do socket em várias exceções.
    pendentes = [erro]
    vistos = set()
    while pendentes:
        atual = pendentes.pop()
        if id(atual) in vistos:
            continue
        vistos.add(id(atual))
        if isinstance(atual, ConnectionRefusedError):
            return True
        pendentes.extend(x for x in (atual.__cause__, getattr(atual, "reason", None), *atual.args)
                         if isinstance(x, BaseException))
    return False


def _espera(tentativa: int, resposta: requests.Response | None) -> float:
    espera = float(2 ** min(tentativa - 1, 6))
    if resposta is not None:
        prazo = resposta.headers.get("Retry-After", "").strip()
        if re.fullmatch(r"[0-9]{1,9}", prazo):
            espera = max(espera, float(prazo))
    return espera


def lancar(
    fatura: Fatura, sessao: requests.Session, estado: EstadoExecucao, url: str,
    token: str, timeout: float, maximo: int, parar: Event, logger: Logger,
) -> Resultado:
    numero, impressao = fatura.numero, fatura.impressao()
    anterior = estado.consultar(numero)
    if anterior:
        if anterior["impressao"] == impressao and anterior["fase"] == "concluido":
            return numero, "JA_LANCADO", anterior["id_erp"], 0
        logger.error("%s: estado divergente ou incerto; conciliação necessária.", numero)
        return numero, "FALHA", "", 0

    tentativas = 0
    for tentativa in range(1, maximo + 1):
        if parar.is_set():
            break
        resposta = None
        try:
            estado.guardar(numero, impressao, "enviando")
        except OSError:
            logger.error("%s: não foi possível persistir a intenção.", numero)
            return numero, "FALHA", "", tentativas
        tentativas += 1
        try:
            resposta = sessao.post(url, json=fatura.payload(), timeout=timeout,
                                   headers={"Authorization": f"Bearer {token}"},
                                   allow_redirects=False)
        except requests.ConnectTimeout:
            repetir = True
        except requests.ConnectionError as erro:
            repetir = _conexao_recusada(erro)
        except Exception:
            # Sem evidência de falha antes do envio, o desfecho é incerto.
            repetir = False
        else:
            try:
                status = resposta.status_code
                if status in (201, 409):
                    try:
                        dados = resposta.json()
                    except ValueError:
                        dados = {}
                    id_erp = dados.get("id_erp") if isinstance(dados, dict) else None
                    id_erp = id_erp.strip() if isinstance(id_erp, str) else ""
                    try:
                        estado.guardar(numero, impressao, "concluido", id_erp)
                    except OSError:
                        logger.error("%s: resposta confirmada, mas a gravação local falhou; concilie.", numero)
                        return numero, "FALHA", "", tentativas
                    logger.info("%s: HTTP %d em %d tentativa(s).", numero, status, tentativas)
                    return numero, ("LANCADO" if status == 201 else "JA_LANCADO"), id_erp, tentativas
                repetir = status == 503
            except Exception:
                # O POST já foi contado. A intenção bloqueia reenvio se a persistência falhar.
                try:
                    estado.guardar(numero, impressao, "incerto")
                except OSError:
                    pass
                logger.error("%s: falha ao interpretar a resposta; concilie.", numero)
                return numero, "FALHA", "", tentativas

        definitiva = resposta is not None and resposta.status_code in (400, 401)
        try:
            if repetir or definitiva:
                estado.remover(numero)
            else:
                estado.guardar(numero, impressao, "incerto")
        except OSError:
            logger.error("%s: atualização do estado falhou; concilie.", numero)
            return numero, "FALHA", "", tentativas
        if not repetir:
            logger.error("%s: %s.", numero, f"HTTP {resposta.status_code}"
                         if definitiva else "resultado remoto incerto; concilie")
            break
        if tentativa < maximo:
            espera = _espera(tentativa, resposta)
            logger.warning("%s: tentativa %d sem lançamento confirmado; nova tentativa em %.1f s.",
                           numero, tentativa, espera)
            if parar.wait(espera):
                break
        else:
            logger.error("%s: limite de tentativas atingido.", numero)
    return numero, "FALHA", "", tentativas


def processar_fila(
    entradas: list[tuple[str, Fatura | None]], estado: EstadoExecucao,
    config: Mapping[str, TIPO_CONFIG], logger: Logger,
) -> list[Resultado]:
    resultados: list[Resultado | None] = [None] * len(entradas)
    grupos: dict[str, list[int]] = {}
    for i, (numero, _) in enumerate(entradas):
        grupos.setdefault(numero, []).append(i)
    fila: Queue[list[int] | None] = Queue()
    parar = Event()
    for numero, indices in grupos.items():
        itens = [entradas[i][1] for i in indices]
        if None in itens or len(set(itens)) != 1:
            logger.error("Linhas %s: dados inválidos ou conflito de payload; nenhum POST.", indices)
            for i in indices:
                resultados[i] = numero, "FALHA", "", 0
        else:
            fila.put(indices)
    for _ in range(2):
        fila.put(None)

    def worker() -> None:
        while True:
            indices = fila.get()
            try:
                if indices is None:
                    return
                if parar.is_set():
                    continue
                numero, fatura = entradas[indices[0]]
                assert fatura is not None
                try:
                    with requests.Session() as sessao:
                        sessao.trust_env = False
                        resultado = lancar(fatura, sessao, estado, str(config["ERP_API_URL"]),
                                           str(config["ERP_TOKEN"]), float(str(config["TIMEOUT_SEGUNDOS"])),
                                           int(str(config["MAX_RETRIES"])), parar, logger)
                except Exception:
                    # Se houve envio, a intenção já persistida impede reenvio cego.
                    logger.error("Linha %d: falha inesperada; verifique o estado.", indices[0])
                    resultado = numero, "FALHA", "", 0
                resultados[indices[0]] = resultado
                for i in indices[1:]:
                    status = "FALHA" if resultado[1] == "FALHA" else "JA_LANCADO"
                    resultados[i] = numero, status, resultado[2], 0
            finally:
                fila.task_done()

    workers = [Thread(target=worker, name=f"erp-worker-{i}") for i in (1, 2)]
    for thread in workers:
        thread.start()
    try:
        fila.join()
    except KeyboardInterrupt:
        parar.set()
        fila.join()
        raise
    finally:
        for thread in workers:
            thread.join()
    assert all(resultado is not None for resultado in resultados)
    return [resultado for resultado in resultados if resultado is not None]


def executar_erp(
    config: Mapping[str, TIPO_CONFIG], saida: Path, caminho_estado: Path, logger: Logger
) -> ResultadoEtapa:
    destino = saida / "lancamentos_erp.csv"
    temporario = saida / "lancamentos_erp.csv.tmp"
    try:
        with bloquear_execucao(caminho_estado):
            destino.unlink(missing_ok=True)
            estado = EstadoExecucao(caminho_estado, str(config["ERP_API_URL"]))
            entradas = ler_faturas(saida / "relatorio_faturas.xlsx")
            resultados = processar_fila(entradas, estado, config, logger)
            try:
                with temporario.open("w", encoding="utf-8", newline="") as arquivo:
                    escritor = csv.writer(arquivo, lineterminator="\n")
                    escritor.writerow(COLUNAS)
                    escritor.writerows(resultados)
                temporario.replace(destino)
            finally:
                temporario.unlink(missing_ok=True)
    except ErroEstado as erro:
        logger.error("%s", erro)
        return ResultadoEtapa(Situacao.FALHA, str(erro))
    except (OSError, ValueError, KeyError, BadZipFile, InvalidFileException, ParseError):
        logger.error("Falha de leitura ou gravação do ERP.")
        return ResultadoEtapa(Situacao.FALHA, "Falha de leitura ou gravação do ERP.")
    falhas = sum(linha[1] == "FALHA" for linha in resultados)
    situacao = Situacao.PARCIAL if falhas else Situacao.CONCLUIDA
    return ResultadoEtapa(situacao, f"{len(resultados)} linha(s); {falhas} falha(s); "
                          f"{sum(linha[3] for linha in resultados)} tentativa(s).")

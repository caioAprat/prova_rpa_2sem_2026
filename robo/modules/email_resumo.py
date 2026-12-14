"""Validação das saídas, resumo e entrega no SMTP simulado."""

from collections import Counter
from collections.abc import Mapping
import csv
from email import policy
from email.message import EmailMessage
from hashlib import sha256
from io import BytesIO
import json
from logging import Logger
from pathlib import Path
import smtplib
import ssl
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from config.configuracao import TIPO_CONFIG
from modules.catalogo import COLUNAS as CATALOGO
from modules.erp import COLUNAS as ERP
from modules.estado import ErroEstado, EstadoExecucao, bloquear_execucao
from modules.faturas import CABECALHOS
from modules.lote import SAIDA as LOTES
from modules.tipos import APROVACOES_PORTAL as APROVACOES
from modules.tipos import PENDENCIAS_PORTAL as PENDENCIAS
from modules.tipos import ResultadoEtapa, Situacao


ASSUNTO = "[RPA ContaFacil] Resumo da execucao"
ANEXO = "relatorio_faturas.xlsx"
STATUS_LOTE = ("APROVADO", "AUDITORIA", "REJEITADO_CADASTRO", "ERRO_CRITICO", "NAO_PROCESSADO")


def validar_smtp_local(config: Mapping[str, TIPO_CONFIG]) -> None:
    if config["MODO_PRODUCAO"] or str(config["SMTP_HOST"]).lower() not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("O e-mail desta etapa exige SMTP simulado local.")


def _ler_csv(saida: Path, nome: str, colunas: tuple[str, ...]) -> list[tuple[str, ...]]:
    with (saida / nome).open(encoding="utf-8-sig", newline="") as arquivo:
        leitor = csv.reader(arquivo, strict=True)
        if tuple(next(leitor, [])) != colunas:
            raise ValueError("Cabeçalho inválido.")
        linhas = [tuple(linha) for linha in leitor]
    if any(len(linha) != len(colunas) for linha in linhas):
        raise ValueError("Linha incompleta.")
    return linhas


def _ler_excel(anexo: bytes) -> dict[str, list[tuple]]:
    livro = load_workbook(BytesIO(anexo), read_only=True, data_only=True, keep_links=False)
    try:
        abas = {}
        for nome, colunas in CABECALHOS.items():
            linhas = livro[nome].values
            if next(linhas, ()) != colunas:
                raise ValueError("Cabeçalho do Excel inválido.")
            abas[nome] = list(linhas)
            if any(len(linha) != len(colunas) or any(v is None for v in linha) for linha in abas[nome]):
                raise ValueError("Linha incompleta no Excel.")
        return abas
    finally:
        livro.close()


def montar_mensagem(saida: Path, remetente: str, destinatario: str, *, aviso: str = "") -> tuple[EmailMessage, str]:
    lote = _ler_csv(saida, "lote_resultado.csv", LOTES)
    produtos = _ler_csv(saida, "catalogo.csv", CATALOGO)
    erp = _ler_csv(saida, "lancamentos_erp.csv", ERP)
    portal = _ler_csv(saida, "portal_aprovacoes.csv", APROVACOES)
    pendentes_portal = _ler_csv(saida, "portal_pendencias.csv", PENDENCIAS)
    anexo = (saida / ANEXO).read_bytes()
    abas = _ler_excel(anexo)
    status = Counter(linha[-1] for linha in lote)
    if status.keys() - set(STATUS_LOTE):
        raise ValueError("Status de lote inválido.")
    if Counter(e[0] for e in erp) != Counter(f[1] for f in abas["faturas"]):
        raise ValueError("O CSV ERP não corresponde à aba de faturas.")
    if any(e[1] not in ("LANCADO", "JA_LANCADO", "FALHA") or not e[3].isascii()
           or not e[3].isdigit() for e in erp):
        raise ValueError("Resultado ERP inválido.")
    if (len({p[0] for p in portal}) != len(portal)
            or not {p[0] for p in pendentes_portal} <= {p[0] for p in portal}
            or any(not all(p) for p in pendentes_portal)
            or any(p[2] not in ("APROVADA", "AGUARDANDO_HUMANO")
                   or (not p[1] or not p[3] if p[2] == "APROVADA" else bool(p[1] or p[3]))
                   for p in portal)):
        raise ValueError("Resultados do portal incompletos ou inválidos.")
    if (len({p[0] for p in produtos}) != len(produtos)
            or any(not all(p) or p[-1] not in ("sim", "nao") for p in produtos)):
        raise ValueError("Produtos inválidos no catálogo.")

    faturas = abas["faturas"]
    arquivos = {f[0] for f in faturas}
    anomalias = {a[0] for a in abas["anomalias"]}
    pendencias = {p[0] for p in abas["pendencias"]}
    if (len(pendencias) != len(abas["pendencias"]) or not anomalias <= arquivos
            or pendencias & arquivos
            or sum(row[1] for row in abas["resumo_fornecedor"]) != len(faturas)):
        raise ValueError("Abas de faturas inconsistentes.")
    confirmados = {e[0] for e in erp if e[1] in ("LANCADO", "JA_LANCADO")}
    falhas = {e[0] for e in erp if e[1] == "FALHA"} - confirmados
    aprovacoes = sum(p[2] == "APROVADA" for p in portal)

    mensagem = EmailMessage(policy=policy.SMTP)
    mensagem["From"] = remetente
    mensagem["To"] = destinatario
    mensagem["Subject"] = ASSUNTO
    contagens = "\n".join(f"- {nome}: {status[nome]}" for nome in STATUS_LOTE)
    mensagem.set_content(
        f"{aviso}Pagamentos por status:\n{contagens}\n\n"
        f"Faturas lançadas (incluindo já lançadas): {len(confirmados)}\n"
        f"Faturas com falha no ERP: {len(falhas)}\n"
        f"Faturas pendentes: {len(pendencias)}\n"
        f"Faturas com anomalias: {len(anomalias)}\n"
        f"Ocorrências de anomalias: {len(abas['anomalias'])}\n"
        f"Aprovações no portal: {aprovacoes}\n"
        f"Produtos no catálogo: {len(produtos)}\n"
    )
    mensagem.add_attachment(anexo, maintype="application",
                             subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             filename=ANEXO)
    # Deduplica pelos dados e conteúdo das células, sem metadados do XLSX,
    # tentativas HTTP ou distinção transitória entre LANCADO e JA_LANCADO.
    resultados_erp = [(n, "CONFIRMADO" if s != "FALHA" else s) for n, s, _, _ in erp]
    identidade = json.dumps([remetente, destinatario, lote, produtos, resultados_erp,
                             pendentes_portal, portal, abas], ensure_ascii=False,
                            separators=(",", ":"), sort_keys=True)
    return mensagem, sha256(identidade.encode("utf-8")).hexdigest()


def _enviar(config: Mapping[str, TIPO_CONFIG], mensagem: EmailMessage,
            chave: str, estado: EstadoExecucao, logger: Logger) -> ResultadoEtapa:
    atual = estado.consultar(chave)
    if atual is not None:
        if atual["fase"] == "concluido":
            return ResultadoEtapa(Situacao.CONCLUIDA, "Resumo equivalente já confirmado; nenhum envio.")
        return ResultadoEtapa(Situacao.FALHA, "Entrega anterior incerta. Concilie antes de reenviar.")

    smtp = None
    try:
        smtp = smtplib.SMTP(str(config["SMTP_HOST"]), int(str(config["SMTP_PORTA"])),
                           timeout=float(str(config["TIMEOUT_SEGUNDOS"])))
        smtp.ehlo_or_helo_if_needed()
        if config["SMTP_TLS"]:
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        if config["SMTP_USUARIO"]:
            smtp.login(str(config["SMTP_USUARIO"]), str(config["SMTP_SENHA"]))
        envio = smtp.mail(str(mensagem["From"]))
        destino = smtp.rcpt(str(mensagem["To"])) if envio[0] == 250 else envio
        if envio[0] != 250 or destino[0] not in (250, 251):
            raise smtplib.SMTPResponseException(destino[0], b"Envelope recusado")

        estado.guardar_email(chave, "enviando")
        try:
            resposta, _ = smtp.data(mensagem.as_bytes())
        except smtplib.SMTPDataError as erro:
            resposta = erro.smtp_code
        except (smtplib.SMTPException, OSError):
            estado.guardar_email(chave, "incerto")
            logger.error("A resposta SMTP não chegou após iniciar DATA; conciliação necessária.")
            return ResultadoEtapa(Situacao.FALHA, "Entrega SMTP incerta. Concilie antes de reenviar.")
        if resposta != 250:
            estado.remover(chave)
            logger.error("O SMTP recusou a mensagem (código %d).", resposta)
            return ResultadoEtapa(Situacao.FALHA, "O SMTP recusou a mensagem.")
        estado.guardar_email(chave, "concluido")
        return ResultadoEtapa(Situacao.CONCLUIDA, "Resumo aceito pelo SMTP simulado.")
    except (smtplib.SMTPException, OSError):
        logger.error("Falha de acesso, autenticação ou persistência do envio SMTP.")
        return ResultadoEtapa(Situacao.FALHA, "Falha no envio SMTP; confira os registros e o estado.")
    finally:
        if smtp is not None:
            try:
                smtp.close()
            except OSError:
                logger.warning("Não foi possível fechar a conexão SMTP normalmente.")


def executar_email(config: Mapping[str, TIPO_CONFIG], saida: Path,
                   caminho_estado: Path, logger: Logger, *, isolado: bool = True) -> ResultadoEtapa:
    try:
        validar_smtp_local(config)
        with bloquear_execucao(caminho_estado):
            destino = f"{str(config['SMTP_HOST']).lower()}:{config['SMTP_PORTA']}"
            estado = EstadoExecucao(caminho_estado, destino, dominio="email")
            aviso = ""
            if isolado and (caminho_estado.parent / "tudo_incompleto").exists():
                aviso = "Última execução integrada incompleta. Estas saídas podem ser anteriores ou parciais.\n\n"
            mensagem, chave = montar_mensagem(saida, str(config["EMAIL_REMETENTE"]),
                                              str(config["EMAIL_DESTINATARIO"]), aviso=aviso)
            return _enviar(config, mensagem, chave, estado, logger)
    except (ErroEstado, ValueError, OSError, csv.Error, BadZipFile, InvalidFileException,
            ParseError, KeyError, TypeError):
        logger.error("Saídas ou estado inválidos; verifique os arquivos antes de enviar.")
        return ResultadoEtapa(Situacao.FALHA, "Resumo indisponível: configuração, arquivos ou estado inválidos.")

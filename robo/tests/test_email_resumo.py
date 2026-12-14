import contextlib
import csv
import io
import json
import logging
from pathlib import Path
import smtplib
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile
from email import policy
from email.parser import BytesParser

from openpyxl import Workbook

import main
from modules.email_resumo import ANEXO, ASSUNTO, executar_email, montar_mensagem
from modules.estado import EstadoExecucao
from modules.tipos import Situacao


CONFIG = {"MODO_PRODUCAO": False, "SMTP_HOST": "127.0.0.1", "SMTP_PORTA": 1025,
          "SMTP_TLS": False, "SMTP_USUARIO": "", "SMTP_SENHA": "", "TIMEOUT_SEGUNDOS": 2.5,
          "EMAIL_REMETENTE": "origem@example.invalid", "EMAIL_DESTINATARIO": "destino@example.invalid"}
N = "NF-2031-0001"


class TestEmail(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.pasta = Path(temp.name)
        self.estado = self.pasta / "estado" / "estado.json"
        self.logger = logging.getLogger("teste.email")
        self.csv("lote_resultado.csv", "lote,id_pagamento,cnpj,valor,vencimento,status",
                 [("a", "PG-0001", "00.000.001/0001-36", "15.00", "01/02/2031", "APROVADO"),
                  ("a", "PG-0002", "", "", "", "NAO_PROCESSADO")])
        self.csv("catalogo.csv", "sku,nome,fornecedor,preco,em_promocao",
                 [("A", "Item", "Fornecedor", "1.50", "nao")])
        self.csv("portal_pendencias.csv", "numero,fornecedor,cnpj,categoria,valor,vencimento",
                 [("FT-1", "Fornecedor", "00.000.001/0001-36", "Limpeza", "15.00", "01/02/2031"),
                  ("FT-2", "Fornecedor", "00.000.001/0001-36", "Limpeza", "15000.00", "02/02/2031")])
        self.csv("portal_aprovacoes.csv", "numero,centro_custo,status,protocolo",
                 [("FT-1", "CC-200", "APROVADA", "PRT-1"), ("FT-2", "", "AGUARDANDO_HUMANO", "")])
        self.erp()
        livro = Workbook()
        livro.remove(livro.active)
        abas = (
            ("faturas", "arquivo,numero,documento,razao_social,categoria,emissao,vencimento,moeda,valor_original,cotacao,valor_brl,email_contato",
             [("a.pdf", N, "000000001", "Fornecedor", "Limpeza", "02/02/2031", "01/02/2031",
               "BRL", 200, 1, 200, "contato@example.invalid")]),
            ("pendencias", "arquivo,motivo", [("b.pdf", "ARQUIVO_ILEGIVEL")]),
            ("resumo_fornecedor", "razao_social,qtd_faturas,total_brl", [("Fornecedor", 1, 200)]),
            ("anomalias", "arquivo,tipo,detalhe", [("a.pdf", "VALOR_ACIMA_ALCADA", "teste"),
                                                   ("a.pdf", "VENCIMENTO_ANTES_EMISSAO", "teste")]),
        )
        for nome, header, linhas in abas:
            folha = livro.create_sheet(nome)
            folha.append(header.split(","))
            for linha in linhas:
                folha.append(linha)
        livro.save(self.pasta / ANEXO)
        livro.close()

    def csv(self, nome, cabecalho, linhas):
        with (self.pasta / nome).open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(cabecalho.split(","))
            w.writerows(linhas)

    def erp(self, status="LANCADO", numero=N):
        self.csv("lancamentos_erp.csv", "numero,status,id_erp,tentativas",
                 [(numero, status, "ERP-ID", "1" if status == "LANCADO" else "0")])

    def resultado(self, **config):
        return executar_email({**CONFIG, **config}, self.pasta, self.estado, self.logger)

    @staticmethod
    def smtp_mock(ctor):
        smtp = ctor.return_value
        smtp.mail.return_value = (250, b"ok")
        smtp.rcpt.return_value = (250, b"ok")
        smtp.data.return_value = (250, b"ok")
        return smtp

    def test_corpo_contagens_assunto_destinatarios_e_anexo(self):
        msg, _ = montar_mensagem(self.pasta, "outro@example.invalid", "teste@example.invalid")
        self.assertEqual(str(msg["From"]), "outro@example.invalid")
        self.assertEqual(str(msg["To"]), "teste@example.invalid")
        self.assertEqual(str(msg["Subject"]), ASSUNTO)
        corpo = msg.get_body(preferencelist=("plain",)).get_content()
        for esperada in ("APROVADO: 1", "NAO_PROCESSADO: 1", "AUDITORIA: 0",
                         "Faturas lançadas (incluindo já lançadas): 1", "Faturas pendentes: 1",
                         "Faturas com anomalias: 1", "Ocorrências de anomalias: 2",
                         "Aprovações no portal: 1", "Produtos no catálogo: 1"):
            self.assertIn(esperada, corpo)
        anexo, = list(msg.iter_attachments())
        self.assertEqual(anexo.get_filename(), ANEXO)
        self.assertEqual(anexo.get_payload(decode=True), (self.pasta / ANEXO).read_bytes())

    def test_bloqueia_saida_ausente_invalida_e_anexo_ilegivel(self):
        for arquivo, alteracao in (("catalogo.csv", b"cabecalho\n"),
                                   ("lancamentos_erp.csv", b"numero,status,id_erp,tentativas\n"),
                                   (ANEXO, b"xlsx invalido"), (ANEXO, None)):
            with self.subTest(arquivo=arquivo, alteracao=alteracao):
                p = self.pasta / arquivo
                original = p.read_bytes()
                if alteracao is None:
                    p.unlink()
                else:
                    p.write_bytes(alteracao)
                try:
                    with patch("modules.email_resumo.smtplib.SMTP") as ctor, self.assertLogs(self.logger, "ERROR"):
                        self.assertEqual(self.resultado().situacao, Situacao.FALHA)
                    ctor.assert_not_called()
                finally:
                    p.write_bytes(original)

    def test_aviso_de_procedencia_chega_ao_destinatario(self):
        self.estado.parent.mkdir(parents=True, exist_ok=True)
        (self.estado.parent / "tudo_incompleto").touch()
        with patch("modules.email_resumo.smtplib.SMTP") as ctor:
            smtp = self.smtp_mock(ctor)
            self.assertEqual(self.resultado().codigo, 0)
            enviada = BytesParser(policy=policy.default).parsebytes(smtp.data.call_args.args[0])
            self.assertIn("anteriores ou parciais", enviada.get_body().get_content())

    def test_envio_persistido_sem_reenvio_com_excel_equivalente_e_ja_lancado(self):
        with patch("modules.email_resumo.smtplib.SMTP") as ctor:
            smtp = self.smtp_mock(ctor)
            primeiro = self.resultado()
            self.erp("JA_LANCADO")
            with ZipFile(self.pasta / ANEXO, "a") as z:
                z.comment = b"metadado diferente"
            segundo = self.resultado()
            self.assertEqual((primeiro.codigo, segundo.codigo), (0, 0))
            self.assertIn("nenhum envio", segundo.mensagem)
            ctor.assert_called_once_with("127.0.0.1", 1025, timeout=2.5)
            smtp.data.assert_called_once()
            smtp.close.assert_called_once()
            msg = BytesParser(policy=policy.default).parsebytes(smtp.data.call_args.args[0])
            self.assertEqual(msg["To"], CONFIG["EMAIL_DESTINATARIO"])
            self.assertEqual(self.resultado(EMAIL_DESTINATARIO="outro@example.invalid").codigo, 0)
            self.assertEqual(smtp.data.call_count, 2)
        dados = json.loads(self.estado.read_text(encoding="utf-8"))
        self.assertEqual(dados["versao"], 3)
        self.assertTrue(all(v["fase"] == "concluido" for v in next(iter(dados["email"].values())).values()))

    def test_tls_e_autenticacao(self):
        with patch("modules.email_resumo.smtplib.SMTP") as ctor:
            smtp = self.smtp_mock(ctor)
            self.assertEqual(self.resultado(SMTP_TLS=True, SMTP_USUARIO="usuario-teste",
                                            SMTP_SENHA="senha-teste").codigo, 0)
            smtp.starttls.assert_called_once()
            smtp.login.assert_called_once_with("usuario-teste", "senha-teste")
            ordem = [chamada[0] for chamada in smtp.method_calls]
            self.assertLess(ordem.index("starttls"), ordem.index("login"))

    def test_falha_antes_de_data_nao_cria_intencao(self):
        for motivo in ("conexao", "auth", "destinatario"):
            with self.subTest(motivo=motivo):
                with patch("modules.email_resumo.smtplib.SMTP") as ctor, self.assertLogs(self.logger, "ERROR"):
                    smtp = self.smtp_mock(ctor)
                    if motivo == "conexao":
                        ctor.side_effect = ConnectionRefusedError
                    elif motivo == "auth":
                        smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b"senha-teste")
                    else:
                        smtp.rcpt.return_value = (550, b"recusado")
                    self.assertEqual(self.resultado(SMTP_USUARIO="usuario", SMTP_SENHA="senha-teste").codigo, 1)
                    smtp.data.assert_not_called()
                self.assertFalse(self.estado.exists())

    def test_falha_incerta_nao_repete_data_e_recusa_explicita_pode_ser_retentada(self):
        with patch("modules.email_resumo.smtplib.SMTP") as ctor, self.assertLogs(self.logger, "ERROR"):
            smtp = self.smtp_mock(ctor)
            smtp.data.return_value = (550, b"recusado")
            self.assertEqual(self.resultado().codigo, 1)
            smtp.data.side_effect = smtplib.SMTPServerDisconnected("resposta perdida")
            self.assertEqual(self.resultado().codigo, 1)
            self.assertIn("anterior incerta", self.resultado().mensagem)
            self.assertEqual(smtp.data.call_count, 2)

    def test_migra_estado_v2_preservando_erp_e_portal(self):
        self.estado.parent.mkdir()
        base = self.estado
        erp = EstadoExecucao(base, "erp")
        erp.guardar(N, "a"*64, "concluido", "ERP-ID")
        portal = EstadoExecucao(base, "portal", "portal")
        portal.guardar_aprovacao("FT-1", "b"*64, "concluido", "CC-200", "PRT-1")
        anterior = json.loads(base.read_text(encoding="utf-8"))
        base.write_text(json.dumps({k: v if k != "versao" else 2 for k,v in anterior.items() if k != "email"}), encoding="utf-8")
        with patch("modules.email_resumo.smtplib.SMTP") as ctor:
            self.smtp_mock(ctor)
            self.assertEqual(self.resultado().codigo, 0)
        dados = json.loads(base.read_text(encoding="utf-8"))
        self.assertEqual((dados["versao"], dados["erp"], dados["portal"]), (3, anterior["erp"], anterior["portal"]))

    def test_bloqueia_smtp_externo(self):
        with patch("modules.email_resumo.smtplib.SMTP") as ctor, self.assertLogs(self.logger, "ERROR"):
            self.assertEqual(self.resultado(SMTP_HOST="example.invalid").codigo, 1)
        ctor.assert_not_called()

    def test_email_na_cli_e_no_menu(self):
        with (
            patch.object(main, "__file__", str(self.pasta / "main.py")),
            patch.object(main, "carregar_configuracao", return_value=CONFIG),
            patch("builtins.input", side_effect=["8", "0"]),
            patch("modules.email_resumo.executar_email") as executar,
            patch("modules.logs.configurar_logging", return_value=self.logger),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            from modules.tipos import ResultadoEtapa
            executar.return_value = ResultadoEtapa(Situacao.CONCLUIDA, "smtp simulado")
            self.assertEqual(main.main(["email"]), 0)
            self.assertEqual(main.main([]), 0)
        self.assertEqual(executar.call_count, 2)
        self.assertIn("email: smtp simulado", stdout.getvalue())

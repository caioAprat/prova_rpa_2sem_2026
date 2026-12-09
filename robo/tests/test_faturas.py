import asyncio
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from decimal import Decimal
from io import StringIO
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook, load_workbook
import requests

import main
from config.configuracao import ErroConfiguracao
from modules.faturas import CampoAusente, consultar_cotacao, consultar_cotacoes, executar_faturas, extrair_campos
from modules.tipos import Situacao


CNPJ = "00.000.001/0001-36"
NIF_USD = "001234567"
NIF_EUR = "002345678"
PADRAO = f"""Numero: NF-2030-0010
Emissao: 01/02/2030 Vencimento: 15/02/2030
CNPJ: {CNPJ}
Contato: contato@example.invalid
VALOR TOTAL: R$ 1.500,00
"""


def documento_estrangeiro(nif, moeda, valor, numero="NF-2030-0020"):
    return f"""Invoice number: {numero}
Tax ID: {nif}
Date: 2030-02-01 Due date: 2030-02-15
Billing contact: billing@example.invalid
Total: {moeda} {valor}
"""


def escrever_pdf(caminho, texto):
    """PDF sintético de uma página, com offsets calculados a partir dos bytes."""
    linhas = ["BT /F1 12 Tf 50 750 Td"]
    for linha in texto.splitlines():
        esc = linha.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        linhas.append(f"({esc}) Tj 0 -15 Td")
    dados = ("\n".join(linhas) + "\nET").encode("cp1252")
    objetos = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(dados)).encode() + b" >>\nstream\n" + dados + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    posicoes = []
    for i, objeto in enumerate(objetos, 1):
        posicoes.append(len(pdf))
        pdf.extend(f"{i} 0 obj\n".encode() + objeto + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for posicao in posicoes:
        pdf.extend(f"{posicao:010d} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    caminho.write_bytes(pdf)


class TestExtracao(unittest.TestCase):
    def test_tres_leiautes_e_zeros_iniciais(self):
        nacional = extrair_campos(PADRAO)
        self.assertEqual((nacional.documento, nacional.valor, nacional.emissao, nacional.moeda_explicita),
                         ("00000001000136", Decimal("1500.00"), date(2030, 2, 1), "BRL"))
        bilingue = extrair_campos("""Doc No. NF-2030-0030
Supplier ID 00000001000136
Issue date 2030-02-01
Due 2030-02-15
E-mail para duvidas: contas@example.invalid
Total: 830.40
""")
        self.assertEqual((bilingue.documento, bilingue.valor, bilingue.vencimento, bilingue.moeda_explicita),
                         ("00000001000136", Decimal("830.40"), date(2030, 2, 15), None))
        for nif, moeda, valor in ((NIF_USD, "USD", "1,200.50"), (NIF_EUR, "EUR", "1,200.50")):
            with self.subTest(moeda=moeda):
                nota = extrair_campos(documento_estrangeiro(nif, moeda, valor))
                self.assertEqual((nota.documento, nota.valor, nota.moeda_explicita),
                                 (nif, Decimal("1200.50"), moeda))

    def test_campo_ausente_e_conteudo_invalido(self):
        with self.assertRaisesRegex(CampoAusente, "^valor_original$"):
            extrair_campos(PADRAO.split("VALOR TOTAL")[0])
        for texto in (PADRAO.replace("15/02/2030", "31/02/2030"),
                      PADRAO.replace("1.500,00", "sem valor"),
                      PADRAO.replace("contato@example.invalid", "invalido")):
            with self.subTest(texto=texto), self.assertRaises(ValueError) as erro:
                extrair_campos(texto)
            self.assertNotIsInstance(erro.exception, CampoAusente)


class TestCotacoes(unittest.TestCase):
    def test_http_json_bid_e_timeout(self):
        with patch("modules.faturas.requests.Session") as fabrica:
            sessao = fabrica.return_value.__enter__.return_value
            resposta = Mock(status_code=200)
            sessao.get.return_value = resposta
            resposta.json.return_value = {"USDBRL": {"bid": "5.4321"}}
            self.assertEqual(consultar_cotacao("http://localhost/api/cotacao/", "USD", 0.2), Decimal("5.4321"))
            sessao.get.assert_called_once_with(
                "http://localhost/api/cotacao/USD-BRL", timeout=0.2, allow_redirects=False)
            for dados in ([], {}, {"USDBRL": []}, *(
                {"USDBRL": {"bid": valor}} for valor in ("NaN", "Infinity", "0", "-1", True, None)
            )):
                with self.subTest(dados=dados), self.assertRaises(ValueError):
                    resposta.json.return_value = dados
                    consultar_cotacao("http://localhost", "USD", 0.2)
            resposta.json.side_effect = ValueError("JSON inválido")
            with self.assertRaises(ValueError):
                consultar_cotacao("http://localhost", "USD", 0.2)
            resposta.status_code = 503
            with self.assertRaisesRegex(ValueError, "HTTP"):
                consultar_cotacao("http://localhost", "USD", 0.2)
            sessao.get.side_effect = requests.Timeout
            with self.assertRaises(requests.Timeout):
                consultar_cotacao("http://localhost", "USD", 0.2)

    def test_concorrencia_com_barreira_e_falha_isolada(self):
        barreira = Barrier(2, timeout=2)

        def consultar(base, moeda, timeout):
            barreira.wait()
            if moeda == "EUR":
                raise requests.Timeout
            return Decimal("5.25")

        logger = logging.getLogger("test.cotacao")
        with patch("modules.faturas.consultar_cotacao", side_effect=consultar), self.assertLogs(logger, "INFO") as logs:
            taxas = asyncio.run(consultar_cotacoes("http://localhost", 0.2, logger))
        self.assertEqual(taxas, {"BRL": Decimal(1), "USD": Decimal("5.25")})
        self.assertTrue(any("Tempo total" in linha for linha in logs.output))
        self.assertTrue(any("EUR-BRL" in linha for linha in logs.output))


class TestRelatorio(unittest.TestCase):
    def setUp(self):
        pasta = TemporaryDirectory()
        self.addCleanup(pasta.cleanup)
        self.raiz = Path(pasta.name).resolve()
        self.pdfs = self.raiz / "pdfs"
        self.pdfs.mkdir()
        self.saida = self.raiz / "robo" / "saida"
        self.xlsx = self.saida / "relatorio_faturas.xlsx"
        self.cadastro = self.raiz / "fornecedores.xlsx"
        livro = Workbook()
        livro.active.title = "fornecedores"
        for linha in (("documento", "razao_social", "categoria", "moeda"),
                      (CNPJ, "Local", "Serviços", "BRL"), (NIF_USD, "US", "Itens", "USD"),
                      (NIF_EUR, "EU", "Itens", "EUR")):
            livro.active.append(linha)
        livro.save(self.cadastro)
        livro.close()
        self.config = {"DIRETORIO_FATURAS": self.pdfs, "ARQUIVO_FORNECEDORES": self.cadastro,
                       "COTACAO_URL": "http://localhost", "TIMEOUT_SEGUNDOS": 0.5, "LIMITE_ALCADA": 1500.0}
        self.taxas = {"BRL": Decimal(1), "USD": Decimal("5.25"), "EUR": Decimal("6.1")}
        self.logger = logging.getLogger("teste.relatorio")

    def rodar(self, taxas):
        with patch("modules.faturas.consultar_cotacoes", return_value=taxas):
            return executar_faturas(self.config, self.saida, self.logger)

    def test_quatro_abas_tipos_somas_ordenacao_e_anomalias(self):
        escrever_pdf(self.pdfs / "z-local.pdf", PADRAO)
        escrever_pdf(self.pdfs / "a-us.PDF", documento_estrangeiro(NIF_USD, "USD", "1,250.01", "NF-2030-0010")
                     .replace("Due date: 2030-02-15", "Due date: 2030-01-15"))
        escrever_pdf(self.pdfs / "c-eu.pdf", documento_estrangeiro(NIF_EUR, "EUR", "1.02"))
        escrever_pdf(self.pdfs / "v-local.pdf", PADRAO.replace("0010", "0030").replace("1.500,00", "1,10"))
        escrever_pdf(self.pdfs / "b-sem-total.pdf", PADRAO.split("VALOR TOTAL")[0])
        escrever_pdf(self.pdfs / "g-desconhecido.pdf", documento_estrangeiro("003456789", "USD", "1.02"))
        (self.pdfs / "f-corrompido.pdf").write_bytes(b"%PDF-1.4\nsem dados")
        with self.assertLogs(self.logger, "WARNING"):
            resultado = self.rodar(self.taxas)
        self.assertIs(resultado.situacao, Situacao.CONCLUIDA)

        livro = load_workbook(self.xlsx)
        try:
            self.assertEqual(livro.sheetnames, ["faturas", "pendencias", "resumo_fornecedor", "anomalias"])
            faturas = list(livro["faturas"].values)
            self.assertEqual(faturas[0], ("arquivo", "numero", "documento", "razao_social", "categoria",
                                        "emissao", "vencimento", "moeda", "valor_original", "cotacao",
                                        "valor_brl", "email_contato"))
            self.assertEqual([f[0] for f in faturas[1:]], ["a-us.PDF", "z-local.pdf", "c-eu.pdf", "v-local.pdf"])
            self.assertEqual(faturas[1][2:11], (NIF_USD, "US", "Itens", "01/02/2030", "15/01/2030",
                                                "USD", 1250.01, 5.25, 6562.55))
            self.assertEqual(faturas[2][2], CNPJ)
            self.assertEqual(faturas[3][2], NIF_EUR)
            self.assertEqual(faturas[3][8:11], (1.02, 6.1, 6.22))
            self.assertEqual(livro["faturas"]["C2"].data_type, "s")
            self.assertEqual(livro["faturas"]["J2"].data_type, "n")
            self.assertEqual(livro["faturas"]["K2"].number_format, "0.00")
            self.assertEqual(list(livro["pendencias"].values), [
                ("arquivo", "motivo"), ("b-sem-total.pdf", "CAMPO_AUSENTE:valor_original"),
                ("f-corrompido.pdf", "ARQUIVO_ILEGIVEL"), ("g-desconhecido.pdf", "FORNECEDOR_NAO_CADASTRADO"),
            ])
            self.assertEqual(list(livro["resumo_fornecedor"].values), [
                ("razao_social", "qtd_faturas", "total_brl"), ("US", 1, 6562.55),
                ("Local", 2, 1501.1), ("EU", 1, 6.22),
            ])
            self.assertIs(type(livro["resumo_fornecedor"]["B3"].value), int)
            anomalias = list(livro["anomalias"].values)
            self.assertEqual(anomalias[0], ("arquivo", "tipo", "detalhe"))
            self.assertEqual([a[:2] for a in anomalias[1:]], [
                ("a-us.PDF", "NUMERO_DUPLICADO"), ("a-us.PDF", "VALOR_ACIMA_ALCADA"),
                ("a-us.PDF", "VENCIMENTO_ANTES_EMISSAO"), ("z-local.pdf", "NUMERO_DUPLICADO"),
            ])
        finally:
            livro.close()

    def test_falha_de_cotacao_e_conteudo_sem_pendencia_inventada(self):
        escrever_pdf(self.pdfs / "br.pdf", PADRAO)
        escrever_pdf(self.pdfs / "eu.pdf", documento_estrangeiro(NIF_EUR, "EUR", "10"))
        escrever_pdf(self.pdfs / "data.pdf", PADRAO.replace("15/02/2030", "31/02/2030"))
        with self.assertLogs(self.logger, "ERROR") as logs:
            resultado = self.rodar({"BRL": Decimal(1), "USD": Decimal("5.25")})
        self.assertIs(resultado.situacao, Situacao.PARCIAL)
        self.assertTrue(any("eu.pdf: cotação" in linha for linha in logs.output))
        self.assertTrue(any("data.pdf: formato" in linha for linha in logs.output))
        livro = load_workbook(self.xlsx)
        try:
            self.assertEqual([a[0] for a in list(livro["faturas"].values)[1:]], ["br.pdf"])
            self.assertEqual(livro["pendencias"].max_row, 1)
        finally:
            livro.close()

    def test_falha_critica_remove_resultado_anterior(self):
        self.saida.mkdir(parents=True)
        self.xlsx.write_bytes(b"antigo")
        self.cadastro.unlink()
        with self.assertLogs(self.logger, "ERROR"):
            resultado = self.rodar(self.taxas)
        self.assertIs(resultado.situacao, Situacao.FALHA)
        self.assertFalse(self.xlsx.exists())

    def test_cli_e_menu(self):
        escrever_pdf(self.pdfs / "br.pdf", PADRAO)
        try:
            with (
                patch.object(main, "__file__", str(self.saida.parent / "main.py")),
                patch.object(main, "carregar_configuracao", return_value=self.config) as carregar,
                patch("modules.faturas.consultar_cotacoes", return_value=self.taxas),
                patch("builtins.input", side_effect=["5", "0"]),
                redirect_stdout(StringIO()), redirect_stderr(StringIO()),
            ):
                self.assertEqual(main.main(["faturas"]), 0)
                self.assertEqual(main.main([]), 0)
                self.assertEqual(carregar.call_count, 2)
            self.assertTrue(self.xlsx.is_file())
            self.assertFalse(self.xlsx.with_suffix(".xlsx.tmp").exists())
        finally:
            logger = logging.getLogger("robo")
            for handler in tuple(logger.handlers):
                logger.removeHandler(handler)
                handler.close()

    def test_cli_configuracao_invalida_remove_resultado_anterior(self):
        self.saida.mkdir(parents=True)
        self.xlsx.write_bytes(b"antigo")
        with (
            patch.object(main, "__file__", str(self.saida.parent / "main.py")),
            patch.object(main, "carregar_configuracao", side_effect=ErroConfiguracao("erro sintético")),
            redirect_stderr(StringIO()),
        ):
            self.assertEqual(main.main(["faturas"]), 2)
        self.assertFalse(self.xlsx.exists())

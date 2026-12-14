import contextlib
import csv
from datetime import date
from decimal import Decimal
from io import StringIO
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import Workbook

import main
from modules.lote import avaliar_pagamento, executar_lote
from modules.normalizacao import cnpj_valido, normalizar_data, normalizar_valor
from modules.tipos import Situacao


MARKETING = "12.345.678/0001-95"
OUTRO = "00.000.001/0001-36"
HEADER = "id_pagamento;cnpj_fornecedor;valor;vencimento\n"
CSV_HEADER = ["lote", "id_pagamento", "cnpj", "valor", "vencimento", "status"]


class TestRegras(unittest.TestCase):
    def test_formatos_monetarios(self):
        for entrada, esperado in (
            ("1.250,00", "1250.00"), (" R$ 12.500,00 ", "12500.00"),
            ("830.40", "830.40"), ("450,9", "450.9"), ("-10,50", "-10.50"),
            ("0", "0"),
        ):
            with self.subTest(entrada=entrada):
                self.assertEqual(normalizar_valor(entrada), Decimal(esperado))
        for invalido in ("", "NaN", "abc", "1,2,3", "3..0", "1e2"):
            with self.subTest(invalido=invalido), self.assertRaises(ValueError):
                normalizar_valor(invalido)

    def test_cnpj_com_e_sem_mascara_e_dv_errados(self):
        for valido in (MARKETING, "12345678000195", OUTRO):
            self.assertTrue(cnpj_valido(valido), valido)
        for invalido in ("12.345.678/0001-85", "12345678000194", "00000000000000", "A123", ""):
            self.assertFalse(cnpj_valido(invalido), invalido)

    def test_datas(self):
        self.assertEqual(normalizar_data(" 29/02/2028 "), date(2028, 2, 29))
        self.assertEqual(normalizar_data("2028-02-29"), date(2028, 2, 29))
        for entrada in ("29/02/2027", "2028-02-30", "", "2028/02/29", "2028-2-29"):
            with self.subTest(entrada=entrada), self.assertRaises(ValueError):
                normalizar_data(entrada)

    def test_limites_e_ordem_das_regras(self):
        categorias = {"12345678000195": "marketing"}
        for doc, valor, esperado in (
            (MARKETING, "4999.99", "APROVADO"), (MARKETING, "5000.00", "APROVADO"),
            (MARKETING, "5000.01", "AUDITORIA"), (OUTRO, "5000.01", "APROVADO"),
            (OUTRO, "9999.99", "APROVADO"), (OUTRO, "10000", "APROVADO"),
            (OUTRO, "10000.01", "AUDITORIA"), ("inválido", "20000", "REJEITADO_CADASTRO"),
            ("inválido", "", "ERRO_CRITICO"), (OUTRO, "-1", "ERRO_CRITICO"),
            (OUTRO, "0", "ERRO_CRITICO"),
        ):
            with self.subTest(doc=doc, valor=valor):
                status, _ = avaliar_pagamento(
                    {"cnpj_fornecedor": doc, "valor": valor}, categorias, Decimal(10000), Decimal(5000)
                )
                self.assertEqual(status, esperado)
        for doc, valor, alcada, marketing in (
            (OUTRO, "9999.99", 9000, 5000), (MARKETING, "4999.99", 10000, 4000),
        ):
            status, _ = avaliar_pagamento(
                {"cnpj_fornecedor": doc, "valor": valor}, categorias, Decimal(alcada), Decimal(marketing)
            )
            self.assertEqual(status, "AUDITORIA")


class TestProcessamento(unittest.TestCase):
    def setUp(self):
        temporario = TemporaryDirectory()
        self.addCleanup(temporario.cleanup)
        self.raiz = Path(temporario.name).resolve()
        self.entrada = self.raiz / "lotes"
        self.entrada.mkdir()
        self.saida = self.raiz / "robo" / "saida"
        self.cadastro = self.raiz / "fornecedores.xlsx"
        livro = Workbook()
        livro.active.title = "fornecedores"
        livro.active.append(["categoria", "documento", "email"])
        livro.active.append([" Marketing ", MARKETING, "pessoa@example.invalid"])
        livro.save(self.cadastro)
        livro.close()
        self.config = {
            "DIRETORIO_LOTES": self.entrada,
            "ARQUIVO_FORNECEDORES": self.cadastro,
            "LIMITE_ALCADA": 10000.0,
            "LIMITE_MARKETING": 5000.0,
        }
        self.logger = logging.getLogger("teste.lote")

    def escrever(self, numero, corpo=""):
        (self.entrada / f"lote_{numero:02}.csv").write_text(HEADER + corpo, encoding="utf-8")

    def ler_saida(self):
        with (self.saida / "lote_resultado.csv").open(encoding="utf-8", newline="") as f:
            return list(csv.reader(f))

    def test_csv_ordem_rejeicao_critico_e_proximo_lote(self):
        self.escrever(1, f" a ; {MARKETING} ; 5.000,00 ; 2028-02-29\n"
                        "b;invalido; R$ 12.500,00 ;01/03/2028\n"
                        f"c;{OUTRO};0;01/03/2028\n"
                        f"d;{OUTRO};10;01/03/2028\n")
        self.escrever(2, f"e;12345678000195;5000,01;01/03/2028\n")
        self.escrever(3)
        with self.assertLogs(self.logger, "INFO") as logs:
            resultado = executar_lote(self.config, self.saida, self.logger)
        self.assertIs(resultado.situacao, Situacao.CONCLUIDA)
        self.assertEqual(self.ler_saida(), [
            CSV_HEADER,
            ["lote_01", "a", MARKETING, "5000.00", "29/02/2028", "APROVADO"],
            ["lote_01", "b", "invalido", "R$ 12.500,00", "01/03/2028", "REJEITADO_CADASTRO"],
            ["lote_01", "c", "", "", "", "ERRO_CRITICO"],
            ["lote_01", "d", "", "", "", "NAO_PROCESSADO"],
            ["lote_02", "e", MARKETING, "5000.01", "01/03/2028", "AUDITORIA"],
        ])
        self.assertEqual(sum("Fim da tentativa" in linha for linha in logs.output), 3)
        self.assertEqual(sum(linha.startswith("WARNING:") for linha in logs.output), 2)
        self.assertNotIn("pessoa@example.invalid", "\n".join(logs.output))

    def test_linha_com_coluna_extra_preserva_vizinhas(self):
        self.escrever(1, f"x;{OUTRO};1;2032-02-29\ny;invalido;2;2032-02-29;extra\nz;{OUTRO};3;2032-02-29\n")
        self.escrever(2)
        self.escrever(3)
        with self.assertLogs(self.logger, "ERROR"):
            resultado = executar_lote(self.config, self.saida, self.logger)
        self.assertEqual(resultado.codigo, 1)
        self.assertEqual([r[1] for r in self.ler_saida()[1:]], ["x", "z"])

    def test_data_invalida_omite_so_a_linha_e_retorna_parcial(self):
        self.escrever(1, f"a;{OUTRO};1;2028-02-30\nb;{OUTRO};2;2028-02-29\n")
        self.escrever(2)
        self.escrever(3)
        with self.assertLogs(self.logger, "ERROR") as logs:
            resultado = executar_lote(self.config, self.saida, self.logger)
        self.assertIs(resultado.situacao, Situacao.PARCIAL)
        self.assertEqual(self.ler_saida()[1:], [["lote_01", "b", OUTRO, "2.00", "29/02/2028", "APROVADO"]])
        self.assertIn("vencimento inválido", logs.output[0])

    def test_arquivos_ausente_e_ilegivel_nao_impedem_proximo_lote(self):
        (self.entrada / "lote_02.csv").write_bytes(b"\xff")
        self.escrever(3, f"c;{OUTRO};2;2028-02-29\n")
        with self.assertLogs(self.logger, "INFO") as logs:
            resultado = executar_lote(self.config, self.saida, self.logger)
        self.assertIs(resultado.situacao, Situacao.PARCIAL)
        self.assertEqual(self.ler_saida()[1][0:2], ["lote_03", "c"])
        self.assertEqual(sum(linha.startswith("ERROR:") for linha in logs.output), 2)
        self.assertEqual(sum("Fim da tentativa" in linha for linha in logs.output), 3)

    def test_cadastro_ilegivel_falha_sem_csv(self):
        self.saida.mkdir(parents=True, exist_ok=True)
        (self.saida / "lote_resultado.csv").write_text("anterior", encoding="utf-8")
        self.cadastro.write_bytes(b"conteudo invalido")
        with self.assertLogs(self.logger, "ERROR"):
            resultado = executar_lote(self.config, self.saida, self.logger)
        self.assertIs(resultado.situacao, Situacao.FALHA)
        self.assertFalse((self.saida / "lote_resultado.csv").exists())

    def test_comando_real_e_menu_com_dados_sinteticos(self):
        self.escrever(1, f"a;{OUTRO};2;2028-02-29\n")
        self.escrever(2)
        self.escrever(3)
        arquivo_cli = self.saida.parent / "main.py"
        try:
            with (
                patch.object(main, "__file__", str(arquivo_cli)),
                patch.object(main, "carregar_configuracao", return_value=self.config) as carregar,
                patch("builtins.input", side_effect=["2", "0"]),
                contextlib.redirect_stdout(StringIO()),
                contextlib.redirect_stderr(StringIO()),
            ):
                self.assertEqual(main.main(["lote"]), 0)
                self.assertEqual(main.main([]), 0)
                self.assertEqual(carregar.call_count, 2)
                self.assertEqual(self.ler_saida()[1][1], "a")
        finally:
            logger = logging.getLogger("robo")
            for handler in tuple(logger.handlers):
                logger.removeHandler(handler)
                handler.close()

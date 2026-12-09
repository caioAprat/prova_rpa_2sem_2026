import contextlib
import csv
from io import StringIO
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

import main
from config.configuracao import ErroConfiguracao
from modules.catalogo import ErroCatalogo, coletar_catalogo, executar_catalogo, extrair_pagina
from modules.tipos import Situacao


BASE = "http://localhost:8000"
INICIAL = BASE + "/catalogo/"
ROBOTS = "User-agent: *\nDisallow: /catalogo/interno/\n"


def card(sku="B", preco="R$ 1.234,50", promo=""):
    desconto = f'<span class="preco--promocional">{promo}</span>' if promo else ""
    return (f'<article class="produto-card" data-sku="{sku}">'
            '<h3 class="produto-nome">  Item \n <b> de teste </b> </h3>'
            '<span class="fornecedor">Fornecedor \n Fictício</span>'
            f'<span class="preco--regular">{preco}</span>{desconto}</article>')


def pagina(cards, atual=1, total=1, href=None):
    link = f'<a class="proxima" href="{href}">Próxima</a>' if href is not None else ""
    return f'{cards}<span class="pagina-atual">Página {atual} de {total}</span>{link}'


def resposta(texto="", status=200, destino=None):
    return Mock(status_code=status, content=texto.encode("utf-8"),
                headers={"Location": destino} if destino else {})


def sessao(*respostas, robots=ROBOTS):
    mock = Mock()
    mock.get.side_effect = (resposta(robots), *respostas)
    return mock


class TestExtracao(unittest.TestCase):
    def test_preco_nome_e_fornecedor(self):
        html = pagina(card() + card("A", "9.00", "R$ 7,5"))
        linhas, proxima, _ = extrair_pagina(html.encode("utf-8"))
        self.assertIsNone(proxima)
        self.assertEqual(linhas, [
            ("B", "Item de teste", "Fornecedor Fictício", "1234.50", "nao"),
            ("A", "Item de teste", "Fornecedor Fictício", "7.50", "sim"),
        ])

    def test_pagina_incompleta_e_preco_invalido(self):
        for html, erro in (
            ("<h1>Outro conteúdo</h1>", "sem produtos"),
            (pagina(card().replace("Fornecedor", "").replace("Fictício", "")), "ausentes"),
            (pagina(card(preco="inválido")), "preço inválido"),
            (pagina(card(promo="inválido")), "preço inválido"),
            (pagina(card(preco="-0,01")), "negativo"),
            (pagina(card(), total=2), "Paginação incompleta"),
            (pagina(card(), total=2, href=""), "Paginação incompleta"),
            (card(), "Fim da paginação"),
        ):
            with self.subTest(erro=erro), self.assertRaisesRegex(ErroCatalogo, erro):
                extrair_pagina(html.encode("utf-8"))


class TestNavegacao(unittest.TestCase):
    def coletar(self, cliente):
        return coletar_catalogo(cliente, INICIAL, "Teste/1.0 (RA 0000)", 2.5)

    def test_multiplas_paginas_ordem_e_opcoes_http(self):
        cliente = sessao(
            resposta(pagina(card("Z"), total=2, href="p2.html")),
            resposta(pagina(card("B") + card("A"), atual=2, total=2)),
        )
        self.assertEqual([r[0] for r in self.coletar(cliente)], ["A", "B", "Z"])
        self.assertEqual([c.args[0] for c in cliente.get.call_args_list],
                         [BASE + "/robots.txt", INICIAL, INICIAL + "p2.html"])
        for chamada in cliente.get.call_args_list:
            self.assertEqual(chamada.kwargs, {
                "headers": {"User-Agent": "Teste/1.0 (RA 0000)"},
                "timeout": 2.5, "allow_redirects": False,
            })

    def test_proibicao_e_redirecionamento_sem_requisitar_destino(self):
        for redirecionamento, destino, erro in (
            (False, "interno/segredo", "proibido"),
            (True, "interno/segredo", "proibido"),
            (True, "%69nterno/segredo", "proibido"),
            (True, "https://example.invalid/catalogo", "externo"),
            (True, "http://localhost:8001/catalogo", "externo"),
        ):
            primeira = (resposta(status=302, destino=destino) if redirecionamento
                        else resposta(pagina(card(), total=2, href=destino)))
            cliente = sessao(primeira)
            with self.subTest(destino=destino), self.assertRaisesRegex(ErroCatalogo, erro):
                self.coletar(cliente)
            self.assertEqual(cliente.get.call_count, 2)

    def test_redirecionamento_permitido_na_mesma_origem(self):
        cliente = sessao(resposta(status=302, destino="nova.html"), resposta(pagina(card())))
        self.assertEqual(len(self.coletar(cliente)), 1)
        self.assertEqual(cliente.get.call_args.args[0], INICIAL + "nova.html")

    def test_crawl_delay_entre_requisicoes(self):
        cliente = sessao(
            resposta(pagina(card("Z"), total=2, href="p2.html")),
            resposta(pagina(card("A"), atual=2, total=2)),
            robots=ROBOTS + "Crawl-delay: 2\n",
        )
        with (patch("modules.catalogo.time.monotonic", return_value=10.0),
              patch("modules.catalogo.time.sleep") as dormir):
            self.coletar(cliente)
        self.assertEqual([c.args for c in dormir.call_args_list], [(2.0,), (2.0,)])

    def test_robots_invalido_ou_http_invalido(self):
        for cliente, erro, chamadas in (
            (sessao(robots="<html>Erro</html>"), "robots.txt inválido", 1),
            (sessao(robots=ROBOTS + "Crawl-delay: abc"), "diretiva", 1),
            (sessao(robots=""), "robots.txt inválido", 1),
            (sessao(robots=ROBOTS + "Disallow: /catalogo/*/privado"), "não suportado", 1),
            (sessao(resposta(status=503)), "HTTP 503", 2),
            (sessao(resposta(status=302)), "sem destino", 2),
        ):
            with self.subTest(erro=erro), self.assertRaisesRegex(ErroCatalogo, erro):
                self.coletar(cliente)
            self.assertEqual(cliente.get.call_count, chamadas)
        cliente = Mock()
        cliente.get.return_value = resposta(status=404)
        with self.assertRaisesRegex(ErroCatalogo, "robots.txt.*404"):
            self.coletar(cliente)
        self.assertEqual(cliente.get.call_count, 1)

    def test_salto_repeticao_e_total_mutavel(self):
        for atual, total, href in ((3, 3, None), (1, 3, "p3"), (2, 4, "p3")):
            with self.subTest(atual=atual, total=total):
                cliente = sessao(
                    resposta(pagina(card("A"), total=3, href="p2")),
                    resposta(pagina(card("B"), atual, total, href)),
                )
                with self.assertRaisesRegex(ErroCatalogo, "Sequência"):
                    self.coletar(cliente)
                self.assertEqual(cliente.get.call_count, 3)

    def test_sequencia_variavel_sem_posicao_fixa(self):
        for total in (1, 2, 4):
            with self.subTest(total=total):
                respostas = [
                    resposta(pagina(card(str(i)), i, total, f"p{i+1}" if i < total else None))
                    for i in range(1, total + 1)
                ]
                self.assertEqual(len(self.coletar(sessao(*respostas))), total)

    def test_ciclo_e_sku_repetido(self):
        for cliente, erro in (
            (sessao(resposta(pagina(card(), total=2, href="./#inicio"))), "Ciclo"),
            (sessao(resposta(pagina(card(), total=2, href="p2.html")),
                    resposta(pagina(card(), atual=2, total=2))), "SKU repetido"),
        ):
            with self.subTest(erro=erro), self.assertRaisesRegex(ErroCatalogo, erro):
                self.coletar(cliente)


class TestComandoCatalogo(unittest.TestCase):
    def setUp(self):
        pasta = TemporaryDirectory()
        self.addCleanup(pasta.cleanup)
        self.saida = Path(pasta.name) / "saida"
        self.csv = self.saida / "catalogo.csv"
        self.config = {"BOT_NAME": "Teste", "RA": "0000", "CATALOGO_URL": INICIAL,
                       "TIMEOUT_SEGUNDOS": 2.5}
        self.logger = logging.getLogger("teste.catalogo")

    def test_timeout_e_falha_http_descartam_saida_anterior(self):
        for falha, mensagem in (
            (requests.Timeout("sintético"), "Tempo limite"),
            (requests.ConnectionError("sintético"), "Falha de acesso"),
            (resposta(status=500), "HTTP 500"),
        ):
            with self.subTest(mensagem=mensagem):
                self.saida.mkdir(exist_ok=True)
                self.csv.write_text("antigo", encoding="utf-8")
                with (patch("modules.catalogo.requests.Session") as fabrica,
                      self.assertLogs(self.logger, "ERROR")):
                    fabrica.return_value.__enter__.return_value = sessao(falha)
                    resultado = executar_catalogo(self.config, self.saida, self.logger)
                self.assertIs(resultado.situacao, Situacao.FALHA)
                self.assertIn(mensagem, resultado.mensagem)
                self.assertFalse(self.csv.exists())

    def test_configuracao_invalida_invalida_csv_anterior(self):
        self.saida.mkdir()
        self.csv.write_text("antigo", encoding="utf-8")
        with (
            patch.object(main, "__file__", str(self.saida.parent / "main.py")),
            patch.object(main, "carregar_configuracao",
                         side_effect=ErroConfiguracao("RA ausente.")),
            contextlib.redirect_stderr(StringIO()),
        ):
            self.assertEqual(main.main(["catalogo"]), 2)
        self.assertFalse(self.csv.exists())

    def test_cli_e_menu_geram_csv_do_catalogo(self):
        try:
            with (
                patch.object(main, "__file__", str(self.saida.parent / "main.py")),
                patch.object(main, "carregar_configuracao", return_value=self.config) as carregar,
                patch("modules.catalogo.requests.Session") as fabrica,
                patch("builtins.input", side_effect=["4", "0"]),
                contextlib.redirect_stdout(StringIO()),
                contextlib.redirect_stderr(StringIO()),
            ):
                fabrica.return_value.__enter__.side_effect = [
                    sessao(resposta(pagina(card("B")))), sessao(resposta(pagina(card("A"))))
                ]
                self.assertEqual(main.main(["catalogo"]), 0)
                self.assertEqual(main.main([]), 0)
                self.assertEqual(carregar.call_count, 2)
            with self.csv.open(encoding="utf-8", newline="") as f:
                self.assertEqual(list(csv.reader(f)), [
                    ["sku", "nome", "fornecedor", "preco", "em_promocao"],
                    ["A", "Item de teste", "Fornecedor Fictício", "1234.50", "nao"],
                ])
            self.assertFalse(self.csv.with_suffix(".csv.tmp").exists())
        finally:
            logger = logging.getLogger("robo")
            for handler in tuple(logger.handlers):
                logger.removeHandler(handler)
                handler.close()

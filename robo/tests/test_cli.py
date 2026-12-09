import contextlib
import io
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import main
from config.configuracao import ErroConfiguracao
from modules.tipos import ResultadoEtapa, Situacao


class TestCli(unittest.TestCase):
    def chamar(self, argumentos, etapas=None):
        saida, erros = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(saida), contextlib.redirect_stderr(erros):
            codigo = main.main(argumentos, etapas=etapas)
        return codigo, saida.getvalue(), erros.getvalue()

    @patch("main.carregar_configuracao", return_value={"PORTAL_SENHA": "senha-sintetica", "MODO_PRODUCAO": False})
    def test_config(self, _):
        codigo, saida, erros = self.chamar(["config"])
        self.assertEqual((codigo, erros), (0, ""))
        self.assertIn("PORTAL_SENHA = **** (str)", saida)
        self.assertIn("MODO_PRODUCAO = False (bool)", saida)
        self.assertNotIn("senha-sintetica", saida)

    @patch("builtins.input", side_effect=["invalida", "0"])
    def test_menu(self, _):
        codigo, saida, erros = self.chamar([])
        self.assertEqual(codigo, 0)
        self.assertIn("0 - Sair", saida)
        for nome in ("config", "lote", "desktop", "catalogo", "faturas", "erp", "portal", "email", "tudo"):
            self.assertIn(" - " + nome, saida)
        self.assertIn("Opção inválida", erros)

    def test_argumento_invalido(self):
        codigo, _, erros = self.chamar(["inexistente"])
        self.assertEqual(codigo, 2)
        self.assertIn("inexistente", erros)
        self.assertNotIn("Traceback", erros)

    def test_comandos_indisponiveis(self):
        for nome in ("desktop", "erp", "portal", "email", "tudo"):
            with self.subTest(nome=nome):
                codigo, saida, erros = self.chamar([nome])
                self.assertEqual((codigo, saida), (1, ""))
                self.assertIn(nome, erros)

    def test_ordem_e_codigo_de_tudo(self):
        ordem = ("lote", "catalogo", "faturas", "erp", "portal", "email")
        realizadas = []

        def executar(nome):
            realizadas.append(nome)
            situacao = Situacao.PARCIAL if nome == "lote" else Situacao.CONCLUIDA
            return ResultadoEtapa(situacao, "resultado sintético")

        etapas = {nome: (lambda nome=nome: executar(nome)) for nome in (*ordem, "desktop")}
        self.assertEqual(self.chamar(["tudo"], etapas)[0], 1)
        self.assertEqual(realizadas, list(ordem))

    def test_tudo_indisponivel_nao_inicia_execucao_parcial(self):
        def indevido():
            self.fail("tudo chamou etapa mesmo sem despacho completo")

        self.assertEqual(self.chamar(["tudo"], {"lote": indevido})[0], 1)

    def test_excecao_na_etapa_nao_expoe_mensagem(self):
        def falhar():
            raise RuntimeError("detalhe sintético reservado")

        codigo, _, erros = self.chamar(["lote"], {"lote": falhar})
        self.assertEqual(codigo, 1)
        self.assertIn("Falha inesperada", erros)
        self.assertNotIn("detalhe sintético reservado", erros)
        self.assertNotIn("Traceback", erros)

    @patch("main.carregar_configuracao", side_effect=ErroConfiguracao("Configuração inválida: MAX_RETRIES."))
    def test_erro_controlado_de_configuracao(self, _):
        codigo, _, erros = self.chamar(["config"])
        self.assertEqual(codigo, 2)
        self.assertIn("MAX_RETRIES", erros)

    @patch("builtins.input", side_effect=KeyboardInterrupt)
    def test_interrupcao(self, _):
        self.assertEqual(self.chamar([])[0], 130)

    def test_importacao_sem_efeitos(self):
        robo = Path(main.__file__).resolve().parent
        with TemporaryDirectory() as pasta:
            processo = subprocess.run(
                [sys.executable, "-B", "-c",
                 f"import sys, logging; sys.path.insert(0, {str(robo)!r}); "
                 "import main, modules.logs; "
                 "assert not logging.getLogger('robo').handlers; "
                 "assert not {'selenium', 'pyautogui', 'requests'} & sys.modules.keys()"],
                cwd=pasta, capture_output=True, text=True, timeout=10, check=True,
            )
            self.assertEqual((processo.stdout, processo.stderr), ("", ""))
            self.assertEqual(list(Path(pasta).iterdir()), [])


    def test_resultado_de_etapa_mascara_email_e_bearer(self):
        def executar():
            return ResultadoEtapa(Situacao.PARCIAL, "pessoa@example.invalid Bearer token-sintetico")

        codigo, _, erros = self.chamar(["lote"], {"lote": executar})
        self.assertEqual(codigo, 1)
        self.assertNotIn("pessoa@example.invalid", erros)
        self.assertNotIn("token-sintetico", erros)

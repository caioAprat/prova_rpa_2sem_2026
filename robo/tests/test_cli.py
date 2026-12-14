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

    def test_tudo_trata_dependencia_ausente_sem_traceback(self):
        for modulo in ("modules.estado", "modules.email_resumo"):
            with self.subTest(modulo=modulo), TemporaryDirectory() as d, \
                    patch("main.__file__", str(Path(d) / "main.py")), patch.dict(sys.modules, {modulo: None}):
                codigo, _, erros = self.chamar(["tudo"])
                self.assertEqual(codigo, 1)
                self.assertIn("dependência", erros)
                self.assertNotIn("Traceback", erros)

    def test_tudo_distingue_saidas_anteriores_apos_falha_de_configuracao(self):
        with TemporaryDirectory() as d, patch("main.__file__", str(Path(d) / "main.py")):
            robo = Path(d)
            saida = robo / "saida"
            saida.mkdir()
            arquivo = saida / "relatorio_faturas.xlsx"
            arquivo.write_bytes(b"resultado anterior")
            etapas = dict.fromkeys(main.ORDEM_TUDO, lambda: ResultadoEtapa(Situacao.CONCLUIDA, "teste"))
            with patch("main.carregar_configuracao", side_effect=ErroConfiguracao("Configuração inválida.")):
                codigo, _, erros = self.chamar(["tudo"])
            self.assertEqual(codigo, 2)
            self.assertIn("saídas", erros)
            self.assertEqual(arquivo.read_bytes(), b"resultado anterior")
            aviso = io.StringIO()
            with contextlib.redirect_stderr(aviso), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main.executar_comando("email", etapas), 0)
            self.assertIn("anteriores", aviso.getvalue())
            cfg = {"MODO_PRODUCAO": False, "SMTP_HOST": "localhost", "ERP_API_URL": "http://localhost/erp",
                   "PORTAL_URL": "http://localhost/portal/login.html"}
            with patch("main.carregar_configuracao", return_value=cfg), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main.executar_comando("tudo", etapas), 0)
            aviso = io.StringIO()
            with contextlib.redirect_stderr(aviso), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main.executar_comando("email", etapas), 0)
            self.assertNotIn("anteriores", aviso.getvalue())

    def test_email_importa_sem_selenium_e_preserva_cabecalhos(self):
        processo = subprocess.run(
            [sys.executable, "-B", "-c", "import sys; sys.modules['selenium'] = None; "
             "from modules.email_resumo import APROVACOES, PENDENCIAS; "
             "assert APROVACOES == ('numero', 'centro_custo', 'status', 'protocolo'); "
             "assert PENDENCIAS == ('numero', 'fornecedor', 'cnpj', 'categoria', 'valor', 'vencimento'); "
             "assert 'modules.portal' not in sys.modules"],
            cwd=Path(main.__file__).resolve().parent, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(processo.returncode, 0, processo.stderr)

    def test_config_sem_dotenv_tem_diagnostico_controlado(self):
        processo = subprocess.run(
            [sys.executable, "-B", "-c", "import sys; sys.modules['dotenv']=None; "
             "import main; raise SystemExit(main.main(['config']))"],
            cwd=Path(main.__file__).resolve().parent, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(processo.returncode, 2)
        self.assertIn("python-dotenv", processo.stderr)
        self.assertNotIn("Traceback", processo.stderr)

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
        for nome in ("email", "tudo"):
            with self.subTest(nome=nome):
                codigo, saida, erros = self.chamar([nome], {})
                self.assertEqual((codigo, saida), (1, ""))
                self.assertIn(nome, erros)

    def test_ordem_e_codigo_de_tudo(self):
        ordem = ("lote", "catalogo", "faturas", "erp", "portal", "email")
        realizadas = []

        def executar(nome):
            realizadas.append(nome)
            return ResultadoEtapa(Situacao.CONCLUIDA, "resultado sintético")

        etapas = {nome: (lambda nome=nome: executar(nome)) for nome in (*ordem, "desktop")}
        self.assertEqual(self.chamar(["tudo"], etapas)[0], 0)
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


    def test_bloqueia_consumidores_e_continua_independentes(self):
        for falha, bloqueadas in (("faturas", {"erp", "email"}), ("catalogo", {"email"}), ("lote", {"email"})):
            with self.subTest(falha=falha):
                chamadas = []
                def executar(nome):
                    chamadas.append(nome)
                    return ResultadoEtapa(Situacao.PARCIAL if nome == falha else Situacao.CONCLUIDA, "teste")
                etapas = {n: (lambda n=n: executar(n)) for n in main.ORDEM_TUDO}
                codigo, _, stderr = self.chamar(["tudo"], etapas)
                self.assertEqual(codigo, 1)
                self.assertEqual(chamadas, [n for n in main.ORDEM_TUDO if n not in bloqueadas])
                for nome in bloqueadas:
                    self.assertIn(f"{nome}: ignorado", stderr)

    def test_limpeza_valida_antes_de_excluir_e_usa_trava(self):
        from modules.estado import bloquear_execucao
        from threading import Thread
        with TemporaryDirectory() as d:
            robo = Path(d)
            estado = robo / "estado" / "estado.json"
            estado.parent.mkdir()
            estado.write_text("sentinela", encoding="utf-8")
            cfg = {"MODO_PRODUCAO": False, "SMTP_HOST": "localhost",
                   "PORTAL_URL": "http://localhost/portal/login.html", "DIRETORIO_LOTES": robo,
                   "DIRETORIO_FATURAS": robo, "ARQUIVO_FORNECEDORES": robo / "ausente"}
            chamadas = []
            def executar():
                with bloquear_execucao(estado):
                    self.assertFalse(estado.exists())
                    chamadas.append(True)
                    return ResultadoEtapa(Situacao.CONCLUIDA, "teste")
            etapas = dict.fromkeys(main.ORDEM_TUDO, executar)
            with patch("main.__file__", str(robo / "main.py")), patch("main.carregar_configuracao", return_value=cfg):
                self.assertEqual(self.chamar(["tudo", "--limpar-estado"], etapas)[0], 2)
                self.assertEqual(estado.read_text(encoding="utf-8"), "sentinela")
                cfg["ARQUIVO_FORNECEDORES"] = estado
                codigos = []
                with bloquear_execucao(estado):
                    thread = Thread(target=lambda: codigos.append(self.chamar(["tudo", "--limpar-estado"], etapas)[0]))
                    thread.start()
                    thread.join(timeout=3)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(codigos, [2])
                    self.assertTrue(estado.exists())
                self.assertEqual(self.chamar(["tudo", "--limpar-estado"], etapas)[0], 0)
            self.assertEqual(len(chamadas), 6)

    def test_faturas_falha_remove_csv_erp_antigo(self):
        with TemporaryDirectory() as d:
            robo = Path(d)
            arq = robo / "saida" / "lancamentos_erp.csv"
            arq.parent.mkdir()
            arq.write_text("antigo", encoding="utf-8")
            etapas = dict.fromkeys(main.ORDEM_TUDO, lambda: ResultadoEtapa(Situacao.CONCLUIDA, "teste"))
            etapas["faturas"] = lambda: ResultadoEtapa(Situacao.FALHA, "teste")
            with patch("main.__file__", str(robo / "main.py")), patch("main.carregar_configuracao", return_value={
                "MODO_PRODUCAO": False, "SMTP_HOST": "localhost",
                "PORTAL_URL": "http://localhost/portal/login.html", "ERP_API_URL": "http://localhost/erp",
            }):
                saida = io.StringIO()
                with contextlib.redirect_stdout(saida), contextlib.redirect_stderr(saida):
                    self.assertEqual(main.executar_comando("tudo", etapas), 1)
            self.assertFalse(arq.exists())

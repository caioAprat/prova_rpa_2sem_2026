import contextlib
import io
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from modules.logs import configurar_logging


class TestLogs(unittest.TestCase):
    def setUp(self):
        temporario = TemporaryDirectory()
        self.addCleanup(temporario.cleanup)
        self.arquivo = Path(temporario.name) / "logs" / "robo.log"
        self.addCleanup(self.fechar_handlers)

    @staticmethod
    def fechar_handlers():
        logger = logging.getLogger("robo")
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()

    def test_saida_formato_e_rotacao(self):
        self.assertFalse(self.arquivo.exists())
        console = io.StringIO()
        with contextlib.redirect_stderr(console):
            logger = configurar_logging(self.arquivo)
            logger.getChild("lote").info("leitura concluída")
        texto = self.arquivo.read_text(encoding="utf-8")
        self.assertRegex(texto, r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")
        self.assertIn("INFO [MainThread] robo.lote: leitura concluída", texto)
        self.assertEqual(console.getvalue().strip(), texto.strip())
        rotativo = next(h for h in logger.handlers if isinstance(h, RotatingFileHandler))
        self.assertEqual((rotativo.maxBytes, rotativo.backupCount), (1024 * 1024, 3))

    def test_reconfiguracao_e_mascaramento(self):
        console = io.StringIO()
        with contextlib.redirect_stderr(console):
            configurar_logging(self.arquivo)
            logger = configurar_logging(self.arquivo, segredos=["senha-sintetica"])
            logger.warning("contato %s, senha %s, Authorization: Bearer %s",
                           "fake@example.invalid", "senha-sintetica", "token-ficticio")
        self.assertEqual(len(logger.handlers), 2)
        for texto in (console.getvalue(), self.arquivo.read_text(encoding="utf-8")):
            self.assertEqual(texto.count("WARNING"), 1)
            self.assertIn("Bearer ****", texto)
            for valor in ("fake@example.invalid", "senha-sintetica", "token-ficticio"):
                self.assertNotIn(valor, texto)


    def test_rotacao_efetiva_e_mascara_de_excecao(self):
        console = io.StringIO()
        with contextlib.redirect_stderr(console):
            logger = configurar_logging(self.arquivo, segredos=["valor-sintetico"])
            rotativo = next(h for h in logger.handlers if isinstance(h, RotatingFileHandler))
            rotativo.maxBytes = 512
            try:
                raise ValueError("valor-sintetico")
            except ValueError:
                logger.exception("Falha ao processar %s", "valor-sintetico")
            self.assertNotIn("valor-sintetico", self.arquivo.read_text(encoding="utf-8"))
            self.assertNotIn("valor-sintetico", console.getvalue())
            for i in range(30):
                logger.info("%d %s", i, "x" * 200)
        self.assertEqual(
            {p.name for p in self.arquivo.parent.iterdir()},
            {"robo.log", "robo.log.1", "robo.log.2", "robo.log.3"},
        )
        self.assertIn("29 ", self.arquivo.read_text(encoding="utf-8"))

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from config.configuracao import ErroConfiguracao, carregar_configuracao, linhas_configuracao


class TestConfiguracao(unittest.TestCase):
    def setUp(self):
        temporario = TemporaryDirectory()
        self.addCleanup(temporario.cleanup)
        self.raiz = Path(temporario.name).resolve()
        (self.raiz / "robo").mkdir()

    def carregar(self, ambiente=None, comando="config"):
        return carregar_configuracao(comando, ambiente=ambiente or {}, raiz=self.raiz)

    def test_padroes_e_caminhos(self):
        config = self.carregar()
        self.assertEqual(config["BOT_NAME"], "ContaFacilBot")
        self.assertEqual(config["MAX_RETRIES"], 3)
        self.assertEqual(config["TIMEOUT_SEGUNDOS"], 10.0)
        self.assertEqual(config["LIMITE_ALCADA"], 10000.0)
        self.assertEqual(config["LIMITE_MARKETING"], 5000.0)
        self.assertEqual(config["PYAUTOGUI_PAUSE"], 0.25)
        self.assertEqual(config["DIRETORIO_LOTES"], self.raiz / "dados" / "lotes")
        self.assertEqual(config["ARQUIVO_FORNECEDORES"], self.raiz / "dados" / "fornecedores.xlsx")
        self.assertIs(config["MODO_PRODUCAO"], False)

    def test_precedencia_e_conversoes(self):
        (self.raiz / "robo" / ".env").write_text(
            "BOT_NAME=DoArquivo\nMAX_RETRIES=4\nTIMEOUT_SEGUNDOS=2.5\nMODO_PRODUCAO=false\n",
            encoding="utf-8",
        )
        config = self.carregar({"BOT_NAME": "DoAmbiente", "DIRETORIO_LOTES": "alternativo/lotes"})
        self.assertEqual(config["BOT_NAME"], "DoAmbiente")
        self.assertIs(type(config["MAX_RETRIES"]), int)
        self.assertEqual(config["MAX_RETRIES"], 4)
        self.assertIs(type(config["TIMEOUT_SEGUNDOS"]), float)
        self.assertEqual(config["TIMEOUT_SEGUNDOS"], 2.5)
        self.assertIs(config["MODO_PRODUCAO"], False)
        self.assertIs(self.carregar({"MODO_PRODUCAO": "true"})["MODO_PRODUCAO"], True)
        self.assertEqual(config["DIRETORIO_LOTES"], self.raiz / "alternativo" / "lotes")

    def test_invalida_indica_campo_sem_valor(self):
        casos = (
            ("MAX_RETRIES", "invalido"), ("MAX_RETRIES", "0"),
            ("MODO_PRODUCAO", "talvez"), ("TIMEOUT_SEGUNDOS", "0"),
            ("TIMEOUT_SEGUNDOS", "nan"), ("LIMITE_ALCADA", "-1"),
            ("LIMITE_MARKETING", "inf"), ("SMTP_PORTA", "65536"),
            ("SMTP_PORTA", "0"), ("PORTAL_URL", "ftp://exemplo.invalid"),
        )
        for nome, valor in casos:
            with self.subTest(nome=nome):
                with self.assertRaises(ErroConfiguracao) as erro:
                    self.carregar({nome: valor})
                self.assertEqual(str(erro.exception), f"Configuração inválida: {nome}.")

    def test_credenciais_mascaradas_com_tipo(self):
        config = self.carregar({"PORTAL_SENHA": "valor-ficticio", "ERP_TOKEN": "token-ficticio"})
        saida = "\n".join(linhas_configuracao(config))
        self.assertIn("PORTAL_SENHA = **** (str)", saida)
        self.assertIn("ERP_TOKEN = **** (str)", saida)
        self.assertIn("LIMITE_ALCADA = 10000.0 (float)", saida)
        self.assertNotIn("valor-ficticio", saida)
        self.assertNotIn("token-ficticio", saida)

    def test_obrigatoriedade_por_comando(self):
        self.carregar(comando="lote")
        self.carregar({"ERP_TOKEN": "token-ficticio"}, "erp")
        self.carregar({"RA": "0000"}, "catalogo")
        for comando, campo in (
            ("erp", "ERP_TOKEN"), ("catalogo", "RA"), ("portal", "PORTAL_SENHA"),
            ("email", "EMAIL_REMETENTE"),
        ):
            with self.subTest(comando=comando):
                with self.assertRaisesRegex(ErroConfiguracao, campo):
                    self.carregar(comando=comando)

    def test_smtp_exige_par_de_credenciais(self):
        ambiente = {
            "EMAIL_REMETENTE": "origem@example.invalid",
            "EMAIL_DESTINATARIO": "destino@example.invalid",
            "SMTP_USUARIO": "ficticio",
        }
        with self.assertRaisesRegex(ErroConfiguracao, "SMTP_SENHA"):
            self.carregar(ambiente, "email")


    def test_env_malformado_nao_cai_no_padrao(self):
        (self.raiz / "robo" / ".env").write_text('MAX_RETRIES="texto incompleto\n', encoding="utf-8")
        with self.assertRaisesRegex(ErroConfiguracao, "Sintaxe inválida.*linha 1") as erro:
            self.carregar()
        self.assertNotIn("texto incompleto", str(erro.exception))

    def test_env_ilegivel_ou_valor_invalido(self):
        caminho = self.raiz / "robo" / ".env"
        caminho.write_bytes(b"\xff")
        with self.assertRaisesRegex(ErroConfiguracao, "Não foi possível ler"):
            self.carregar()
        caminho.write_text("MAX_RETRIES=inválido\n", encoding="utf-8")
        with self.assertRaisesRegex(ErroConfiguracao, "Configuração inválida: MAX_RETRIES"):
            self.carregar()

    def test_comando_ignora_opcoes_irrelevantes_mas_config_diagnostica(self):
        ambiente = {"SMTP_PORTA": "ruim", "PORTAL_URL": "ruim"}
        self.assertEqual(self.carregar(ambiente, "lote")["LIMITE_ALCADA"], 10000.0)
        with self.assertRaisesRegex(ErroConfiguracao, "PORTAL_URL"):
            self.carregar(ambiente)
        with self.assertRaisesRegex(ErroConfiguracao, "SMTP_PORTA"):
            self.carregar({"SMTP_PORTA": "ruim"}, "tudo")
        with self.assertRaisesRegex(ErroConfiguracao, "TIMEOUT_SEGUNDOS"):
            self.carregar({"TIMEOUT_SEGUNDOS": "0"}, "lote")

    def test_url_preservada_em_uso_e_sanitizada_na_exibicao(self):
        url = "https://example.invalid/login?token=sintetico#outro"
        config = self.carregar({"PORTAL_URL": url})
        self.assertEqual(config["PORTAL_URL"], url)
        linha = next(l for l in linhas_configuracao(config) if l.startswith("PORTAL_URL"))
        self.assertNotIn("sintetico", linha)
        self.assertNotIn("outro", linha)
        self.assertIn("https://example.invalid/login", linha)

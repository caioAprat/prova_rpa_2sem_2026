import contextlib
import io
import logging
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import main
from modules.desktop import (
    COLUNAS, ErroDesktop, MARCADOR_CLIPBOARD, Pagamento, TITULO_ERRO,
    _capturar, _preencher, _salvar, executar_desktop, ler_pagamentos, localizar,
)
from modules.tipos import ResultadoEtapa, Situacao


TITULO = "ERP Legado - Contas a Pagar"
ITEM = Pagamento("PG-8421", "00.000.001/0001-36", "1234,56", "07/02/2031")


class FailSafeException(Exception):
    pass


class PyperclipException(Exception):
    pass


def janela(titulo=TITULO):
    return Mock(title=titulo, left=100, top=100, width=490, height=335, isMinimized=False)


class TestEntrada(unittest.TestCase):
    def test_filtro_ordem_e_formatos(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "lote.csv"
            p.write_text(",".join(COLUNAS) + "\n"
                         "a,PG-8421,00000001000136,1234.56,2031-02-07,APROVADO\n"
                         "a,IGNORAR,,,,AUDITORIA\n"
                         "a,IGNORAR,,,,REJEITADO_CADASTRO\n"
                         "a,IGNORAR,,,,ERRO_CRITICO\n"
                         "a,IGNORAR,,,,NAO_PROCESSADO\n"
                         "b,PG-0001,00.000.001/0001-36,1.2,01/01/2031,APROVADO\n",
                         encoding="utf-8")
            self.assertEqual(ler_pagamentos(p), [
                ITEM, Pagamento("PG-0001", ITEM.cnpj, "1,20", "01/01/2031")])

    def test_ausente_e_invalido(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "lote.csv"
            with self.assertRaises(FileNotFoundError):
                ler_pagamentos(p)
            for conteudo in (
                "lote,status\n",
                ",".join(COLUNAS) + "\na,PG-0001,campo\n",
                *(",".join(COLUNAS) + "\na," + linha + ",APROVADO\n" for linha in (
                    "PG-NOVO,00000001000136,12,2031-02-07",
                    "PG-0001,CNPJ,12,2031-02-07",
                    "PG-0001,00000001000136,-12,2031-02-07",
                    "PG-0001,00000001000136,1.001,2031-02-07",
                    "PG-0001,00000001000136,12,2031-02-30",
                )),
            ):
                with self.subTest(conteudo=conteudo), self.assertRaises(ErroDesktop):
                    p.write_text(conteudo, encoding="utf-8")
                    ler_pagamentos(p)


class TestInterface(unittest.TestCase):
    def setUp(self):
        self.janela = janela()
        self.gui = Mock(onScreen=Mock(return_value=True), FailSafeException=FailSafeException)
        self.gui.getActiveWindow.return_value = self.janela
        self.gui.getWindowsWithTitle.return_value = [self.janela]
        self.clipboard = Mock(PyperclipException=PyperclipException)

    def test_janela_ausente_ambigua_e_falha_de_ativacao(self):
        for janelas in ([], [self.janela, janela()]):
            self.gui.getWindowsWithTitle.return_value = janelas
            with self.assertRaisesRegex(ErroDesktop, "ausente ou ambígua"):
                localizar(self.gui, TITULO)
        self.gui.getWindowsWithTitle.return_value = [self.janela]
        self.gui.getActiveWindow.return_value = janela("Outro aplicativo")
        self.janela.activate.side_effect = OSError
        with self.assertRaisesRegex(ErroDesktop, "ativar"):
            localizar(self.gui, TITULO)
        self.gui.write.assert_not_called()

    def test_ativa_e_confirma_janela_exata(self):
        self.gui.getWindowsWithTitle.return_value = [janela(TITULO + " outro"), self.janela]
        self.gui.getActiveWindow.side_effect = [None, self.janela]
        self.assertIs(localizar(self.gui, TITULO), self.janela)
        self.janela.activate.assert_called_once()

    def test_perda_de_foco_antes_de_digitar_e_salvar(self):
        self.gui.getActiveWindow.return_value = janela("Outro aplicativo")
        with self.assertRaises(ErroDesktop):
            _preencher(self.gui, self.janela, self.clipboard, ITEM)
        with self.assertRaises(ErroDesktop):
            _salvar(self.gui, self.janela, self.clipboard, ITEM)
        self.gui.click.assert_not_called()
        self.gui.write.assert_not_called()
        self.gui.press.assert_not_called()

    def test_failsafe_interrompe_antes_de_escrever(self):
        self.gui.failSafeCheck.side_effect = FailSafeException
        with self.assertRaises(FailSafeException):
            _preencher(self.gui, self.janela, self.clipboard, ITEM)
        self.gui.write.assert_not_called()

    def test_escreve_e_confere_quatro_campos_com_tab(self):
        campos = (ITEM.id_pagamento, ITEM.cnpj, ITEM.valor, ITEM.vencimento)
        self.clipboard.paste.side_effect = campos
        _preencher(self.gui, self.janela, self.clipboard, ITEM)
        self.assertEqual([x.args[0] for x in self.gui.write.call_args_list], list(campos))
        self.assertEqual([x.args for x in self.gui.press.call_args_list], [("tab",)] * 3)
        self.gui.click.assert_called_once()

    def test_campo_divergente_impede_postergacao_do_erro_ate_salvar(self):
        self.clipboard.paste.return_value = "texto errado"
        with self.assertRaisesRegex(ErroDesktop, "não corresponde"):
            _preencher(self.gui, self.janela, self.clipboard, ITEM)
        self.gui.write.assert_called_once()
        self.gui.press.assert_not_called()

    def test_confirmacao_por_limpeza_apos_enter(self):
        self.clipboard.paste.return_value = MARCADOR_CLIPBOARD
        self.assertTrue(_salvar(self.gui, self.janela, self.clipboard, ITEM))
        self.assertEqual([x.args[0] for x in self.gui.press.call_args_list],
                         ["enter", "tab", "tab", "tab"])
        self.assertEqual(self.clipboard.paste.call_count, 4)

    def test_formulario_nao_limpo_nao_confirma(self):
        self.clipboard.paste.return_value = ITEM.id_pagamento
        with self.assertRaisesRegex(ErroDesktop, "não foi limpo"):
            _salvar(self.gui, self.janela, self.clipboard, ITEM)

    def test_duplicidade_confirmada_versus_modal_desconhecido(self):
        for texto, dup in ((f"[Content]\nPagamento {ITEM.id_pagamento} ja lancado\n", True),
                          ("[Content]\nVencimento invalido\n", False),
                          ("Pagamento PG-9000 ja lancado", False)):
            with self.subTest(texto=texto):
                self.gui.press.reset_mock()
                modal = janela(TITULO_ERRO)
                modal.left = 700
                self.gui.getWindowsWithTitle.side_effect = [[], [modal]]
                self.gui.getActiveWindow.side_effect = [self.janela, self.janela, modal, modal, modal, self.janela]
                self.clipboard.paste.return_value = texto
                if dup:
                    self.assertFalse(_salvar(self.gui, self.janela, self.clipboard, ITEM))
                    self.assertEqual([x.args for x in self.gui.press.call_args_list], [("enter",), ("enter",)])
                else:
                    with self.assertRaisesRegex(ErroDesktop, "sem confirmação de duplicidade"):
                        _salvar(self.gui, self.janela, self.clipboard, ITEM)
                    self.gui.press.assert_called_once_with("enter")

    def test_modal_preexistente_impede_enviar_enter(self):
        self.gui.getWindowsWithTitle.return_value = [janela(TITULO_ERRO)]
        with self.assertRaisesRegex(ErroDesktop, "antes do salvamento"):
            _salvar(self.gui, self.janela, self.clipboard, ITEM)
        self.gui.press.assert_not_called()

    def test_captura_usa_so_atalho_da_janela_ativa(self):
        destino = Path("imagem.png")
        with patch("modules.desktop.subprocess.run", return_value=Mock(stdout="A"*43+"=\n")) as run:
            self.assertEqual(_capturar(self.gui, self.janela, self.clipboard, destino), "A"*43+"=")
        self.gui.hotkey.assert_called_once_with("alt", "printscreen")
        self.assertEqual(run.call_args.kwargs["env"]["RPA_CAPTURA"], "imagem.png")


class TestComando(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.raiz = Path(temp.name)
        self.saida = self.raiz / "saida"
        self.saida.mkdir()
        self.csv = self.saida / "lote_resultado.csv"
        self.config = {"MODO_PRODUCAO": False, "PYAUTOGUI_PAUSE": 0.25, "ERP_DESKTOP_TITULO": TITULO}
        self.logger = logging.getLogger("teste.desktop")
        self.gui = Mock(FailSafeException=FailSafeException)
        self.clip = Mock(PyperclipException=PyperclipException)
        self.clip.paste.return_value = "clipboard anterior"

    def escrever(self, qtd):
        linhas = [",".join(COLUNAS)]
        linhas.extend(f"a,PG-{i:04d},{ITEM.cnpj},1.00,07/02/2031,APROVADO" for i in range(qtd))
        self.csv.write_text("\n".join(linhas) + "\n", encoding="utf-8")

    def test_csv_ausente_retorna_falha_sem_iniciar_interface(self):
        with self.assertLogs(self.logger, "ERROR"):
            resultado = executar_desktop(self.config, self.saida, self.logger)
        self.assertIs(resultado.situacao, Situacao.FALHA)

    def test_janela_ausente_deixa_todos_os_itens_nao_processados(self):
        self.escrever(2)
        self.gui.getWindowsWithTitle.return_value = []
        with (
            patch.dict(sys.modules, {"pyautogui": self.gui, "pyperclip": self.clip}),
            self.assertLogs(self.logger, "ERROR"),
        ):
            resultado = executar_desktop(self.config, self.saida, self.logger)
        self.assertEqual(resultado.codigo, 1)
        self.assertIn("2 não processado(s)", resultado.mensagem)
        self.gui.write.assert_not_called()

    def test_invalida_capturas_antigas_sem_janela_sem_itens_ou_csv(self):
        for modo in ("sem_janela", "sem_itens", "sem_csv"):
            with self.subTest(modo=modo):
                pasta = self.saida / "evidencias"
                pasta.mkdir(exist_ok=True)
                for n in ("desktop_antes.png", "desktop_depois.png"):
                    (pasta / n).write_bytes(b"antiga")
                self.escrever(0 if modo == "sem_itens" else 1)
                if modo == "sem_csv":
                    self.csv.unlink()
                self.gui.getWindowsWithTitle.return_value = []
                with patch.dict(sys.modules, {"pyautogui": self.gui, "pyperclip": self.clip}):
                    resposta = executar_desktop(self.config, self.saida, self.logger)
                self.assertEqual(resposta.codigo, 0 if modo == "sem_itens" else 1)
                self.assertEqual(list(pasta.iterdir()), [])
                self.gui.write.assert_not_called()

    def test_capturas_antes_depois_pausa_failsafe_e_contagens(self):
        self.escrever(2)
        evento = []
        def capturar(g, j, c, dest):
            evento.append("captura")
            dest.write_bytes(str(len(evento)).encode())
            return str(len(evento))
        with (
            patch.dict(sys.modules, {"pyautogui": self.gui, "pyperclip": self.clip}),
            patch("modules.desktop.localizar", return_value=janela()),
            patch("modules.desktop._preencher", side_effect=lambda g, j, c, i: evento.append(i.id_pagamento)),
            patch("modules.desktop._salvar", side_effect=[True, False]),
            patch("modules.desktop._capturar", side_effect=capturar),
        ):
            resultado = executar_desktop(self.config, self.saida, self.logger)
        self.assertIs(resultado.situacao, Situacao.CONCLUIDA)
        self.assertTrue(self.gui.FAILSAFE)
        self.assertEqual(self.gui.PAUSE, .25)
        self.assertIn("2 elegível(is); 1 confirmado(s); 1 duplicidade(s); 0 falha(s)", resultado.mensagem)
        self.assertEqual(evento, ["captura", "PG-0000", "captura", "PG-0001", "captura"])
        self.assertEqual((self.saida / "evidencias/desktop_antes.png").read_bytes(), b"1")
        self.assertEqual((self.saida / "evidencias/desktop_depois.png").read_bytes(), b"5")
        self.clip.copy.assert_called_with("clipboard anterior")

    def test_barra_inalterada_interrompe_sem_contar_sucesso(self):
        self.escrever(2)
        def capturar(g, j, c, dest):
            dest.write_bytes(b"mesma")
            return "mesmo estado"
        with (
            patch.dict(sys.modules, {"pyautogui": self.gui, "pyperclip": self.clip}),
            patch("modules.desktop.localizar", return_value=janela()),
            patch("modules.desktop._preencher") as preencher,
            patch("modules.desktop._salvar", return_value=True),
            patch("modules.desktop._capturar", side_effect=capturar),
            self.assertLogs(self.logger, "ERROR"),
        ):
            resultado = executar_desktop(self.config, self.saida, self.logger)
        preencher.assert_called_once()
        self.assertEqual(resultado.codigo, 1)
        self.assertIn("0 confirmado(s)", resultado.mensagem)
        self.assertIn("1 não processado(s)", resultado.mensagem)

    def test_cli_e_menu(self):
        try:
            with (
                patch.object(main, "__file__", str(self.raiz / "main.py")),
                patch.object(main, "carregar_configuracao", return_value=self.config) as carregar,
                patch("builtins.input", side_effect=["3", "0"]),
                patch("modules.desktop.executar_desktop",
                      return_value=ResultadoEtapa(Situacao.CONCLUIDA, "sintético")) as rodar,
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main.main(["desktop"]), 0)
                self.assertEqual(main.main([]), 0)
            self.assertEqual(carregar.call_count, 2)
            self.assertEqual(rodar.call_count, 2)
        finally:
            logger = logging.getLogger("robo")
            for handler in tuple(logger.handlers):
                logger.removeHandler(handler)
                handler.close()

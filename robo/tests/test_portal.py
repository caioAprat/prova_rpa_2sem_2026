import contextlib
import csv
from decimal import Decimal
from hashlib import sha256
from io import StringIO
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException, TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

import main
from config.configuracao import ErroConfiguracao
from modules.estado import EstadoExecucao
from modules.portal import (CENTROS, ErroPortal, Pendencia, aprovar, coletar_pendencias,
                            executar_portal, login, processar_aprovacoes)
from modules.tipos import Situacao


URL = "http://127.0.0.1:8000/portal/login.html"
ESCOPO = "http://127.0.0.1:8000/portal/"


def pendencia(numero="FT-2", valor="100", categoria="Tecnologia"):
    return Pendencia(numero, "Fornecedor de teste", "00.000.001/0001-36", categoria,
                     Decimal(valor), "10/04/2031", f"{ESCOPO}aprovar.html?numero={numero}")


def elemento(texto=""):
    e = Mock(text=texto)
    e.is_displayed.return_value = True
    e.is_enabled.return_value = True
    return e


class TestSelenium(unittest.TestCase):
    def test_login_valido_e_invalido_com_resposta_assincrona(self):
        for valido in (True, False):
            with self.subTest(valido=valido):
                d = Mock()
                user, senha, botao = elemento(), elemento(), elemento()
                eventos = {"poll": 0}

                def localizar(metodo, seletor):
                    if seletor == "#usuario":
                        return user
                    if seletor == "#senha":
                        return senha
                    if seletor == "#entrar":
                        return botao
                    if seletor == "#conteudo":
                        eventos["poll"] += 1
                        if valido and eventos["poll"] >= 2:
                            return elemento()
                        raise NoSuchElementException()
                    if seletor == "#mensagem":
                        return elemento("Usuario ou senha invalidos." if eventos["poll"] >= 2 else "Validando...")
                    raise NoSuchElementException()

                d.find_element.side_effect = localizar
                espera = WebDriverWait(d, .3, poll_frequency=.005)
                if valido:
                    login(d, espera, URL, "usuario-teste", "senha-teste")
                else:
                    with self.assertRaisesRegex(ErroPortal, "recusado"):
                        login(d, espera, URL, "usuario-teste", "senha-teste")
                self.assertGreaterEqual(eventos["poll"], 2)
                user.send_keys.assert_called_once_with("usuario-teste")
                senha.send_keys.assert_called_once_with("senha-teste")
                botao.click.assert_called_once()

    def test_pagina_assincrona_e_ordem_da_extracao(self):
        d = Mock()
        d.find_elements.return_value = []
        corpos = [elemento(), elemento()]
        dados = [("FT-9", "  Firma   A ", "00000001000136", "Marketing", "R$ 1.500,5", "2031-04-10"),
                 ("FT-1", "Firma B", "00.000.001/0001-36", "Limpeza", "20,0", "11/04/2031")]
        for corpo, registro in zip(corpos, dados):
            linha = Mock()
            colunas = dict(zip(("numero", "fornecedor", "cnpj", "categoria", "valor", "vencimento"), registro))
            link = elemento()
            link.get_attribute.return_value = pendencia(registro[0]).link
            linha.find_element.side_effect = lambda m, s, cs=colunas, l=link: l if s == "a.aprovar" else elemento(cs[s[3:]])
            corpo.find_elements.return_value = [linha]
        pagina = {"pos": 0, "poll": 0}
        botao = elemento()
        botao.click.side_effect = lambda: pagina.update(pos=1)
        def stale():
            pagina["poll"] += 1
            if pagina["pos"] and pagina["poll"] >= 2:
                raise StaleElementReferenceException()
            return True
        corpos[0].is_enabled.side_effect = stale

        def localizar(metodo, seletor):
            if seletor == "#info-pagina":
                return elemento(f"Pagina {pagina['pos']+1} de 2")
            if seletor == "#conteudo":
                return elemento()
            if seletor == "#tabela-faturas tbody":
                return corpos[pagina["pos"]]
            if (metodo, seletor) == (By.XPATH, "//button[@id='proxima']"):
                return botao
            raise NoSuchElementException()

        d.find_element.side_effect = localizar
        itens = coletar_pendencias(d, WebDriverWait(d, .3, poll_frequency=.005))
        self.assertEqual([i.linha() for i in itens], [
            ("FT-9", "Firma A", "00.000.001/0001-36", "Marketing", "1500.50", "10/04/2031"),
            ("FT-1", "Firma B", "00.000.001/0001-36", "Limpeza", "20.00", "11/04/2031"),
        ])
        self.assertGreaterEqual(pagina["poll"], 2)
        botao.click.assert_called_once()

    def test_ausencia_de_driver_nao_tenta_download_automatico(self):
        from modules.portal import abrir_navegador
        with (
            TemporaryDirectory() as pasta,
            patch.dict("modules.portal.environ", {}, clear=True),
            patch("modules.portal.which", return_value=None),
            patch("modules.portal.Path.home", return_value=Path(pasta)),
            patch("modules.portal.webdriver.Chrome") as chrome,
            patch("modules.portal.webdriver.Edge") as edge,
        ):
            with self.assertRaisesRegex(ErroPortal, "WebDriver local ausente"):
                abrir_navegador()
        chrome.assert_not_called()
        edge.assert_not_called()

    def test_sessao_expirada(self):
        d = Mock()
        d.find_elements.return_value = [elemento()]
        with self.assertRaisesRegex(ErroPortal, "Sessão expirada"):
            coletar_pendencias(d, WebDriverWait(d, .1))

    def test_select_iframe_confirmacao_protocolo_e_restauracao_da_aba(self):
        d = Mock(current_window_handle="principal", window_handles=["principal"])
        d.find_elements.return_value = []
        frame, campo, botao, link, seletor = [elemento() for _ in range(5)]
        evento = []
        d.switch_to.alert.accept.side_effect = lambda: evento.append("alerta aceito")
        link.click.side_effect = lambda: setattr(d, "window_handles", ["principal", "comprovante"])
        mapa = {"#numero": elemento("FT-2"), "#centro-custo": seletor,
                "#frame-observacao": frame, "#observacao": campo, "//button[@id='aprovar']": botao,
                "#link-comprovante": link, "#protocolo": elemento("PRT-LIDO"),
                "#comp-numero": elemento("FT-2"), "#comp-centro-custo": elemento("CC-100")}

        def localizar(metodo, seletor):
            if seletor not in mapa:
                raise NoSuchElementException()
            return mapa[seletor]

        d.find_element.side_effect = localizar
        with patch("modules.portal.Select") as selecionar:
            aprovar(d, WebDriverWait(d, .3), URL, pendencia(), "CC-100", "000000",
                    lambda: evento.append("intenção"), lambda p: evento.append(p))
        selecionar.assert_called_once_with(seletor)
        selecionar.return_value.select_by_value.assert_called_once_with("CC-100")
        d.switch_to.frame.assert_called_once_with(frame)
        d.switch_to.default_content.assert_called_once()
        campo.send_keys.assert_called_once_with("Aprovado pelo robo - RA 000000")
        botao.click.assert_called_once()
        link.click.assert_called_once()
        self.assertEqual(evento, ["intenção", "alerta aceito", "PRT-LIDO"])
        d.close.assert_called_once()
        self.assertEqual(d.switch_to.window.call_args.args, ("principal",))

    def test_comprovante_com_numero_divergente_nao_confirma_e_fecha_aba(self):
        d = Mock(current_window_handle="principal", window_handles=["principal"])
        d.find_elements.return_value = []
        link = elemento()
        link.click.side_effect = lambda: setattr(d, "window_handles", ["principal", "comprovante"])
        mapa = {"#numero": elemento("FT-2"), "#link-comprovante": link, "#protocolo": elemento("PRT-LIDO"),
                "#comp-numero": elemento("FT-OUTRA")}

        def localizar(metodo, seletor):
            if seletor == "#erro-aprovacao":
                raise NoSuchElementException()
            return mapa.get(seletor, elemento())

        d.find_element.side_effect = localizar
        confirmar = Mock()
        with patch("modules.portal.Select"), self.assertRaisesRegex(ErroPortal, "Comprovante divergente"):
            aprovar(d, WebDriverWait(d, .3), URL, pendencia(), "CC-100", "000000", Mock(), confirmar)
        confirmar.assert_not_called()
        d.close.assert_called_once()
        self.assertEqual(d.switch_to.window.call_args.args, ("principal",))


class TestPortal(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.raiz = Path(temp.name).resolve()
        self.saida = self.raiz / "saida"
        self.arquivo_estado = self.raiz / "estado" / "estado.json"
        self.estado = EstadoExecucao(self.arquivo_estado, ESCOPO, "portal")
        self.logger = logging.getLogger("teste.portal")
        self.config = {"PORTAL_URL": URL, "MODO_PRODUCAO": False, "TIMEOUT_SEGUNDOS": .1,
                       "PORTAL_USUARIO": "usuario-teste", "PORTAL_SENHA": "senha-teste",
                       "RA": "000000", "LIMITE_ALCADA": 10000}

    @staticmethod
    def aprovar_simulado(item, centro, iniciar, confirmar):
        iniciar()
        confirmar("PRT-" + item.numero)

    def test_cinco_centros_limites_e_aumento_sem_travar_revisao(self):
        itens = [pendencia(str(i), "5000.00", c) for i, c in enumerate(CENTROS)]
        itens += [pendencia("um-centavo", "5000.01"), pendencia("teto", "10000"), pendencia("acima", "10000.01")]
        with self.assertLogs(self.logger, "WARNING") as logs:
            novo = pendencia("novo", "12000")
            # A primeira aprovação segue a alçada menor. O teto fixo vale com a alçada maior.
            r, falhas = processar_aprovacoes(itens, self.estado, Decimal("5000"), self.aprovar_simulado, self.logger)
            r2, falhas2 = processar_aprovacoes(itens + [novo], self.estado, Decimal("15000"),
                                              self.aprovar_simulado, self.logger)
        self.assertEqual(falhas + falhas2, 0)
        self.assertEqual([x[1] for x in r[:5]], ["CC-100", "CC-200", "CC-300", "CC-400", "CC-500"])
        self.assertEqual([x[2] for x in r[5:]], ["AGUARDANDO_HUMANO"] * 3)
        self.assertEqual([x[2] for x in r2[5:]], ["APROVADA", "APROVADA", "AGUARDANDO_HUMANO", "AGUARDANDO_HUMANO"])
        self.assertTrue(any("teto fixo" in x for x in logs.output))

    def test_falha_individual_continuidade_estado_incerto_e_categoria_desconhecida(self):
        itens = [pendencia("incerta"), pendencia("sem-centro", categoria="Nova"), pendencia("boa")]

        def executar(item, centro, iniciar, confirmar):
            iniciar()
            if item.numero == "incerta":
                raise TimeoutException()
            confirmar("PRT-BOA")

        with self.assertLogs(self.logger, "ERROR"):
            linhas, falhas = processar_aprovacoes(itens, self.estado, Decimal(1000), executar, self.logger)
            recarregado = EstadoExecucao(self.arquivo_estado, ESCOPO, "portal")
            nunca = Mock(side_effect=AssertionError("reenvio indevido"))
            linhas2, falhas2 = processar_aprovacoes(itens[:1], recarregado, Decimal(1000), nunca, self.logger)
        self.assertEqual(linhas, [("boa", "CC-100", "APROVADA", "PRT-BOA")])
        self.assertEqual(linhas2, linhas)
        self.assertEqual((falhas, falhas2), (2, 1))
        self.assertEqual(recarregado.consultar("incerta")["fase"], "incerto")
        nunca.assert_not_called()

    def test_interrupcao_apos_intencao_e_reabertura(self):
        item = pendencia()
        def interromper(item, centro, iniciar, confirmar):
            iniciar()
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            processar_aprovacoes([item], self.estado, Decimal(1000), interromper, self.logger)
        estado = EstadoExecucao(self.arquivo_estado, ESCOPO, "portal")
        executar = Mock()
        with self.assertLogs(self.logger, "ERROR"):
            self.assertEqual(processar_aprovacoes([item], estado, Decimal(1000), executar, self.logger), ([], 1))
        executar.assert_not_called()
        self.assertEqual(estado.consultar(item.numero)["fase"], "enviando")

    def test_operacoes_incertas_ausentes_exigem_conciliacao(self):
        for numero, fase in (("FT-10", "enviando"), ("FT-11", "incerto"), ("FT-12", "concluido")):
            item = pendencia(numero)
            self.estado.guardar_aprovacao(numero, item.impressao("CC-100"), fase, "CC-100",
                                          "PRT-LIDO" if fase == "concluido" else "")
        executar = Mock()
        with self.assertLogs(self.logger, "ERROR") as logs:
            linhas, falhas = processar_aprovacoes([], self.estado, Decimal(10000), executar, self.logger)
        self.assertEqual(linhas, [("FT-12", "CC-100", "APROVADA", "PRT-LIDO")])
        self.assertEqual(falhas, 2)
        self.assertTrue(all("conciliação necessária" in linha for linha in logs.output))
        executar.assert_not_called()

    def test_migracao_preserva_confirmacoes_erp_e_portal_na_mesma_gravacao(self):
        escopo_erp = "http://127.0.0.1/api/erp"
        escopo = sha256(escopo_erp.encode()).hexdigest()
        item = {"fase": "concluido", "impressao": "a"*64, "id_erp": "ERP-JA"}
        erp = {escopo: {"NF-2031-0001": item}}
        self.arquivo_estado.parent.mkdir()
        self.arquivo_estado.write_text(json.dumps({"versao": 1, "erp": erp}), encoding="utf-8")
        portal = EstadoExecucao(self.arquivo_estado, ESCOPO, "portal")
        processar_aprovacoes([pendencia()], portal, Decimal(500), self.aprovar_simulado, self.logger)
        armazenado = json.loads(self.arquivo_estado.read_text(encoding="utf-8"))
        self.assertEqual(armazenado["versao"], 3)
        self.assertEqual(armazenado["erp"], erp)
        self.assertEqual(EstadoExecucao(self.arquivo_estado, escopo_erp).consultar("NF-2031-0001"), item)

    def test_cli_menu_segunda_execucao_csv_e_driver_quit(self):
        a, b = pendencia("FT-8"), pendencia("FT-9", "10000.01")
        driver1, driver2 = Mock(), Mock()
        try:
            with (
                patch.object(main, "__file__", str(self.raiz / "main.py")),
                patch.object(main, "carregar_configuracao", return_value=self.config),
                patch("builtins.input", side_effect=["7", "0"]),
                patch("modules.portal.abrir_navegador", side_effect=[driver1, driver2]),
                patch("modules.portal.login"), patch("modules.portal._sessao_expirada", return_value=False),
                patch("modules.portal.coletar_pendencias", side_effect=[[a, b], [a, b]]),
                patch("modules.portal.aprovar", side_effect=lambda d, w, u, i, c, ra, ini, conf:
                      self.aprovar_simulado(i, c, ini, conf)) as interacao,
                contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()),
            ):
                self.assertEqual(main.main(["portal"]), 0)
                primeira = (self.saida / "portal_aprovacoes.csv").read_bytes()
                self.assertEqual(main.main([]), 0)
                self.assertEqual((self.saida / "portal_aprovacoes.csv").read_bytes(), primeira)
            interacao.assert_called_once()
            for driver in (driver1, driver2):
                driver.quit.assert_called_once()
            for nome, linhas in (
                ("portal_pendencias.csv", [("numero", "fornecedor", "cnpj", "categoria", "valor", "vencimento"),
                                          a.linha(), b.linha()]),
                ("portal_aprovacoes.csv", [("numero", "centro_custo", "status", "protocolo"),
                                          ("FT-8", "CC-100", "APROVADA", "PRT-FT-8"),
                                          ("FT-9", "", "AGUARDANDO_HUMANO", "")]),
            ):
                with (self.saida / nome).open(encoding="utf-8", newline="") as f:
                    self.assertEqual(list(map(tuple, csv.reader(f))), linhas)
        finally:
            logger = logging.getLogger("robo")
            for handler in tuple(logger.handlers):
                logger.removeHandler(handler)
                handler.close()

    def test_falha_de_login_fecha_driver_e_remove_saidas_antigas(self):
        self.saida.mkdir()
        for n in ("portal_pendencias.csv", "portal_aprovacoes.csv"):
            (self.saida / n).write_text("antigo", encoding="utf-8")
        driver = Mock()
        with (
            patch("modules.portal.abrir_navegador", return_value=driver),
            patch("modules.portal.login", side_effect=ErroPortal("Login recusado.")),
            self.assertLogs(self.logger, "ERROR"),
        ):
            self.assertIs(executar_portal(self.config, self.saida, self.arquivo_estado, self.logger).situacao,
                          Situacao.FALHA)
        driver.quit.assert_called_once()
        self.assertEqual(list(self.saida.iterdir()), [])

    def test_cli_configuracao_invalida_remove_saidas(self):
        self.saida.mkdir()
        for n in ("portal_pendencias.csv", "portal_aprovacoes.csv"):
            (self.saida / n).write_text("antigo", encoding="utf-8")
        with (
            patch.object(main, "__file__", str(self.raiz / "main.py")),
            patch.object(main, "carregar_configuracao", side_effect=ErroConfiguracao("invalida")),
            contextlib.redirect_stderr(StringIO()),
        ):
            self.assertEqual(main.main(["portal"]), 2)
        self.assertEqual(list(self.saida.iterdir()), [])

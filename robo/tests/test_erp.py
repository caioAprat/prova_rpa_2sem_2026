import contextlib
import csv
from decimal import Decimal
import io
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread, enumerate as threads
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook
import requests

import main
from config.configuracao import ErroConfiguracao
from modules.erp import Fatura, executar_erp, lancar, ler_faturas, processar_fila
from modules.estado import ErroEstado, EstadoExecucao, bloquear_execucao
from modules.tipos import Situacao


URL = "http://localhost:8000/api/erp/lancamentos"
F = Fatura("NF-2030-0001", "001234567", "01/02/2030", Decimal("20.50"))
G = Fatura("NF-2030-0002", "001234568", "02/02/2030", Decimal("30.10"))


def resp(status, id_erp=None, espera=None):
    return Mock(status_code=status, headers={"Retry-After": espera} if espera else {},
                json=Mock(return_value={"id_erp": id_erp} if id_erp else {}))


def excel(caminho, linhas, colunas=("numero", "documento", "vencimento", "valor_brl")):
    livro = Workbook()
    livro.active.title = "faturas"
    livro.active.append(colunas)
    for linha in linhas:
        livro.active.append(linha)
    livro.save(caminho)
    livro.close()


class TestERP(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raiz = Path(tmp.name).resolve()
        self.saida = self.raiz / "saida"
        self.saida.mkdir()
        self.planilha = self.saida / "relatorio_faturas.xlsx"
        self.arquivo_estado = self.raiz / "estado" / "estado.json"
        self.estado = EstadoExecucao(self.arquivo_estado, URL)
        self.logger = logging.getLogger("teste.erp")
        self.logger.addHandler(logging.NullHandler())
        self.addCleanup(self.logger.handlers.clear)
        self.config = {"ERP_API_URL": URL, "ERP_TOKEN": "token-sintetico",
                       "TIMEOUT_SEGUNDOS": 0.2, "MAX_RETRIES": 3}

    def chamar(self, sessao, fatura=F, tentativas=3, evento=None, estado=None):
        return lancar(fatura, sessao, estado or self.estado, URL, "token-sintetico",
                      0.2, tentativas, evento or Event(), self.logger)

    def test_excel_validacao_das_colunas_e_campos(self):
        excel(self.planilha, [list(F.payload().values()),
                              ["NF-2030-0002", "001234567", "31/02/2030", 1],
                              ["NF-2030-0003", "001234567", "01/02/2030", "1.00"],
                              ["NF-2030-0004", "12345678", "01/02/2030", 1],
                              ["NF-2030-0005", "001234567", "01/02/2030", 1.001],
                              ["NF-2030-0006", "001234567", "01/02/2030", None]])
        self.assertEqual(ler_faturas(self.planilha), [(F.numero, F)] + [
            (f"NF-2030-000{i}", None) for i in range(2, 7)
        ])
        excel(self.planilha, [], ("numero", "documento", "vencimento"))
        with self.assertRaises(ValueError):
            ler_faturas(self.planilha)

    def test_payload_autenticacao_confirmacao_imediata_e_segunda_execucao(self):
        sessao = Mock()

        def confirmar(*args, **kwargs):
            estado_no_disco = EstadoExecucao(self.arquivo_estado, URL)
            self.assertEqual(estado_no_disco.consultar(F.numero)["fase"], "enviando")
            return resp(201, "ERP-SINTETICO")

        sessao.post.side_effect = confirmar
        self.assertEqual(self.chamar(sessao), (F.numero, "LANCADO", "ERP-SINTETICO", 1))
        sessao.post.assert_called_once_with(
            URL, json={"numero": F.numero, "documento": "001234567",
                       "vencimento": "01/02/2030", "valor_brl": 20.50},
            timeout=0.2, headers={"Authorization": "Bearer token-sintetico"}, allow_redirects=False,
        )
        reaberto = EstadoExecucao(self.arquivo_estado, URL)
        self.assertEqual(self.chamar(sessao, estado=reaberto), (F.numero, "JA_LANCADO", "ERP-SINTETICO", 0))
        self.assertEqual(sessao.post.call_count, 1)

    def test_409_sem_inventar_id_e_400_401_definitivos(self):
        for status in (400, 401, 409):
            with self.subTest(status=status):
                sessao = Mock()
                sessao.post.return_value = resp(status)
                esperado = "JA_LANCADO" if status == 409 else "FALHA"
                self.assertEqual(self.chamar(sessao), (F.numero, esperado, "", 1))
                self.assertEqual(sessao.post.call_count, 1)

    def test_backoff_retry_after_e_limite_total(self):
        sessao, evento = Mock(), Mock()
        evento.is_set.return_value = evento.wait.return_value = False
        sessao.post.side_effect = [resp(503), resp(503, espera="3"), resp(201, "ERP-A")]
        self.assertEqual(self.chamar(sessao, evento=evento), (F.numero, "LANCADO", "ERP-A", 3))
        self.assertEqual([c.args[0] for c in evento.wait.call_args_list], [1.0, 3.0])
        evento.reset_mock()
        sessao.post.side_effect = [resp(503)]
        self.assertEqual(self.chamar(sessao, G, tentativas=1, evento=evento), (G.numero, "FALHA", "", 1))
        evento.wait.assert_not_called()

    def test_recusa_conhecida_connect_timeout_e_resposta_perdida(self):
        sessao, evento = Mock(), Mock()
        evento.is_set.return_value = evento.wait.return_value = False
        sessao.post.side_effect = [requests.ConnectTimeout(),
                                   requests.ConnectionError(ConnectionRefusedError()),
                                   resp(201, "ERP-A")]
        self.assertEqual(self.chamar(sessao, evento=evento)[-1], 3)
        self.assertEqual([c.args[0] for c in evento.wait.call_args_list], [1.0, 2.0])
        sessao.reset_mock()
        sessao.post.side_effect = requests.ReadTimeout
        self.assertEqual(self.chamar(sessao, G), (G.numero, "FALHA", "", 1))
        self.assertEqual(self.chamar(sessao, G), (G.numero, "FALHA", "", 0))
        sessao.post.assert_called_once()
        self.assertEqual(self.estado.consultar(G.numero)["fase"], "incerto")

    def test_retoma_intencao_inacabada_sem_reenvio_e_detecta_divergencia(self):
        self.estado.guardar(F.numero, F.impressao(), "enviando")
        self.estado.guardar(G.numero, G.impressao(), "concluido", "ERP-G")
        novo = EstadoExecucao(self.arquivo_estado, URL)
        sessao = Mock()
        g_alterada = Fatura(G.numero, G.documento, G.vencimento, Decimal("999"))
        self.assertEqual(self.chamar(sessao, estado=novo), (F.numero, "FALHA", "", 0))
        self.assertEqual(self.chamar(sessao, g_alterada, estado=novo), (G.numero, "FALHA", "", 0))
        sessao.post.assert_not_called()

    def test_worker_preserva_tentativa_quando_a_resposta_falha_inesperadamente(self):
        with patch("modules.erp.requests.Session") as fabrica:
            sessao = fabrica.return_value.__enter__.return_value
            retorno = resp(201, "ERP-TESTE")
            retorno.json.side_effect = RuntimeError("falha após o POST")
            sessao.post.return_value = retorno
            resultado = processar_fila([(F.numero, F)], self.estado, self.config, self.logger)
            self.assertEqual(resultado, [(F.numero, "FALHA", "", 1)])
            self.assertEqual(self.estado.consultar(F.numero)["fase"], "incerto")
            self.assertEqual(processar_fila([(F.numero, F)], self.estado, self.config, self.logger),
                             [(F.numero, "FALHA", "", 0)])
            sessao.post.assert_called_once()

    def test_estado_ausente_corrompido_e_sem_reenvio(self):
        self.assertFalse(self.arquivo_estado.exists())
        self.arquivo_estado.parent.mkdir()
        self.arquivo_estado.write_text("{", encoding="utf-8")
        with (patch("modules.erp.requests.Session") as fabrica,
              self.assertLogs(self.logger, "ERROR")):
            resultado = executar_erp(self.config, self.saida, self.arquivo_estado, self.logger)
        self.assertIs(resultado.situacao, Situacao.FALHA)
        fabrica.assert_not_called()
        self.assertEqual(self.arquivo_estado.read_text(), "{")

    def test_estado_lock_exclusivo(self):
        bloqueada = []
        def tentar():
            try:
                with bloquear_execucao(self.arquivo_estado):
                    bloqueada.append(False)
            except ErroEstado:
                bloqueada.append(True)
        with bloquear_execucao(self.arquivo_estado):
            # Tudo e seus módulos chamam a mesma trava na thread orquestradora.
            with bloquear_execucao(self.arquivo_estado):
                thread = Thread(target=tentar)
                thread.start()
                thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(bloqueada, [True])
        with bloquear_execucao(self.arquivo_estado):
            pass

    def test_estado_gravacoes_concorrentes(self):
        barreira = Barrier(5, timeout=3)

        def gravar(indice):
            barreira.wait()
            self.estado.guardar(str(indice), F.impressao(), "concluido")

        workers = [Thread(target=gravar, args=(i,)) for i in range(5)]
        for t in workers:
            t.start()
        for t in workers:
            t.join(timeout=5)
            self.assertFalse(t.is_alive())
        outro = EstadoExecucao(self.arquivo_estado, URL)
        self.assertEqual([outro.consultar(str(i))["fase"] for i in range(5)], ["concluido"]*5)
        self.assertFalse(list(self.arquivo_estado.parent.glob("*.tmp")))

    def test_workers_em_paralelo_ordenacao_duplicata_e_falha_individual(self):
        barreira = Barrier(2, timeout=2)
        def postar(url, json, **kwargs):
            barreira.wait()
            return resp(201, "ERP-F") if json["numero"] == F.numero else resp(400)
        with patch("modules.erp.requests.Session") as fabrica:
            sessao = fabrica.return_value.__enter__.return_value
            sessao.post.side_effect = postar
            resultados = processar_fila([(G.numero, G), (F.numero, F), (F.numero, F)],
                                        self.estado, self.config, self.logger)
        self.assertEqual(resultados, [(G.numero, "FALHA", "", 1),
                                      (F.numero, "LANCADO", "ERP-F", 1),
                                      (F.numero, "JA_LANCADO", "ERP-F", 0)])
        self.assertEqual(sessao.post.call_count, 2)
        self.assertFalse(any(t.name.startswith("erp-worker-") for t in threads()))

    def test_falha_na_abertura_de_sessao_nao_bloqueia_fila(self):
        with patch("modules.erp.requests.Session") as fabrica:
            sessao = fabrica.return_value.__enter__.return_value
            sessao.post.return_value = resp(201, "ERP-G")
            fabrica.side_effect = [OSError("indisponível"), fabrica.return_value]
            resultado = processar_fila([(F.numero, F), (G.numero, G)],
                                       self.estado, self.config, self.logger)
        self.assertEqual(sorted(linha[1] for linha in resultado), ["FALHA", "LANCADO"])
        self.assertFalse(any(t.name.startswith("erp-worker-") for t in threads()))

    def test_duplicatas_conflitantes_e_invalidas_bloqueiam_grupo(self):
        outra = Fatura(F.numero, F.documento, F.vencimento, Decimal("900"))
        for fatura in (outra, None):
            with self.subTest(fatura=fatura), patch("modules.erp.requests.Session") as fabrica:
                sessao = fabrica.return_value.__enter__.return_value
                resultado = processar_fila([(F.numero, F), (F.numero, fatura)],
                                           self.estado, self.config, self.logger)
                self.assertEqual(resultado, [(F.numero, "FALHA", "", 0)] * 2)
                sessao.post.assert_not_called()

    def test_cli_e_menu_garantem_csv_e_estado(self):
        excel(self.planilha, [list(F.payload().values())])
        try:
            with (
                patch.object(main, "__file__", str(self.raiz / "main.py")),
                patch.object(main, "carregar_configuracao", return_value=self.config),
                patch("builtins.input", side_effect=["6", "0"]),
                patch("modules.erp.requests.Session") as fabrica,
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
            ):
                sessao = fabrica.return_value.__enter__.return_value
                sessao.post.return_value = resp(201, "ERP-CLI")
                self.assertEqual(main.main(["erp"]), 0)
                self.assertEqual(main.main([]), 0)
                sessao.post.assert_called_once()
            with (self.saida / "lancamentos_erp.csv").open(encoding="utf-8", newline="") as arquivo:
                self.assertEqual(list(csv.reader(arquivo)), [
                    ["numero", "status", "id_erp", "tentativas"],
                    [F.numero, "JA_LANCADO", "ERP-CLI", "0"],
                ])
        finally:
            logger = logging.getLogger("robo")
            for handler in tuple(logger.handlers):
                logger.removeHandler(handler)
                handler.close()

    def test_csv_antigo_lote_e_erp_e_limpeza_indisponivel(self):
        self.arquivo_estado.parent.mkdir()
        self.arquivo_estado.write_text("sentinela", encoding="utf-8")
        with patch.object(main, "__file__", str(self.raiz / "main.py")), contextlib.redirect_stderr(io.StringIO()):
            for comando, nome in (("lote", "lote_resultado.csv"), ("erp", "lancamentos_erp.csv")):
                with patch.object(main, "carregar_configuracao", side_effect=ErroConfiguracao("inválida")):
                    saida = self.saida / nome
                    saida.write_text("antigo", encoding="utf-8")
                    self.assertEqual(main.main([comando]), 2)
                    self.assertFalse(saida.exists())
            self.assertEqual(main.main(["tudo", "--limpar-estado"], etapas={}), 1)
        self.assertEqual(self.arquivo_estado.read_text(), "sentinela")

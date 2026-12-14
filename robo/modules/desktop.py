"""Operação do ERP legado com teclado e mouse do PyAutoGUI."""

from __future__ import annotations

from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pygetwindow import Win32Window

from collections.abc import Mapping
import csv
from dataclasses import dataclass
from decimal import DecimalException
from logging import Logger
import os
from pathlib import Path
import re
import subprocess

from config.configuracao import TIPO_CONFIG
from modules.normalizacao import digitos_cnpj, formatar_cnpj, normalizar_data, normalizar_valor
from modules.tipos import ResultadoEtapa, Situacao


TITULO_ERRO = "ERP Legado - Erro"
COLUNAS = ("lote", "id_pagamento", "cnpj", "valor", "vencimento", "status")
MARCADOR_CLIPBOARD = "[sem texto copiado pelo ERP]"


class ErroDesktop(ValueError):
    """Pré-condição inválida ou resultado que precisa de conciliação."""


@dataclass(frozen=True)
class Pagamento:
    id_pagamento: str
    cnpj: str
    valor: str
    vencimento: str


def ler_pagamentos(caminho: Path) -> list[Pagamento]:
    with caminho.open(encoding="utf-8-sig", newline="") as arquivo:
        leitor = csv.DictReader(arquivo, strict=True)
        if tuple(leitor.fieldnames or ()) != COLUNAS:
            raise ErroDesktop("Cabeçalho inválido no CSV de lotes.")
        pagamentos = []
        for item in leitor:
            if None in item or any(v is None for v in item.values()):
                raise ErroDesktop(f"Linha {leitor.line_num}: quantidade de campos inválida.")
            if item["status"] != "APROVADO":
                continue
            pg, doc = item["id_pagamento"].strip(), digitos_cnpj(item["cnpj"])
            try:
                valor = normalizar_valor(item["valor"])
                vencimento = normalizar_data(item["vencimento"])
                if not re.fullmatch(r"PG-[0-9]{4}", pg) or not doc or valor <= 0 or valor != round(valor, 2):
                    raise ValueError
            except (ValueError, DecimalException):
                raise ErroDesktop(f"Linha {leitor.line_num}: pagamento aprovado com campo inválido.") from None
            pagamentos.append(Pagamento(pg, formatar_cnpj(doc),
                                         f"{valor:.2f}".replace(".", ","), vencimento.strftime("%d/%m/%Y")))
    return pagamentos


def _foco(gui: ModuleType, janela: Win32Window) -> None:
    gui.failSafeCheck()
    if gui.getActiveWindow() != janela:
        raise ErroDesktop("ERP perdeu o foco. Nenhuma outra tecla será enviada.")


def localizar(gui: ModuleType, titulo: str) -> Win32Window:
    janelas = [j for j in gui.getWindowsWithTitle(titulo) if j.title == titulo]
    if len(janelas) != 1:
        raise ErroDesktop("Janela do ERP ausente ou ambígua.")
    janela = janelas[0]
    gui.failSafeCheck()
    try:
        if janela.isMinimized:
            janela.restore()
        if gui.getActiveWindow() != janela:
            janela.activate()
    except Exception as erro:
        raise ErroDesktop("Não foi possível ativar a janela do ERP.") from erro
    _foco(gui, janela)
    return janela


def _tecla(gui: ModuleType, janela: Win32Window, tecla: str) -> None:
    _foco(gui, janela)
    gui.press(tecla)


def _atalho(gui: ModuleType, janela: Win32Window, *teclas: str) -> None:
    _foco(gui, janela)
    gui.hotkey(*teclas)


def _ler_campo(gui: ModuleType, janela: Win32Window, clipboard: ModuleType) -> str:
    clipboard.copy(MARCADOR_CLIPBOARD)
    _atalho(gui, janela, "ctrl", "a")
    _atalho(gui, janela, "ctrl", "c")
    texto = clipboard.paste()
    return "" if texto == MARCADOR_CLIPBOARD else texto


def _preencher(gui: ModuleType, janela: Win32Window, clipboard: ModuleType, item: Pagamento) -> None:
    _foco(gui, janela)
    # Âncora relativa do campo ID no formulário fixo do simulador. Os demais campos usam TAB.
    x = janela.left + round(janela.width * .52)
    y = janela.top + round(janela.height * .27)
    if not gui.onScreen(x, y):
        raise ErroDesktop("Campo inicial fora da tela principal.")
    gui.click(x, y)
    for i, valor in enumerate((item.id_pagamento, item.cnpj, item.valor, item.vencimento)):
        if i:
            _tecla(gui, janela, "tab")
        _atalho(gui, janela, "ctrl", "a")
        _foco(gui, janela)
        gui.write(valor)
        if _ler_campo(gui, janela, clipboard) != valor:
            raise ErroDesktop("O campo exibido não corresponde ao valor digitado.")


def _modais(gui: ModuleType) -> list:
    return [j for j in gui.getWindowsWithTitle(TITULO_ERRO) if j.title == TITULO_ERRO]


def _salvar(gui: ModuleType, janela: Win32Window, clipboard: ModuleType, item: Pagamento) -> bool:
    _foco(gui, janela)
    if _modais(gui):
        raise ErroDesktop("Já existe um modal do ERP antes do salvamento.")
    _tecla(gui, janela, "enter")
    gui.failSafeCheck()
    ativa = gui.getActiveWindow()
    if ativa != janela:
        # O Windows pode centralizar o diálogo fora da janela principal.
        modais = _modais(gui)
        if len(modais) != 1 or modais[0] != ativa:
            raise ErroDesktop("Resultado incerto: a janela ativa após salvar não é o ERP.")
        clipboard.copy(MARCADOR_CLIPBOARD)
        _atalho(gui, ativa, "ctrl", "c")
        texto = clipboard.paste()
        duplicada = any(linha.strip() == f"Pagamento {item.id_pagamento} ja lancado"
                        for linha in texto.splitlines())
        if not duplicada:
            raise ErroDesktop("Modal de erro sem confirmação de duplicidade. Verifique o ERP.")
        _tecla(gui, ativa, "enter")
        _foco(gui, janela)
        return False
    # No sucesso, o simulador limpa os campos e devolve o foco ao ID.
    for i in range(4):
        if i:
            _tecla(gui, janela, "tab")
        if _ler_campo(gui, janela, clipboard):
            raise ErroDesktop("Resultado incerto: o formulário não foi limpo após salvar.")
    return True


# O atalho Alt+PrintScreen captura só a janela ativa. O recurso nativo lê essa
# imagem do clipboard e a salva sem cortar ou modificar a evidência.
_SALVAR_CAPTURA = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$img = $null
for ($i = 0; $i -lt 15 -and $null -eq $img; $i++) {
    $img = [Windows.Forms.Clipboard]::GetImage()
    if ($null -eq $img) { Start-Sleep -Milliseconds 100 }
}
if ($null -eq $img) { throw 'Janela não capturada.' }
try {
    $w = [int]$env:RPA_LARGURA
    $h = [int]$env:RPA_ALTURA
    if ($img.Width -lt $w*.82 -or $img.Width -gt $w*1.18 -or
        $img.Height -lt $h*.82 -or $img.Height -gt $h*1.18) {
        throw 'Dimensões incompatíveis com a janela do ERP.'
    }
    $img.Save($env:RPA_CAPTURA, [Drawing.Imaging.ImageFormat]::Png)
    # Compare apenas a região da barra de status, abaixo dos campos.
    $bmp = [Drawing.Bitmap]::new($img)
    $ret = [Drawing.Rectangle]::new([int]($img.Width*.04), [int]($img.Height*.68),
                                    [int]($img.Width*.90), [int]($img.Height*.22))
    $status = $bmp.Clone($ret, $bmp.PixelFormat)
    try {
        $ms = [IO.MemoryStream]::new()
        $status.Save($ms, [Drawing.Imaging.ImageFormat]::Png)
        $sha = [Security.Cryptography.SHA256]::Create()
        try { [Convert]::ToBase64String($sha.ComputeHash($ms.ToArray())) }
        finally { $sha.Dispose(); $ms.Dispose() }
    } finally { $status.Dispose(); $bmp.Dispose() }
} finally { $img.Dispose() }
"""


def _capturar(gui: ModuleType, janela: Win32Window, clipboard: ModuleType, destino: Path) -> str:
    clipboard.copy(MARCADOR_CLIPBOARD)
    _atalho(gui, janela, "alt", "printscreen")
    _foco(gui, janela)
    ambiente = dict(os.environ, RPA_CAPTURA=str(destino), RPA_LARGURA=str(janela.width),
                    RPA_ALTURA=str(janela.height))
    try:
        resultado = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", _SALVAR_CAPTURA],
            capture_output=True, text=True, timeout=12, check=True, env=ambiente,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        raise ErroDesktop("Não foi possível capturar exclusivamente a janela do ERP.") from None
    if not re.fullmatch(r"[A-Za-z0-9+/]{43}=", resultado.stdout.strip()):
        raise ErroDesktop("A captura da barra de status não pôde ser conferida.")
    return resultado.stdout.strip()


def invalidar_evidencias(saida: Path) -> None:
    for etapa in ("antes", "depois"):
        (saida / "evidencias" / f"desktop_{etapa}.png").unlink(missing_ok=True)


def executar_desktop(
    config: Mapping[str, TIPO_CONFIG], saida: Path, logger: Logger
) -> ResultadoEtapa:
    try:
        invalidar_evidencias(saida)
        pagamentos = ler_pagamentos(saida / "lote_resultado.csv")
    except (OSError, UnicodeError, csv.Error, ErroDesktop) as erro:
        mensagem = str(erro) if isinstance(erro, ErroDesktop) else "CSV de lotes ausente ou inválido."
        logger.error("%s", mensagem)
        return ResultadoEtapa(Situacao.FALHA, mensagem)

    try:
        import pyautogui as gui
        import pyperclip as clipboard
    except ImportError:
        return ResultadoEtapa(Situacao.FALHA, "PyAutoGUI ou acesso ao clipboard indisponível.")

    novos = duplicados = falhas = tentados = 0
    pasta = saida / "evidencias"
    antes, depois = (pasta / f"desktop_{etapa}.png" for etapa in ("antes", "depois"))
    captura_temp = pasta / "desktop_captura.png.tmp"
    caminho_em_uso = False
    texto_original = None
    try:
        gui.FAILSAFE = True
        gui.PAUSE = float(str(config["PYAUTOGUI_PAUSE"]))
        if pagamentos:
            janela = localizar(gui, str(config["ERP_DESKTOP_TITULO"]))
            pasta.mkdir(parents=True, exist_ok=True)
            texto_original = clipboard.paste()
            caminho_em_uso = True
            captura_temp.unlink(missing_ok=True)
            status = _capturar(gui, janela, clipboard, captura_temp)
            captura_temp.replace(antes)
            for item in pagamentos:
                tentados += 1
                logger.info("%s: preenchimento no ERP desktop.", item.id_pagamento)
                _preencher(gui, janela, clipboard, item)
                if _salvar(gui, janela, clipboard, item):
                    atual = _capturar(gui, janela, clipboard, captura_temp)
                    if atual == status:
                        raise ErroDesktop("Resultado incerto: a barra de status não mudou.")
                    captura_temp.replace(depois)
                    novos += 1
                    status = atual
                else:
                    duplicados += 1
                    logger.warning("%s: duplicidade confirmada pelo modal.", item.id_pagamento)
            if duplicados:
                _capturar(gui, janela, clipboard, captura_temp)
                captura_temp.replace(depois)
    except gui.FailSafeException:
        falhas += 1
        logger.error("FAILSAFE acionado; automação interrompida.")
    except (ErroDesktop, OSError, clipboard.PyperclipException) as erro:
        falhas += 1
        mensagem = str(erro) if isinstance(erro, ErroDesktop) else "Falha ao usar o clipboard ou gravar evidências."
        logger.error("%s", mensagem)
    finally:
        if caminho_em_uso:
            try:
                captura_temp.unlink(missing_ok=True)
            except OSError:
                logger.warning("Não foi possível remover a captura temporária.")
        if texto_original is not None:
            try:
                clipboard.copy(texto_original)
            except clipboard.PyperclipException:
                logger.warning("Não foi possível restaurar o texto anterior do clipboard.")

    nao_processados = len(pagamentos) - tentados
    resumo = (f"{len(pagamentos)} elegível(is); {novos} confirmado(s); "
              f"{duplicados} duplicidade(s); {falhas} falha(s); {nao_processados} não processado(s).")
    situacao = Situacao.CONCLUIDA if not falhas else (
        Situacao.PARCIAL if novos or duplicados else Situacao.FALHA)
    return ResultadoEtapa(situacao, resumo)

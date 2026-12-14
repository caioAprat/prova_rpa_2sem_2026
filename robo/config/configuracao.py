"""Leitura e validação da configuração, sem efeitos durante a importação."""

from collections.abc import Mapping
from math import isfinite
from os import environ
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit



RAIZ = Path(__file__).resolve().parents[2]
PADROES = {
    "BOT_NAME": "ContaFacilBot",
    "MAX_RETRIES": 3,
    "TIMEOUT_SEGUNDOS": 10.0,
    "MODO_PRODUCAO": False,
    "LIMITE_ALCADA": 10000.0,
    "LIMITE_MARKETING": 5000.0,
    "RA": "",
    "PORTAL_URL": "http://localhost:8000/portal/login.html",
    "CATALOGO_URL": "http://localhost:8000/catalogo/",
    "COTACAO_URL": "http://localhost:8000/api/cotacao/",
    "ERP_API_URL": "http://localhost:8000/api/erp/lancamentos",
    "PORTAL_USUARIO": "",
    "PORTAL_SENHA": "",
    "ERP_TOKEN": "",
    "DIRETORIO_LOTES": Path("dados/lotes"),
    "DIRETORIO_FATURAS": Path("dados/faturas"),
    "ARQUIVO_FORNECEDORES": Path("dados/fornecedores.xlsx"),
    "SMTP_HOST": "localhost",
    "SMTP_PORTA": 1025,
    "SMTP_TLS": False,
    "SMTP_USUARIO": "",
    "SMTP_SENHA": "",
    "EMAIL_REMETENTE": "",
    "EMAIL_DESTINATARIO": "",
    "ERP_DESKTOP_TITULO": "ERP Legado - Contas a Pagar",
    "PYAUTOGUI_PAUSE": 0.25,
}
SENSIVEIS = {
    "PORTAL_USUARIO", "PORTAL_SENHA", "ERP_TOKEN", "SMTP_USUARIO",
    "SMTP_SENHA", "EMAIL_REMETENTE", "EMAIL_DESTINATARIO", "RA",
}
OBRIGATORIAS = {
    "catalogo": ("RA",),
    "erp": ("ERP_TOKEN",),
    "portal": ("RA", "PORTAL_USUARIO", "PORTAL_SENHA"),
    "email": ("EMAIL_REMETENTE", "EMAIL_DESTINATARIO"),
}
COMUNS = {"BOT_NAME", "TIMEOUT_SEGUNDOS", "MODO_PRODUCAO"}
POR_COMANDO = {
    "lote": {"LIMITE_ALCADA", "LIMITE_MARKETING", "DIRETORIO_LOTES", "ARQUIVO_FORNECEDORES"},
    "desktop": {"ERP_DESKTOP_TITULO", "PYAUTOGUI_PAUSE"},
    "catalogo": {"RA", "CATALOGO_URL"},
    "faturas": {"DIRETORIO_FATURAS", "ARQUIVO_FORNECEDORES", "COTACAO_URL", "LIMITE_ALCADA"},
    "erp": {"ERP_TOKEN", "ERP_API_URL", "MAX_RETRIES"},
    "portal": {"RA", "PORTAL_USUARIO", "PORTAL_SENHA", "PORTAL_URL", "LIMITE_ALCADA"},
    "email": {"SMTP_HOST", "SMTP_PORTA", "SMTP_TLS", "SMTP_USUARIO", "SMTP_SENHA",
              "EMAIL_REMETENTE", "EMAIL_DESTINATARIO"},
}
TIPO_CONFIG = str | int | float | bool | Path


class ErroConfiguracao(ValueError):
    """Valor de configuração ausente ou inválido."""


def _converter(nome: str, bruto: str, raiz: Path) -> TIPO_CONFIG:
    padrao = PADROES[nome]
    if isinstance(padrao, bool):
        texto = bruto.strip().lower()
        if texto in ("true", "1"):
            return True
        if texto in ("false", "0"):
            return False
        raise ValueError
    if isinstance(padrao, int):
        valor = int(bruto)
        if valor < 1 or (nome == "SMTP_PORTA" and valor > 65535):
            raise ValueError
        return valor
    if isinstance(padrao, float):
        valor = float(bruto)
        if not isfinite(valor) or valor < 0:
            raise ValueError
        if nome in ("TIMEOUT_SEGUNDOS", "PYAUTOGUI_PAUSE") and valor == 0:
            raise ValueError
        return valor
    if isinstance(padrao, Path):
        if not bruto.strip():
            raise ValueError
        return (raiz / bruto.strip()).resolve()
    texto = bruto if nome in {"PORTAL_SENHA", "SMTP_SENHA", "ERP_TOKEN"} else bruto.strip()
    if nome.endswith("_URL"):
        url = urlsplit(texto)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
            raise ValueError
        if url.port == 0 or any(c.isspace() for c in texto):
            raise ValueError
    if nome in ("BOT_NAME", "SMTP_HOST", "ERP_DESKTOP_TITULO") and not texto:
        raise ValueError
    return texto


def carregar_configuracao(
    comando: str = "config",
    *,
    ambiente: Mapping[str, str] | None = None,
    raiz: Path = RAIZ,
) -> dict[str, TIPO_CONFIG]:
    """Aplica ambiente, .env e padrões, nessa ordem de preferência."""
    ambiente = environ if ambiente is None else ambiente
    locais = _ler_env(raiz / "robo" / ".env")
    selecionadas = (
        PADROES.keys() - POR_COMANDO["desktop"] if comando == "tudo"
        else PADROES.keys() if comando == "config"
        else COMUNS | POR_COMANDO[comando]
    )
    valores = {}
    for nome, padrao in PADROES.items():
        if nome not in selecionadas:
            continue
        bruto = ambiente.get(nome, locais.get(nome, str(padrao)))
        try:
            if bruto is None:
                raise ValueError
            valores[nome] = _converter(nome, bruto, raiz)
        except (ValueError, OSError):
            raise ErroConfiguracao(f"Configuração inválida: {nome}.") from None

    grupos = OBRIGATORIAS if comando == "tudo" else (comando,)
    faltantes = [
        nome for grupo in grupos for nome in OBRIGATORIAS.get(grupo, ())
        if not str(valores[nome]).strip()
    ]
    if faltantes:
        nomes = ", ".join(dict.fromkeys(faltantes))
        raise ErroConfiguracao(f"Configuração obrigatória ausente: {nomes}.")
    if comando in ("email", "tudo", "config"):
        if bool(valores["SMTP_USUARIO"]) != bool(str(valores["SMTP_SENHA"]).strip()):
            raise ErroConfiguracao("SMTP_USUARIO e SMTP_SENHA devem ser fornecidos juntos.")
        for nome in ("EMAIL_REMETENTE", "EMAIL_DESTINATARIO"):
            endereco = str(valores[nome])
            if not endereco and comando == "config":
                continue
            local, separador, dominio = endereco.partition("@")
            if not (local and separador and dominio) or "@" in dominio or any(c.isspace() for c in endereco):
                raise ErroConfiguracao(f"Configuração inválida: {nome}.")
    return valores


def _ler_env(caminho: Path) -> dict[str, str | None]:
    try:
        from dotenv.parser import parse_stream
    except ImportError:
        raise ErroConfiguracao("Dependência python-dotenv indisponível. Confira requirements.txt.") from None
    try:
        with caminho.open(encoding="utf-8-sig") as arquivo:
            valores = {}
            for entrada in parse_stream(arquivo):
                if entrada.error:
                    linha = entrada.original.line
                    raise ErroConfiguracao(f"Sintaxe inválida em robo/.env na linha {linha}.")
                if entrada.key is not None:
                    valores[entrada.key] = entrada.value
            return valores
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise ErroConfiguracao("Não foi possível ler robo/.env.") from None


def linhas_configuracao(valores: Mapping[str, TIPO_CONFIG]) -> list[str]:
    linhas = []
    for nome, valor in valores.items():
        exibido = valor
        if nome in SENSIVEIS:
            exibido = "****"
        elif nome.endswith("_URL"):
            url = urlsplit(str(valor))
            exibido = urlunsplit(url._replace(
                query="****" if url.query else "", fragment="****" if url.fragment else ""
            ))
        linhas.append(f"{nome} = {exibido} ({type(valor).__name__})")
    return linhas

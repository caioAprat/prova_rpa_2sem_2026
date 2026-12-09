"""Configuração explícita dos logs do robô."""

import logging
import re
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path


EMAIL = re.compile(r"[\w.+-]{1,64}@[\w.-]{1,253}\.[A-Za-z]{2,63}")
BEARER = re.compile(r"(?i)\bBearer[ \t]+[\w.~+/=-]+")


def mascarar(texto: str, segredos: Iterable[str] = ()) -> str:
    for segredo in sorted({valor for valor in segredos if valor}, key=len, reverse=True):
        texto = texto.replace(segredo, "****")
    return EMAIL.sub("****", BEARER.sub("Bearer ****", texto))


class _FormatoSeguro(logging.Formatter):
    def __init__(self, segredos: Iterable[str]) -> None:
        super().__init__("%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s")
        self.segredos = sorted({valor for valor in segredos if valor}, key=len, reverse=True)

    def format(self, record: logging.LogRecord) -> str:
        return mascarar(super().format(record), self.segredos)


def configurar_logging(arquivo: Path, *, segredos: Iterable[str] = ()) -> logging.Logger:
    """Cria os dois destinos somente quando chamado pela aplicação."""
    logger = logging.getLogger("robo")
    formato = _FormatoSeguro(segredos)
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    rotativo = RotatingFileHandler(arquivo, maxBytes=1024 * 1024, backupCount=3, encoding="utf-8")
    console = logging.StreamHandler()
    for handler in tuple(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    for handler in (console, rotativo):
        handler.setFormatter(formato)
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger

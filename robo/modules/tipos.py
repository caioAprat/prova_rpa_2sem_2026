"""Resultado compartilhado entre as etapas e a interface."""

from dataclasses import dataclass
from enum import Enum


class Situacao(Enum):
    CONCLUIDA = "concluída"
    PARCIAL = "parcial"
    FALHA = "falha"


@dataclass(frozen=True)
class ResultadoEtapa:
    situacao: Situacao
    mensagem: str

    @property
    def codigo(self) -> int:
        return 0 if self.situacao is Situacao.CONCLUIDA else 1

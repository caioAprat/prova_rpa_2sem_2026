"""Resultados e cabeçalhos compartilhados entre etapas."""

from dataclasses import dataclass
from enum import Enum


PENDENCIAS_PORTAL = ("numero", "fornecedor", "cnpj", "categoria", "valor", "vencimento")
APROVACOES_PORTAL = ("numero", "centro_custo", "status", "protocolo")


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

"""Normalizações usadas no processamento de pagamentos."""

from datetime import date, datetime
from decimal import Decimal
import re


def normalizar_valor(texto: str) -> Decimal:
    limpo = "".join(texto.split()).removeprefix("R$")
    if "," in limpo:
        if not re.fullmatch(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:\.[0-9]{3})+),[0-9]+", limpo):
            raise ValueError("Valor inválido.")
        limpo = limpo.replace(".", "").replace(",", ".")
    if not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", limpo):
        raise ValueError("Valor inválido.")
    return Decimal(limpo)


def normalizar_data(texto: str) -> date:
    texto = texto.strip()
    if re.fullmatch(r"[0-9]{2}/[0-9]{2}/[0-9]{4}", texto):
        return datetime.strptime(texto, "%d/%m/%Y").date()
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", texto):
        return date.fromisoformat(texto)
    raise ValueError("Vencimento inválido.")


def digitos_cnpj(texto: str) -> str:
    texto = texto.strip()
    if re.fullmatch(r"[0-9]{14}", texto):
        return texto
    if re.fullmatch(r"[0-9]{2}\.[0-9]{3}\.[0-9]{3}/[0-9]{4}-[0-9]{2}", texto):
        return texto.replace(".", "").replace("/", "").replace("-", "")
    return ""


def cnpj_valido(texto: str) -> bool:
    digitos = digitos_cnpj(texto)
    if not digitos or len(set(digitos)) == 1:
        return False
    base = digitos[:12]
    for dv in digitos[12:]:
        soma = sum(int(d) * (2 + i % 8) for i, d in enumerate(reversed(base)))
        resto = soma % 11
        if int(dv) != (11 - resto if resto >= 2 else 0):
            return False
        base += dv
    return True


def formatar_cnpj(digitos: str) -> str:
    return f"{digitos[:2]}.{digitos[2:5]}.{digitos[5:8]}/{digitos[8:12]}-{digitos[12:]}"

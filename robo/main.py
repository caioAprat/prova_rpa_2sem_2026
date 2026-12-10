"""Interface de execução do robô."""

import argparse
from collections.abc import Callable, Mapping, Sequence
import sys

from config.configuracao import ErroConfiguracao, carregar_configuracao, linhas_configuracao
from modules.logs import mascarar
from modules.tipos import ResultadoEtapa, Situacao


COMANDOS = ("config", "lote", "desktop", "catalogo", "faturas", "erp", "portal", "email", "tudo")
ORDEM_TUDO = ("lote", "catalogo", "faturas", "erp", "portal", "email")
Etapa = Callable[[], ResultadoEtapa]


def executar_comando(comando: str, etapas: Mapping[str, Etapa]) -> int:
    if comando == "config":
        try:
            for linha in linhas_configuracao(carregar_configuracao()):
                print(linha)
        except ErroConfiguracao as erro:
            print(erro, file=sys.stderr)
            return 2
        return 0

    if comando == "tudo":
        faltantes = [nome for nome in ORDEM_TUDO if nome not in etapas]
        if faltantes:
            print(f"Comando 'tudo' indisponível: {', '.join(faltantes)}.", file=sys.stderr)
            return 1
        codigo = 0
        for nome in ORDEM_TUDO:
            codigo = max(codigo, executar_comando(nome, etapas))
        return codigo

    etapa = etapas.get(comando)
    if etapa is None:
        print(f"Comando '{comando}' ainda não implementado.", file=sys.stderr)
        return 1
    try:
        resultado = etapa()
    except ErroConfiguracao as erro:
        print(erro, file=sys.stderr)
        return 2
    except Exception:
        # O ponto de entrada não imprime mensagens arbitrárias de integrações.
        print(f"Falha inesperada na etapa '{comando}'.", file=sys.stderr)
        return 1
    destino = sys.stdout if resultado.situacao is Situacao.CONCLUIDA else sys.stderr
    print(f"{comando}: {mascarar(resultado.mensagem)}", file=destino)
    return resultado.codigo


def menu(etapas: Mapping[str, Etapa]) -> int:
    while True:
        for numero, comando in enumerate(COMANDOS, 1):
            print(f"{numero} - {comando}")
        print("0 - Sair")
        try:
            opcao = input("Opção: ").strip()
        except EOFError:
            return 0
        if opcao == "0":
            return 0
        opcoes = dict(zip(map(str, range(1, len(COMANDOS) + 1)), COMANDOS))
        if opcao not in opcoes:
            print("Opção inválida.", file=sys.stderr)
            continue
        executar_comando(opcoes[opcao], etapas)


def _executar_lote() -> ResultadoEtapa:
    from pathlib import Path

    from modules.lote import executar_lote
    from modules.logs import configurar_logging

    saida = Path(__file__).resolve().parent / "saida"
    try:
        config = carregar_configuracao("lote")
        logger = configurar_logging(saida / "logs" / "robo.log")
    except (ErroConfiguracao, OSError):
        (saida / "lote_resultado.csv").unlink(missing_ok=True)
        raise
    return executar_lote(config, saida, logger.getChild("lote"))


def _executar_catalogo() -> ResultadoEtapa:
    from pathlib import Path

    from modules.catalogo import executar_catalogo
    from modules.logs import configurar_logging

    saida = Path(__file__).resolve().parent / "saida"
    try:
        config = carregar_configuracao("catalogo")
        logger = configurar_logging(saida / "logs" / "robo.log")
    except (ErroConfiguracao, OSError):
        (saida / "catalogo.csv").unlink(missing_ok=True)
        raise
    return executar_catalogo(config, saida, logger.getChild("catalogo"))


def _executar_faturas() -> ResultadoEtapa:
    from pathlib import Path

    from modules.faturas import executar_faturas
    from modules.logs import configurar_logging

    saida = Path(__file__).resolve().parent / "saida"
    try:
        config = carregar_configuracao("faturas")
        logger = configurar_logging(saida / "logs" / "robo.log")
    except (ErroConfiguracao, OSError):
        (saida / "relatorio_faturas.xlsx").unlink(missing_ok=True)
        raise
    return executar_faturas(config, saida, logger.getChild("faturas"))


def _executar_erp() -> ResultadoEtapa:
    from pathlib import Path

    from modules.erp import executar_erp
    from modules.logs import configurar_logging

    robo = Path(__file__).resolve().parent
    saida = robo / "saida"
    try:
        config = carregar_configuracao("erp")
        logger = configurar_logging(saida / "logs" / "robo.log", segredos=[str(config["ERP_TOKEN"])])
    except (ErroConfiguracao, OSError):
        (saida / "lancamentos_erp.csv").unlink(missing_ok=True)
        raise
    return executar_erp(config, saida, robo / "estado" / "estado.json", logger.getChild("erp"))


def _executar_portal() -> ResultadoEtapa:
    from pathlib import Path

    from modules.logs import configurar_logging
    from modules.portal import executar_portal, invalidar_saidas

    robo = Path(__file__).resolve().parent
    saida = robo / "saida"
    try:
        config = carregar_configuracao("portal")
        logger = configurar_logging(saida / "logs" / "robo.log",
                                    segredos=[str(config["PORTAL_USUARIO"]), str(config["PORTAL_SENHA"])])
    except (ErroConfiguracao, OSError):
        invalidar_saidas(saida)
        raise
    return executar_portal(config, saida, robo / "estado" / "estado.json", logger.getChild("portal"))


def _executar_desktop() -> ResultadoEtapa:
    from pathlib import Path

    from modules.desktop import executar_desktop
    from modules.logs import configurar_logging

    config = carregar_configuracao("desktop")
    if config["MODO_PRODUCAO"]:
        return ResultadoEtapa(Situacao.FALHA, "O desktop desta etapa usa somente o ERP simulado.")
    saida = Path(__file__).resolve().parent / "saida"
    logger = configurar_logging(saida / "logs" / "robo.log")
    return executar_desktop(config, saida, logger.getChild("desktop"))


def main(argv: Sequence[str] | None = None, *, etapas: Mapping[str, Etapa] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Robô de Contas a Pagar")
    parser.add_argument("comando", nargs="?", choices=COMANDOS)
    parser.add_argument("--limpar-estado", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as erro:
        return erro.code
    if args.limpar_estado and args.comando != "tudo":
        print("--limpar-estado só pode ser usado com tudo.", file=sys.stderr)
        return 2
    if args.limpar_estado:
        print("tudo --limpar-estado indisponível nesta etapa; estado preservado.", file=sys.stderr)
        return 1
    if etapas is None:
        etapas = {"lote": _executar_lote, "catalogo": _executar_catalogo,
                  "faturas": _executar_faturas, "erp": _executar_erp,
                  "portal": _executar_portal, "desktop": _executar_desktop}
    try:
        return menu(etapas) if args.comando is None else executar_comando(args.comando, etapas)
    except KeyboardInterrupt:
        print("Execução interrompida.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

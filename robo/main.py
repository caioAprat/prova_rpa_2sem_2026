"""Interface de execução do robô."""

import argparse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
import sys
from urllib.parse import urlsplit

from config.configuracao import ErroConfiguracao, carregar_configuracao, linhas_configuracao
from modules.logs import mascarar
from modules.tipos import ResultadoEtapa, Situacao


COMANDOS = ("config", "lote", "desktop", "catalogo", "faturas", "erp", "portal", "email", "tudo")
ORDEM_TUDO = ("lote", "catalogo", "faturas", "erp", "portal", "email")
Etapa = Callable[[], ResultadoEtapa]


def executar_comando(comando: str, etapas: Mapping[str, Etapa], *,
                     validar_fluxo: bool = True, limpar_estado: bool = False) -> int:
    if comando == "config":
        try:
            for linha in linhas_configuracao(carregar_configuracao()):
                print(linha)
        except ErroConfiguracao as erro:
            print(erro, file=sys.stderr)
            return 2
        return 0

    if comando == "tudo":
        return _executar_tudo(etapas, validar_fluxo=validar_fluxo, limpar_estado=limpar_estado)

    etapa = etapas.get(comando)
    if etapa is None:
        print(f"Comando '{comando}' ainda não implementado.", file=sys.stderr)
        return 1
    try:
        if comando == "email" and validar_fluxo:
            print("email: execução isolada com os arquivos disponíveis em saida/.")
            if _marcador_tudo(Path(__file__).resolve().parent).exists():
                print("email: última tentativa de tudo incompleta. As saídas podem ser anteriores ou parciais.",
                      file=sys.stderr)
        if comando == "email" and etapa is _executar_email:
            resultado = _executar_email(isolado=validar_fluxo)
        else:
            resultado = etapa()
    except ErroConfiguracao as erro:
        print(erro, file=sys.stderr)
        return 2
    except ImportError:
        print(f"Dependência indisponível na etapa '{comando}'. Confira requirements.txt.", file=sys.stderr)
        return 1
    except Exception:
        # O ponto de entrada não imprime mensagens arbitrárias de integrações.
        print(f"Falha inesperada na etapa '{comando}'.", file=sys.stderr)
        return 1
    destino = sys.stdout if resultado.situacao is Situacao.CONCLUIDA else sys.stderr
    print(f"{comando}: {mascarar(resultado.mensagem)}", file=destino)
    return resultado.codigo


def _sequencia(etapas: Mapping[str, Etapa], saida: Path | None = None) -> int:
    codigos = {}
    dependencias = {"erp": ("faturas",), "email": ORDEM_TUDO[:-1]}
    for nome in ORDEM_TUDO:
        bloqueios = [d for d in dependencias.get(nome, ()) if codigos[d] != 0]
        if bloqueios:
            print(f"{nome}: ignorado por falha em {', '.join(bloqueios)}.", file=sys.stderr)
            if nome == "erp" and saida is not None:
                (saida / "lancamentos_erp.csv").unlink(missing_ok=True)
            codigos[nome] = 1
        else:
            codigos[nome] = executar_comando(nome, etapas, validar_fluxo=False)
    return max(codigos.values())


def _marcador_tudo(robo: Path) -> Path:
    return robo / "estado" / "tudo_incompleto"


def _executar_tudo(etapas: Mapping[str, Etapa], *, validar_fluxo: bool, limpar_estado: bool) -> int:
    faltantes = [nome for nome in ORDEM_TUDO if nome not in etapas]
    if faltantes:
        print(f"Comando 'tudo' indisponível: {', '.join(faltantes)}.", file=sys.stderr)
        return 1
    if not validar_fluxo and not limpar_estado:
        return _sequencia(etapas)

    robo = Path(__file__).resolve().parent
    estado = robo / "estado" / "estado.json"
    marcador = _marcador_tudo(robo)
    incompleto = False
    try:
        from modules.estado import EstadoExecucao, bloquear_execucao

        with bloquear_execucao(estado):
            marcador.touch()
            incompleto = True
            from modules.email_resumo import validar_smtp_local

            config = carregar_configuracao("tudo")
            validar_smtp_local(config)
            if urlsplit(str(config["PORTAL_URL"])).hostname not in ("localhost", "127.0.0.1", "::1"):
                raise ValueError("O portal da simulação precisa usar servidor local.")
            if limpar_estado:
                if (not Path(str(config["DIRETORIO_LOTES"])).is_dir()
                        or not Path(str(config["DIRETORIO_FATURAS"])).is_dir()
                        or not Path(str(config["ARQUIVO_FORNECEDORES"])).is_file()):
                    raise ValueError("Entradas do fluxo indisponíveis. O estado foi preservado.")
                estado.unlink(missing_ok=True)
                print("Estado local limpo. Os registros dos simuladores não foram apagados.")
            else:
                EstadoExecucao(estado, str(config["ERP_API_URL"]))
            codigo = _sequencia(etapas, robo / "saida")
            if codigo == 0:
                marcador.unlink()
                incompleto = False
            return codigo
    except ImportError:
        print("tudo: dependência indisponível. Confira requirements.txt.", file=sys.stderr)
        return 1
    except (ErroConfiguracao, ValueError) as erro:
        print(f"tudo: {erro}", file=sys.stderr)
        return 2
    except OSError:
        print("tudo: falha de acesso aos arquivos do fluxo.", file=sys.stderr)
        return 1
    finally:
        if incompleto:
            print("tudo: execução incompleta. As saídas disponíveis podem ser anteriores ou parciais.",
                  file=sys.stderr)


def menu(etapas: Mapping[str, Etapa], *, validar_fluxo: bool = True) -> int:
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
        executar_comando(opcoes[opcao], etapas, validar_fluxo=validar_fluxo)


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

    from modules.desktop import executar_desktop, invalidar_evidencias
    from modules.logs import configurar_logging

    saida = Path(__file__).resolve().parent / "saida"
    try:
        config = carregar_configuracao("desktop")
        logger = configurar_logging(saida / "logs" / "robo.log")
    except (ErroConfiguracao, OSError):
        invalidar_evidencias(saida)
        raise
    if config["MODO_PRODUCAO"]:
        invalidar_evidencias(saida)
        return ResultadoEtapa(Situacao.FALHA, "O desktop desta etapa usa somente o ERP simulado.")
    return executar_desktop(config, saida, logger.getChild("desktop"))


def _executar_email(*, isolado: bool = True) -> ResultadoEtapa:
    from modules.email_resumo import executar_email
    from modules.logs import configurar_logging

    robo = Path(__file__).resolve().parent
    saida = robo / "saida"
    config = carregar_configuracao("email")
    logger = configurar_logging(saida / "logs" / "robo.log",
                                segredos=[str(config["SMTP_USUARIO"]), str(config["SMTP_SENHA"])])
    return executar_email(config, saida, robo / "estado" / "estado.json", logger.getChild("email"), isolado=isolado)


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
    validar_fluxo = etapas is None
    if etapas is None:
        etapas = {"lote": _executar_lote, "catalogo": _executar_catalogo,
                  "faturas": _executar_faturas, "erp": _executar_erp,
                  "portal": _executar_portal, "desktop": _executar_desktop, "email": _executar_email}
    try:
        if args.comando is None:
            return menu(etapas, validar_fluxo=validar_fluxo)
        return executar_comando(args.comando, etapas, validar_fluxo=validar_fluxo,
                                limpar_estado=args.limpar_estado)
    except KeyboardInterrupt:
        print("Execução interrompida.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

"""Estado local com exclusão entre processos e gravação atômica."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock


class ErroEstado(ValueError):
    """Estado não confiável ou em uso."""


@contextmanager
def bloquear_execucao(caminho: Path):
    caminho.parent.mkdir(parents=True, exist_ok=True)
    # A trava pertence ao processo. O SO a libera mesmo após encerramento forçado.
    with caminho.with_suffix(".lock").open("a+b") as arquivo:
        arquivo.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(arquivo.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as erro:
                raise ErroEstado("Estado em uso por outro processo.") from erro
        else:
            import fcntl
            try:
                fcntl.flock(arquivo, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as erro:
                raise ErroEstado("Estado em uso por outro processo.") from erro
        yield


def _unicos(pares: list[tuple[str, object]]) -> dict:
    dados = dict(pares)
    if len(dados) != len(pares):
        raise ErroEstado("Chaves duplicadas no estado.")
    return dados


def _impressao_valida(valor: object) -> bool:
    return (isinstance(valor, str) and len(valor) == 64
            and all(c in "0123456789abcdef" for c in valor))


class EstadoExecucao:
    def __init__(self, caminho: Path, destino: str) -> None:
        self.caminho = caminho
        self.escopo = sha256(destino.encode("utf-8")).hexdigest()
        self.trava = Lock()
        try:
            with caminho.open(encoding="utf-8") as arquivo:
                self.dados = json.load(arquivo, object_pairs_hook=_unicos)
        except FileNotFoundError:
            self.dados = {"versao": 1, "erp": {}}
        except (OSError, ValueError):
            raise ErroEstado("Estado ilegível. Reconcilie antes de reenviar.") from None
        self._validar()

    def _validar(self) -> None:
        if (not isinstance(self.dados, dict) or set(self.dados) != {"versao", "erp"}
                or type(self.dados["versao"]) is not int or self.dados["versao"] != 1
                or not isinstance(self.dados["erp"], dict)):
            raise ErroEstado("Formato de estado inválido.")
        for escopo, itens in self.dados["erp"].items():
            if not _impressao_valida(escopo) or not isinstance(itens, dict):
                raise ErroEstado("Escopo de estado inválido.")
            for numero, item in itens.items():
                if (not numero or not isinstance(item, dict)
                        or set(item) != {"fase", "impressao", "id_erp"}
                        or item["fase"] not in ("enviando", "concluido", "incerto")
                        or not _impressao_valida(item["impressao"])
                        or not isinstance(item["id_erp"], str)):
                    raise ErroEstado("Registro inválido no estado.")

    def consultar(self, numero: str) -> dict[str, str] | None:
        with self.trava:
            item = self.dados["erp"].get(self.escopo, {}).get(numero)
            return item.copy() if item is not None else None

    def guardar(self, numero: str, impressao: str, fase: str, id_erp: str = "") -> None:
        self._alterar(numero, {"fase": fase, "impressao": impressao, "id_erp": id_erp})

    def remover(self, numero: str) -> None:
        self._alterar(numero, None)

    def _alterar(self, numero: str, item: dict[str, str] | None) -> None:
        with self.trava:
            itens = self.dados["erp"].get(self.escopo, {}).copy()
            if item is None:
                itens.pop(numero, None)
            else:
                itens[numero] = item
            novos = {"versao": 1, "erp": {**self.dados["erp"], self.escopo: itens}}
            self.caminho.parent.mkdir(parents=True, exist_ok=True)
            nome = None
            try:
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.caminho.parent,
                                        suffix=".tmp", delete=False) as arquivo:
                    nome = Path(arquivo.name)
                    json.dump(novos, arquivo, ensure_ascii=False, indent=2)
                    arquivo.flush()
                    os.fsync(arquivo.fileno())
                nome.replace(self.caminho)
                self.dados = novos
            finally:
                if nome is not None:
                    nome.unlink(missing_ok=True)

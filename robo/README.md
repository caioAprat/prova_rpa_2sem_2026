# Robô de Contas a Pagar da ContaFacil

O robô processa lotes de pagamento, consulta o catálogo e as cotações, extrai faturas de PDFs, lança faturas na API do ERP, aprova faturas no portal e envia um resumo pelo SMTP simulado. Em uma etapa separada, lança pagamentos aprovados no ERP desktop. Os dados e os simuladores são fornecidos pelo [projeto original](../README.md). A solução e as evidências documentadas aqui foram produzidas para uma simulação privada.

## Arquitetura e fluxo

```text
main.py (CLI e menu) ── config/configuracao.py (.env, ambiente e padrões)
  tudo → lote → catalogo → faturas → erp → portal → email_resumo
            │                 │                         ↑
            │                 └─ XLSX → ERP             │
            └─ CSV → desktop (comando separado)         │
            └────────── cinco CSVs + XLSX ──────────────┘
  ERP, portal e e-mail → modules/estado.py (trava e progresso local)
```

Os módulos de etapa ficam em `modules/`. `normalizacao.py` concentra regras de CNPJ, valor e data, `tipos.py` compartilha o resultado das etapas e os cabeçalhos do portal, e `logs.py` configura console, rotação e mascaramento. As regras, responsabilidades e condições de retomada estão no [PDD](docs/PDD.md).

## Preparação do ambiente

Validado no Windows com Python **3.12.10**, Chrome e ChromeDriver compatíveis. O servidor original usa a biblioteca padrão e pede Python 3.10 ou superior. Para reproduzir a configuração validada, instale Python 3.12 com Tkinter, além de Chrome ou Microsoft Edge para o portal. O desktop precisa de sessão gráfica Windows ativa e do simulador Tkinter em primeiro plano durante a operação.

A partir da raiz do projeto, com `dados/`, `sistema/` e `robo/` no mesmo nível, execute no PowerShell:

```powershell
py -3.12 -m venv robo/.venv
.\robo\.venv\Scripts\python.exe -m pip install -r robo/requirements.txt
Copy-Item robo/.env.example robo/.env
```

Crie o `.env` somente na primeira preparação. Preencha seu RA de teste, o usuário e a senha do portal, o token do ERP e os endereços de e-mail. Para as credenciais do simulador, consulte a tabela da seção 1 do enunciado original. Use endereços fictícios, por exemplo em `example.invalid`. Variáveis de ambiente prevalecem sobre `robo/.env`, que prevalece sobre os padrões. Os caminhos relativos são resolvidos a partir da raiz do projeto. O arquivo `.env` fica fora do Git.

| Variáveis | Finalidade |
|---|---|
| `BOT_NAME`, `RA` | Identificação no User-Agent e observação do portal. RA obrigatório para catálogo e portal. |
| `MAX_RETRIES`, `TIMEOUT_SEGUNDOS` | Total de tentativas ERP incluindo a primeira, e tempo limite das operações. Padrões 3 e 10 s. |
| `MODO_PRODUCAO` | Use `false` neste ambiente. Desktop e e-mail têm proteção para operação apenas na simulação. |
| `LIMITE_ALCADA`, `LIMITE_MARKETING` | Padrões de R$ 10.000 e R$ 5.000. O primeiro vale para lote, portal e sinalização em faturas. Marketing tem limite específico no lote. |
| `PORTAL_URL`, `CATALOGO_URL`, `COTACAO_URL`, `ERP_API_URL` | Endereços dos serviços simulados. O modelo usa a porta HTTP 8000. |
| `PORTAL_USUARIO`, `PORTAL_SENHA`, `ERP_TOKEN` | Credenciais da simulação para login e API. |
| `DIRETORIO_LOTES`, `DIRETORIO_FATURAS`, `ARQUIVO_FORNECEDORES` | Localização das entradas. Os padrões apontam para `dados/`. |
| `SMTP_HOST`, `SMTP_PORTA`, `SMTP_TLS` | SMTP local, porta 1025, TLS desativado no simulador. Use `localhost`, `127.0.0.1` ou `::1`. |
| `SMTP_USUARIO`, `SMTP_SENHA` | Credenciais SMTP opcionais. Se usadas, preencha o par. |
| `EMAIL_REMETENTE`, `EMAIL_DESTINATARIO` | Endereços do envelope SMTP e da mensagem. Ambos obrigatórios para o e-mail. |
| `ERP_DESKTOP_TITULO`, `PYAUTOGUI_PAUSE` | Título exato da janela simulada e pausa entre operações de teclado e mouse. O padrão é 0,25 s. |
| `PORTAL_WEBDRIVER` | Variável do ambiente do terminal, opcional. Aponte para o executável local compatível quando precisar escolher um driver específico. |

O portal procura um driver já disponível. Para prepará-lo, use o Selenium Manager incluído no Selenium instalado ou obtenha ChromeDriver/Edge WebDriver pelo fornecedor oficial do navegador. Mantenha-o no cache padrão do Selenium ou em um diretório externo. O robô consulta `PORTAL_WEBDRIVER`, o `PATH` e o cache do Selenium sob o perfil do usuário. Se houver vários drivers no cache, configure explicitamente o compatível por meio de `$env:PORTAL_WEBDRIVER` no PowerShell. Para Edge, preserve o nome `msedgedriver`, usado para distinguir o navegador. A execução usa o navegador sem abrir janela interativa.

Em um terminal na raiz, inicie os serviços e deixe o terminal aberto. A porta HTTP pode ser alterada com `--porta` e a de e-mail com `--smtp-porta`. Ajuste as configurações correspondentes:

```powershell
.\robo\.venv\Scripts\python.exe sistema/servidor.py
```

O simulador registra acessos, lançamentos, aprovações e mensagens em `sistema/registros/`. Para testes independentes, use outra cópia do projeto. `--reset` no servidor apaga os registros da cópia em execução. Preserve os registros que servem como evidência e coordene o estado local antes de usar esse parâmetro.

## Comandos

Em outro terminal, a partir da raiz, entre em `robo/` e use `.\.venv\Scripts\python.exe main.py <comando>`. Para abrir o menu, execute sem o argumento. O menu repete as mesmas opções e encerra com `0 - Sair`.

| Comando | Resultado |
|---|---|
| `config` | Exibe os valores efetivos com seus tipos e dados sensíveis mascarados. |
| `lote` | Escreve `saida/lote_resultado.csv`. |
| `desktop` | Lança as linhas `APROVADO` do CSV, na ordem do arquivo, e gera `saida/evidencias/desktop_antes.png` e `desktop_depois.png` quando o processamento permite. |
| `catalogo` | Escreve `saida/catalogo.csv` com preço efetivo, indicação de promoção e ordem por SKU. |
| `faturas` | Escreve `saida/relatorio_faturas.xlsx` com as abas `faturas`, `pendencias`, `resumo_fornecedor` e `anomalias`. |
| `erp` | Consome a aba `faturas` e escreve `saida/lancamentos_erp.csv`. |
| `portal` | Escreve `saida/portal_pendencias.csv` e `saida/portal_aprovacoes.csv`. |
| `email` | Usa os cinco CSVs e o XLSX disponíveis. Valida os arquivos, envia contagens e anexa o XLSX ao SMTP simulado. |
| `tudo` | Executa lote, catálogo, faturas, ERP, portal e e-mail, nessa ordem. |

Para a etapa gráfica, inicie `.\robo\.venv\Scripts\python.exe sistema/erp_desktop.py` a partir da raiz, deixe a janela simulada disponível, gere o CSV com `lote` e execute `desktop`. Evite usar teclado, mouse e área de transferência durante a execução. O PyAutoGUI opera teclado e mouse e aciona `Alt+PrintScreen`. O recurso nativo Windows/.NET lê a captura da área de transferência e salva o PNG. O módulo `pyperclip`, instalado transitivamente com PyAutoGUI, permite conferir textos copiados de campos e modais. Novas tentativas do desktop invalidam as capturas antigas da pasta de saída. Copie previamente as capturas que precisar preservar.

## Persistência, falhas e testes

`estado/estado.json` guarda o progresso de ERP, portal e e-mail. Retome com o mesmo ambiente, entradas e estado após interrupções. `tudo --limpar-estado` valida a configuração e as entradas exigidas antes de apagar o JSON local. Os registros dos simuladores permanecem. Limpar estado e reiniciar um simulador são operações distintas, com efeitos descritos no [PDD](docs/PDD.md).

`tudo` cria `estado/tudo_incompleto` sob a trava antes da pré-validação. Se configuração, dependência ou etapa falhar, a execução informa que as saídas disponíveis podem ser de uma execução anterior ou estar parciais. Uma execução completa remove o marcador. Essa identificação preserva os arquivos que a pré-validação encontrou. Cada etapa mantém suas próprias regras para saídas inválidas. ERP é ignorado se a etapa de faturas falhar. O e-mail integrado só roda depois que os cinco produtores concluem.

O comando `email` isolado é um pedido explícito para resumir os arquivos já existentes em `saida/`. Ele informa essa origem e, se houver marcador, avisa sobre saídas anteriores ou parciais. A validação dos contratos e a deduplicação continuam vigentes. Arquivos produzidos por comandos separados não têm um carimbo comum de origem. Antes de usar o e-mail isolado, confira que pertencem ao conjunto que deseja resumir.

O terminal mostra falhas de configuração, dependências e etapas. Os logs ficam em `saida/logs/robo.log`, com rotação de 1 MiB e três backups, e também saem no console. Por comando, `0` indica conclusão, `1` falha ou sucesso parcial, `2` erro de argumentos ou configuração e certos impedimentos de estado, e `130` interrupção detectada pela CLI.

A partir de `robo/`, execute a suíte local:

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
```

A suíte usa dados temporários e dublês dos serviços. A integração é verificada separadamente contra cópias isoladas dos simuladores.

## Decisões e limitações

Se o e-mail isolado for enviado enquanto existir o marcador de tentativa incompleta, o próprio corpo alerta o destinatário de que as saídas podem ser anteriores ou parciais. A deduplicação continua baseada nos resultados e nos destinatários.

O servidor simulado mantém lançamentos, protocolos e sessões em memória. Mesmo um reinício **sem** `--reset` preserva os arquivos de registro, mas perde esses índices. Na fiscalização, um comprovante passou de HTTP 200 a 404 no mesmo endereço. Confira o estado dos sistemas antes de retomar. O JSON local e os arquivos EML sobrevivem ao reinício.

| Decisão adotada | Alternativa descartada | Motivo |
|---|---|---|
| Módulos por etapa com orquestração em `main.py` | Script único com integrações carregadas na abertura | Permite testar regras isoladamente e executar e-mail sem carregar Selenium. |
| `Decimal` na normalização e no cálculo monetário | Calcular valores monetários apenas com `float` | Preserva a interpretação decimal e os centavos nos limiares, conversões e saídas. |
| JSON local com gravação atômica e trava de execução | Banco de dados dedicado | A escala dos simuladores e a execução local permitem guardar confirmações com pouca infraestrutura. |
| Fila com trabalhadores e backoff restrito | Uma thread por fatura ou reenvio indiscriminado | Limita a concorrência e evita repetir rejeições definitivas ou pedidos de resultado incerto. |
| Marcador simples da tentativa incompleta | Apagar todas as saídas na pré-validação ou versionar cada arquivo | Mantém evidências e permite identificar uma tentativa sem conclusão. |

- As capturas e a conferência por área de transferência dependem de uma sessão Windows disponível. Uma adaptação poderia usar `pyautogui.screenshot()` com Pillow em um ambiente que o tenha, depois de verificar enquadramento e proteção de dados nas capturas.
- O estado de ERP e portal registra confirmações locais. Restaurar ou reiniciar o remoto com perda de dados requer conciliação. Uma ampliação poderia consultar registros oficiais por identificador antes de confiar no estado recuperado.
- O marcador distingue uma tentativa incompleta, com granularidade da execução. Para exigir que cada arquivo venha da mesma rodada, seria preciso introduzir um manifesto com identificadores e hashes por saída.

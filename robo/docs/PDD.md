# PDD de Contas a Pagar da ContaFacil BPO

## Escopo e responsáveis

Entradas: lotes de pagamento, cadastro de fornecedores, catálogo público simulado e PDFs de faturas. Saídas: decisões de lote, catálogo, relatório Excel, lançamentos, aprovações e resumo. A operação registra exceções para Contas a Pagar. A gestão financeira define os limites e a matriz de aprovação, com validação dos responsáveis pelos controles internos.

## Matriz de viabilidade

O volume indica a carga observada na base simulada ou o subconjunto encaminhado. Estabilidade considera a interface e o comportamento do simulador.

| Etapa | Clareza das regras | Estrutura dos dados | Volume | Repetição | Estabilidade | Viabilidade e decisão |
|---|---|---|---|---|---|---|
| Receber e revisar entradas | Parcial, depende do remetente | CSV, XLSX e PDFs heterogêneos | 3 lotes, 15 PDFs | Por rodada | Arquivos podem faltar ou estar corrompidos | A entrada é disponibilizada por uma pessoa. O robô valida o que encontra. |
| Classificar lotes e consultar fornecedores | Alta, com prioridade definida | CSV e planilha cadastral | 19 linhas | Por linha | Alta com formato conhecido | Automatizar normalização, cadastro e alçadas. Encaminhar exceções. |
| Consultar catálogo | Alta para navegação e promoções | HTML em várias páginas | 27 produtos | Por página e item | Média, seleção depende do HTML | Automatizar apenas a área pública permitida pelo `robots.txt`. |
| Ler PDFs e calcular valores | Alta para três leiautes | Texto semiestruturado, faturas estrangeiras | 15 PDFs | Por fatura | Média, novos leiautes e PDFs ilegíveis exigem revisão | Automatizar Regex, cadastro e cotação. Encaminhar problemas de leitura e anomalias. |
| Lançar por API | Alta para campos e respostas | Excel e JSON | 12 faturas válidas | Por fatura | Média, `503` intencional | Automatizar com fila, backoff e estado por confirmação. |
| Lançar pagamentos no desktop | Alta nos campos, menor no foco | CSV e formulário legado | 7 aprovados na rodada padrão | Por pagamento | Baixa se a janela perder foco | Automatizar em sessão controlada. Uma pessoa prepara a sessão e avalia divergências. |
| Extrair e aprovar no portal | Alta para alçada e centros | Tabela paginada e formulário | 13 faturas na rodada padrão | Por fatura | Média, carregamento assíncrono e sessão | Automatizar Selenium para elegíveis. Encaminhar as demais e conciliar operações incertas. |
| Tratar exceções e divergências | Parcial, depende de comprovação | CSV, Excel, logs e registros remotos | Subconjunto variável | Por exceção | Depende da evidência disponível | Decisão humana quando há erro de cadastro, anomalia, autorização faltante ou resultado remoto desconhecido. |
| Comunicar resultados | Alta para métricas e anexo | CSV, XLSX e SMTP | Um resumo por conjunto de resultados e destinatários | Por execução | Média, pode faltar confirmação SMTP | Automatizar compilação e envio local. Conferir entrega incerta antes de reenviar. |

## AS-IS

1. Contas a Pagar recebe as cobranças, reúne os lotes e confere os dados de cada pagamento.
2. Consulta o cadastro pelo documento do fornecedor e confirma a categoria. Separa registros que ultrapassam os limites ou exigem correção. Pesquisa produtos e preços, identificando promoções.
3. Abre cada fatura, extrai identificação, datas, valor e contato. Consulta a cotação para moeda estrangeira e calcula o valor em reais.
4. Digita os lançamentos nos sistemas apropriados. Revisa as pendências do portal, seleciona o centro de custo, aprova conforme as permissões e guarda o protocolo.
5. Apura duplicidades, documentos com problema e divergências. Encaminha os casos para os responsáveis e comunica o resultado ao gestor, com uma planilha de apoio.

## TO-BE

| Fluxo | Entradas e sistema | Transformação e saída | Intervenção |
|---|---|---|---|
| `tudo / lote` | CSV com `;` e cadastro XLSX | Normaliza os campos, classifica em ordem e escreve `lote_resultado.csv`. | Revisar auditoria e corrigir entradas rejeitadas. |
| `tudo / catalogo` | HTTP público do simulador | Lê `robots.txt`, respeita pausas, segue próximas páginas e salva `catalogo.csv` por SKU. | Investigar mudanças de estrutura, falhas de acesso e indisponibilidade. |
| `tudo / faturas` | PDFs, cadastro e API de cotação | Regex extrai os campos. Duas consultas em paralelo obtêm as cotações. Gera `relatorio_faturas.xlsx` em quatro abas. | Tratar pendências e revisar anomalias. |
| `tudo / erp` | Aba `faturas` e API de lançamentos | Produz tarefas para a fila, envia JSON e guarda confirmações. Gera `lancamentos_erp.csv`. | Conciliar status desconhecido ou confirmação divergente. |
| `tudo / portal` | Portal e parâmetros de alçada e RA | Login, extração paginada e aprovação elegível. Confirma centro de custo e protocolo. Gera os dois CSVs do portal. | Tratar faturas acima dos limites, categoria sem centro e resultados que requerem conciliação. |
| `tudo / email` | Cinco CSVs, XLSX e SMTP de testes | Valida formatos, compõe contagens e envia XLSX. O fluxo só chega aqui se todos os produtores concluírem. | Conferir mensagens capturadas quando a entrega for incerta. |
| `desktop` separado | `lote_resultado.csv` e ERP legado em sessão Windows | Opera apenas linhas aprovadas, confere a resposta do formulário e salva evidências antes/depois. | Disponibilizar sessão e janela exclusiva. Examinar erros ou ausência de confirmação. |

## Regras de negócio

- **Lotes.** Valor vazio, inválido ou não positivo gera `ERRO_CRITICO`, interrompe aquele lote e marca seu restante como `NAO_PROCESSADO`. O próximo lote continua. CNPJ com dígitos verificadores inválidos gera `REJEITADO_CADASTRO`. A alçada geral é avaliada antes da de Marketing. Valor acima do limite aplicável gera `AUDITORIA`. Igualdade com o limite permite aprovação, desde que as demais regras passem. CNPJ válido sem entrada no cadastro não recebe a regra de Marketing.
- **PDFs.** PDF ilegível, campo obrigatório ausente e fornecedor não cadastrado seguem para `pendencias`. Documentos legíveis com número duplicado, vencimento anterior à emissão ou valor convertido acima da alçada aparecem também em `anomalias` e continuam em `faturas`. O relatório aceita anomalias cumulativas. BRL usa fator 1. USD/EUR usam o `bid`, multiplicação decimal e arredondamento a duas casas decimais.
- **Portal.** Aprova até a alçada geral e até o teto do simulador de R$ 10.000. A regra específica de Marketing pertence ao lote. Centros: Tecnologia CC-100, Limpeza CC-200, Logística CC-300, Escritório CC-400 e Marketing CC-500. O portal exige uma observação com o RA. Faturas fora das regras aplicáveis ficam `AGUARDANDO_HUMANO` quando o comando consegue registrar esse encaminhamento.
- **Duplicidade.** O desktop reconhece a indicação de duplicidade do ERP em conjunto com o identificador. No ERP por API, `409` confirma que o número já existe. No portal, a decisão persistida preserva centro e protocolo. E-mail com resumo equivalente e destino igual reutiliza a confirmação anterior. Alterações nos dados exigem reavaliar a equivalência ou conciliar.
- **Falhas técnicas.** Arquivo sem acesso, erro de autenticação, rede, `503`, erro de cotação e sessão expirada são falhas de operação. No ERP, `401` e `400` são definitivos. `503` e erros de conexão elegíveis têm backoff limitado. Uma requisição que pode ter chegado ao serviço, mas perdeu a resposta, é tratada como incerta. O fluxo pode continuar etapas independentes e bloqueia consumidores quando seus produtores falham.

## Sistemas, credenciais e acesso

Portal e APIs usam os endereços do simulador original. Portal exige usuário e senha. ERP API usa Bearer. Catálogo e cotação são públicos no simulador. SMTP captura mensagens localmente, porta 1025 e sem TLS por padrão, com par opcional de usuário e senha. O desktop usa a janela simulada, sem login na base fornecida. As credenciais são lidas do ambiente ou de `robo/.env` local, ignorado pelo Git. Preserve o `.env.example` sem valores reais. O console e os logs mascaram valores sensíveis reconhecidos. Os relatórios e registros podem conter dados do exercício, portanto mantenha-os no ambiente controlado.

## Controles, riscos e retomada

O servidor original não reconstitui seus índices em memória a partir dos arquivos JSONL quando inicia. Mesmo sem apagar os registros, o mesmo protocolo pode deixar de abrir. A API ERP também pode aceitar novamente um lançamento que constava do registro anterior. Os EML permanecem em disco. O estado local evita repetir o envio confirmado, mas sua confirmação histórica não comprova que o objeto remoto ainda existe. A equipe deve confrontar o histórico com o sistema antes de qualquer limpeza. Uma categoria sem centro de custo válido é uma falha de processamento que exige conciliação, distinta do encaminhamento por alçada.

A gestão financeira determina os limites e quem pode alterá-los. Em uma empresa real, separar criação de fornecedor, lançamento, aprovação e liberação de pagamento reduz fraude e erro. Uma única identidade de robô com direito de lançar e aprovar pode transformar uma fatura incorreta em compromisso autorizado sem conferência independente. Controles recomendados incluem identidades de menor privilégio por função, aprovação humana para exceções, trilha de auditoria independente, dupla aprovação para casos de risco e conciliação periódica entre documentos e sistemas.

ERP, portal e SMTP guardam intenção e confirmação onde a operação pode gerar duplicidade. O JSON é travado e cada confirmação é persistida de modo atômico no estado local. Se houver interrupção entre envio e confirmação local, o item incerto exige conciliação com o registro do simulador. Antes de reenviar, a operação deve conferir número, valores e ID do ERP, protocolo e centro do portal ou mensagem capturada pelo SMTP, conforme o caso.

Exemplo: o JSON marca uma fatura como concluída com ID do ERP. Se os registros do simulador forem apagados e o servidor voltar na mesma URL, o robô pode usar esse estado e escrever `JA_LANCADO` com zero tentativas, embora a fatura esteja ausente do registro remoto. Reiniciar preservando os registros é diferente de iniciar com `--reset` ou trocar a base. Compare registros e estado. Se a base for uma cópia nova, use um estado independente. Se a divergência afetar uma base existente, reconcilie antes de limpar o estado ou repetir operações.

`tudo --limpar-estado` apaga o JSON local depois das verificações de entrada. Preserva os registros do ERP, do portal e do SMTP. Se os sistemas estiverem preenchidos, a API ERP pode devolver `409`. O portal pode perder a associação local com aprovações anteriores e o e-mail pode voltar a ser elegível para envio. Preserve o histórico para investigar antes de usar a limpeza.

Após falha ou interrupção, o marcador `estado/tudo_incompleto` distingue a tentativa incompleta. O comando isolado `email` trabalha com os arquivos que já existem e avisa sobre o marcador. A equipe deve verificar a procedência desses arquivos antes de pedir um resumo fora de `tudo`.

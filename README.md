# fiscal-dispatcher

Consumidor da outbox de NFS-e da InovaFiscal. O serviço consulta os trabalhos duráveis no Neon e pede ao gateway que execute a operação já reservada. Reinícios não apagam a fila.

## Componentes

- **Consumidor Python:** roda como App no projeto `fiscal` do EasyPanel.
- **Migração SQL:** reaproveita `tb_fiscal_outbox`, acrescenta leases e funções privadas. Aplica-se ao banco fiscal existente, depois das migrações 013–017 do `fiscal_vps`.
- **Extensão do gateway:** `Dockerfile.gateway` acrescenta as rotas privadas de aceitação e execução à imagem operacional NFS-e. A imagem base continua sendo a do próprio gateway.
- **Ponte Cloudflare:** `integrations/cloudflare/` contém a integração que resolve o A1 no cofre e encaminha material transitório ao gateway. O consumidor nunca recebe o certificado.

O recorte da versão 0.1 é emissão comum de NFS-e Nacional direta em **homologação**. Substituição, ACBr assíncrono e produção não são habilitados por esse recurso.

## Uso pela integração

Na URL NFS-e atual, acrescentar a opção e uma chave estável:

```http
POST /nfse/dps
Authorization: Bearer <access_token>
Idempotency-Key: pedido-123
Prefer: respond-async
Content-Type: application/json
```

O corpo continua no formato fiscal atual. Se houver `referencia`, ela deve ser igual à chave. A API responde `202`, ID e `Location` **somente após o commit**. Isso confirma o recebimento durável, não a autorização da nota.

Consultar `GET /nfse/{id}` para obter situação fiscal e `processamento`: `aguardando_execucao`, `em_execucao`, `consultando_resultado`, `recuperando_documentos`, `requer_revisao` ou `concluido`. XML/PDF continuam nas rotas atuais. O modo síncrono legado continua disponível sem o cabeçalho `Prefer`.

Na primeira versão, o modo assíncrono exige OAuth ou token de integração e ativação por conta no gateway. A sessão do portal, sozinha, não habilita esse modo.

## Garantias e limites

- Operação, snapshot, número e tarefa são gravados na mesma transação.
- Idempotência considera conta, emitente, ambiente e conteúdo. Repetir conteúdo diferente com a mesma chave é conflito.
- Uma reserva vencida não permite ao consumidor antigo iniciar o envio ou concluir a tentativa de outro.
- Antes do POST fiscal, a DPS assinada é persistida com chave por hash. Um consumidor atrasado não sobrescreve a DPS de outra tentativa.
- Após registrar a possibilidade de envio, nenhuma retomada faz POST automaticamente: consulta a DPS/chave e confere empresa, tomador e valor.
- Autorização e conclusão do trabalho são registradas com fencing. Falha de documento não desfaz autorização.
- Após dez tentativas sem resolução, o item fica em `dead_letter`, visível como revisão. Não há reenvio automático cego nem geração de outro número.
- Trabalho aceito não expira por causa da limpeza de operações antigas.
- O consumidor usa papel de banco dedicado, com funções de claim/release e sem leitura de tabelas ou permissão de emissão arbitrária.
- Nenhum trabalho histórico é enfileirado pela migração.

## Configuração do consumidor

Usar `.env.example` como referência; segredos ficam no ambiente do EasyPanel.

| Variável | Finalidade |
| --- | --- |
| `DATABASE_URL` | Conexão do papel dedicado com associação a `fiscal_dispatcher_runtime` |
| `DISPATCH_EXECUTE_URL` | HTTPS da rota privada `/v1/internal/nfse-dispatch` no Worker central |
| `DISPATCH_SERVICE_TOKEN` | Segredo aleatório dedicado, também configurado como `FISCAL_DISPATCHER_TOKEN` no Worker |
| `FISCAL_ENVIRONMENT` | `homologacao` |
| `DISPATCH_POLL_SECONDS` | Intervalo ocioso; padrão 2 segundos |
| `DISPATCH_LEASE_SECONDS` | Reserva de execução; padrão 180 segundos |
| `DISPATCH_TIMEOUT_SECONDS` | Limite da chamada do consumidor; padrão 110 segundos |

O consumidor é sequencial nesta versão e distribui reivindicações entre contas. Uma fila grande exige acompanhamento de idade, capacidade e limites do autorizador. Polling não é promessa de latência de autorização.

`GET /health` e `/ready` na porta interna 8080 não devolvem segredos. Não é necessário criar domínio público nem publicar essa porta no host. O healthcheck do Docker verifica `/ready`.

No gateway, usar `FISCAL_GATEWAY_APP=fiscal_dispatcher.gateway_app:app`, `NFSE_ASYNC_ENABLED=true` e `NFSE_ASYNC_TENANTS` com IDs de contas separados por vírgula. `*` permite todas as contas que cumpram as verificações de acesso e escopo.

## EasyPanel e atualização

Serviço App `fiscal/fiscal-dispatcher`, fonte GitHub `tessiomoreira/fiscal-dispatcher`, branch `main`, build path `/`, builder Dockerfile.

O deploy automático roda no GitHub Actions somente em push da `main`, depois da CI. Como o painel não tem token global do GitHub, a Action aciona o deploy do EasyPanel por SSH com chave exclusiva, usuário sem sudo/Docker e comando forçado que só chama o trigger deste serviço no loopback da VPS. A chave não dá shell, terminal nem encaminhamento de portas. O host SSH é verificado por chave fixada. Nenhuma chave administrativa do EasyPanel fica no GitHub.

A migração é aplicada por operador após testes, nunca automaticamente ao iniciar o consumidor. A integração de gateway/Workers tem instalação própria; alterar o consumidor na `main` não atualiza silenciosamente os motores fiscais.

Rollback: impedir novas aceitações assíncronas e manter uma versão compatível para drenar trabalhos aceitos. Se necessário, pausar o consumidor e preservar a fila até corrigir. Não apagar a outbox nem enviar seus trabalhos ao fluxo legado como fallback.

## Testes

```bash
pip install '.[test]'
pytest -q tests/test_runner.py
```

Testes SQL precisam de **cópia isolada do schema fiscal** com a migração aplicada:

```bash
DISPATCH_TEST_DATABASE_URL_FILE=/caminho/privado/url pytest -q tests/test_database_integration.py
```

Eles criam contas sintéticas nessa cópia, injetam falhas e exercitam transações/concorrência. Nunca apontar esse teste para o banco operacional. A CI pública executa testes do consumidor e build; a prova de SQL usa ambiente isolado explicitamente configurado.

Testes de integração com o motor e os Workers ficam junto da integração fiscal. Homologação fiscal e validação de produção são etapas distintas de testes com serviços simulados.

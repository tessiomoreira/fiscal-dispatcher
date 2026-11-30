# Implantação de homologação — 30/11/2026

- Repositório: `tessiomoreira/fiscal-dispatcher`, consumidor 0.1.2.
- Serviço: App `fiscal/fiscal-dispatcher` no EasyPanel, uma réplica, porta 8080 interna.
- Destino: `https://api-homologacao.inovafiscal.com/v1/internal/nfse-dispatch`.
- Banco: projeto Neon fiscal, branch compartilhada `production`; consumidor limitado a homologação pelas funções SQL e pela configuração do processo.
- Ativação: uma conta piloto no gateway, emissão comum por NFS-e Nacional direta, somente mediante `Prefer: respond-async` e chave de idempotência.
- Integração no sistema fiscal: PR https://github.com/tessiomoreira/fiscal-nfce/pull/35.

## Evidências

Os 28 testes do pacote passaram: 14 do consumidor, sete da extensão do gateway e sete de SQL em cópia isolada do banco. A CI pública executa os testes do consumidor e o build Docker; não recebe credenciais do banco operacional.

O consumidor 0.1.2 apresentou `/ready` 200 na VPS e consultou o banco com o papel dedicado. Uma chamada do próprio consumidor, dentro do container, alcançou a ponte pública com UUIDs inexistentes e recebeu a rejeição esperada de reserva inválida. Nenhuma tarefa foi inserida por essa prova.

O gateway NFS-e de homologação apresentou `/ready` 200 com os motores configurados. A ponte rejeitou acesso sem credencial com 401. As migrações não enfileiraram operações históricas.

Não houve emissão de nota nesta implantação. A autorização real de uma nova nota piloto e a validação fiscal completa ainda precisam ser observadas antes de ampliar o uso.

## Operação e retorno

Verificar o job de deploy no Actions e, depois, a conclusão do build e a saúde no EasyPanel. A resposta do trigger confirma somente a solicitação do deploy.

Para interromper novas aceitações, desabilitar a opção assíncrona no gateway. Preservar a outbox e os artefatos; manter consumidor compatível para drenar os trabalhos ou pausá-lo até corrigir. Não encaminhar trabalhos já aceitos ao modo síncrono nem liberar novo POST fiscal para tarefas com possibilidade de envio registrada.

A configuração anterior do gateway foi preservada em backup privado na VPS. Não reativar o workflow legado `Deploy fiscal gateways to VPS` sem adaptá-lo ao projeto atual do EasyPanel: ele continua desativado e aponta para a antiga stack de `/opt/fiscal-nfce`.

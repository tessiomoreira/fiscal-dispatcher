# Deploy automático

A Action da `main` só aciona o EasyPanel depois dos testes e do build. Ela usa os secrets `DEPLOY_SSH_KEY` e `DEPLOY_KNOWN_HOSTS` deste repositório.

Na VPS, o usuário `fiscal-dispatcher-deploy` não tem sudo nem associação ao grupo Docker. Seu `authorized_keys` usa `command="/usr/local/sbin/fiscal-dispatcher-trigger",restrict`, com a chave pública exclusiva desta automação. O script é propriedade de root e não interpreta argumentos nem `SSH_ORIGINAL_COMMAND`.

O script lê `/etc/fiscal-dispatcher-deploy/trigger.curl`, arquivo restrito que contém somente o trigger do serviço `fiscal/fiscal-dispatcher`, em `127.0.0.1:3000`. A chave de API administrativa temporária do painel não é usada nem guardada na automação.

O deploy gera uma ação no EasyPanel. Verifique o resultado do build e a saúde do container no painel. A confirmação do pedido de deploy pela Action não substitui a verificação do runtime.

Para desativar: remover a chave pública autorizada desse usuário e os dois secrets do repositório, ou desabilitar o job de deploy. Preservar a outbox e tratar os trabalhos já aceitos antes de desligar o consumidor.

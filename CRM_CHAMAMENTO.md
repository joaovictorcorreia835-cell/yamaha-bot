# API interna CRM de Revisões

Integração com o módulo do Pós-Vendas Motoshow. Autenticação via Bearer token compartilhado entre servidores (mínimo 32 caracteres); sem token válido, todas as rotas novas recusam acesso. Nunca publicar o token em fontes ou clientes.

## Configuração

- `CRM_CHAMAMENTO_TOKEN`: valor aleatório, igual ao configurado no Pós-Vendas.
- `CRM_CHAMAMENTO_UNIDADES`: cidades aprovadas separadas por vírgula. Padrão: Parauapebas.
- `CRM_CHAMAMENTO_ATIVO=false`: padrão desligado. Habilitar somente após backup e homologação; requer também `MENSAGENS_BOT_ATIVAS=true` e as credenciais Z-API existentes.
- Gunicorn carrega `gunicorn.conf.py` e inicia o worker isolado após o fork. O modo `python app.py` também o inicia. Não inicia o worker no import do módulo.
- Desligue o script legado de revisão e outras campanhas paralelas antes de ativar. O novo worker não altera o fluxo de agendamento. A recuperação proativa legada fica suspensa se a flag do CRM estiver ativa.
- A aplicação cria quatro tabelas aditivas no banco do Bot, junto a `criar_banco()`; faça backup e teste PostgreSQL de homologação antes de disponibilizar disparos reais.

## API

GET `/api/crm-revisoes/campanhas`: lista de até 100 campanhas, unidades e estado da integração.  
POST `/api/crm-revisoes/campanhas`: cria rascunho por UUID; nome, unidade, operador, autorizado=true e contatos (nome, telefone, modelo, periodo, cidade opcional).  
GET `/api/crm-revisoes/campanhas/<uuid>`: detalhes e status.  
POST `/api/crm-revisoes/campanhas/<uuid>/acao`: iniciar (confirmado=true), pausar ou cancelar. A ativação é recusada se as chaves de operação não estão liberadas.

Fila serializada por controle persistido, intervalo mínimo de 90 s, lote de 25 tentativas e pausa de 30 min. Horário: seg–sáb 08h–18h, Brasília. Um lembrete após 90 min sem resposta; descadastro e contatos recentes/ativos não recebem novo chamamento. Tentativa sem aceite/ID fica INCERTO e não é repetida automaticamente. Uma requisição ao provedor em andamento pode terminar após pausa/cancelamento.

Os retornos entram pelo webhook já existente, após as verificações de grupo, evento próprio e duplicidade. AGENDAR e CONSULTOR seguem o fluxo normal do Bot. SAIR para números da base registra descadastro; isso bloqueia futuras campanhas do CRM, não o atendimento solicitado pelo cliente. O vínculo ao agendamento exige intenção explícita, telefone, cidade, modelo e janela de 30 dias. Datas e status do agendamento são consultados do banco existente; não há conciliação de fatura/OS.

Teste local: `PYTHONPATH=. python -m pytest -q tests/test_crm_chamamento.py` (SQLite temporário, remetente simulado).

import os
import uuid
from datetime import datetime, timedelta
from unittest.mock import Mock
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import pytest
import crm_chamamento as crm
from database import Base, AgendamentoRevisao


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///' + str(tmp_path / 'crm.db'))
    Session = sessionmaker(bind=engine, autoflush=False)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(crm, 'SessionLocal', Session)
    for chave, valor in {'CRM_CHAMAMENTO_TOKEN': 'test-token-' + 'x'*40,
                          'CRM_CHAMAMENTO_ATIVO': 'true', 'MENSAGENS_BOT_ATIVAS': 'true',
                          'ZAPI_INSTANCE_ID': 'fake', 'ZAPI_TOKEN': 'fake', 'ZAPI_CLIENT_TOKEN': 'fake',
                          'CRM_CHAMAMENTO_UNIDADES': 'Parauapebas'}.items():
        monkeypatch.setenv(chave, valor)
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(crm.bp)
    cli = app.test_client()
    headers = {'Authorization': 'Bearer ' + os.environ['CRM_CHAMAMENTO_TOKEN']}
    yield cli, headers, Session
    engine.dispose()


BASE = '/api/crm-revisoes'
MONDAY = datetime(2026, 12, 14, 9)
def criar(ctx, fone='94999990001', **overrides):
    cli, h, _ = ctx
    dado = dict(id=str(uuid.uuid4()), nome='Piloto', unidade='Parauapebas', operador='admin', autorizado=True,
                contatos=[dict(nome='Cliente teste', telefone=fone, modelo='FAZER 250', periodo='1.000 km')])
    dado.update(overrides)
    resposta = cli.post(BASE+'/campanhas', json=dado, headers=h)
    return resposta, dado['id']


def ativar(ctx, ident):
    cli, h, _ = ctx
    return cli.post(BASE+f'/campanhas/{ident}/acao', json={'acao':'iniciar','confirmado':True}, headers=h)


def tick(send, agora=MONDAY, ocupado=lambda _:False):
    return crm.processar_proximo(send, ocupado, lambda:True, agora=agora, local=MONDAY)


def detalhe(ctx, ident):
    cli,h,_ = ctx
    return cli.get(BASE+f'/campanhas/{ident}',headers=h).get_json()['campanha']


def test_api_auth_rascunho_confirmacao(ctx, monkeypatch):
    cli,h,_ = ctx
    assert cli.get(BASE+'/campanhas').status_code == 401
    assert cli.get(BASE+'/campanhas',headers={'Authorization':'Bearer incorreto'}).status_code == 401
    assert criar(ctx, autorizado=False)[0].status_code == 400
    assert criar(ctx, unidade='Outra cidade')[0].status_code == 400
    assert criar(ctx, fone='123')[0].status_code == 400
    r, ident = criar(ctx)
    assert r.status_code == 201
    sender = Mock(return_value=(True, {}, 'id1'))
    assert not tick(sender)
    sender.assert_not_called()
    assert cli.post(BASE+f'/campanhas/{ident}/acao', json={'acao':'iniciar'}, headers=h).status_code == 409
    monkeypatch.setenv('CRM_CHAMAMENTO_ATIVO','false')
    assert ativar(ctx,ident).status_code == 409
    assert not tick(sender)


def test_envio_followup_unico_e_intervalo(ctx):
    r,id1 = criar(ctx)
    r,id2 = criar(ctx,'94999990002')
    assert ativar(ctx,id1).status_code == 200
    assert ativar(ctx,id2).status_code == 200
    sender = Mock(return_value=(True, {}, 'id-zapi'))
    assert tick(sender)
    assert not tick(sender, MONDAY+timedelta(seconds=89))
    assert tick(sender, MONDAY+timedelta(seconds=90))
    assert tick(sender, MONDAY+timedelta(minutes=90))
    assert tick(sender, MONDAY+timedelta(minutes=92))
    assert not tick(sender, MONDAY+timedelta(minutes=94))
    assert sender.call_count == 4
    assert detalhe(ctx,id1)['followups'] == 1
    assert detalhe(ctx,id2)['followups'] == 1
    assert detalhe(ctx,id1)['status'] == 'CONCLUIDA'


def test_retorno_descadastro_e_agendamento(ctx):
    r,ident = criar(ctx)
    ativar(ctx,ident)
    sender = Mock(return_value=(True, {}, 'id'))
    assert tick(sender)
    crm.registrar_retorno('94999990001','AGENDAR', MONDAY+timedelta(minutes=5))
    _,_,Session = ctx
    with Session() as db:
        ag = AgendamentoRevisao(telefone='5594999990001', cidade='Parauapebas', modelo='FAZER 250',
            status='AGENDADO', protocolo='TESTE-1', criado_em=MONDAY+timedelta(minutes=10))
        db.add(ag); db.commit(); db.refresh(ag); crm.registrar_agendamento(ag)
    assert detalhe(ctx,ident)['agendados'] == 1
    assert detalhe(ctx,ident)['respondidos'] == 1
    assert not tick(sender,MONDAY+timedelta(minutes=95))
    assert crm.registrar_retorno('94999990001','SAIR',MONDAY+timedelta(minutes=96)) == 'SAIR'
    _,novo = criar(ctx)
    ativar(ctx,novo)
    assert not tick(sender,MONDAY+timedelta(minutes=100))
    assert detalhe(ctx,novo)['estados']['BLOQUEADO'] == 1
    assert sender.call_count == 1


def test_pausa_cancelamento_e_incerteza(ctx):
    cli,h,_ = ctx
    _,ident = criar(ctx)
    ativar(ctx,ident)
    cli.post(BASE+f'/campanhas/{ident}/acao',json={'acao':'pausar'},headers=h)
    sender=Mock(return_value=(False, {}, ''))
    assert not tick(sender)
    sender.assert_not_called()
    ativar(ctx,ident)
    assert not tick(sender,MONDAY+timedelta(seconds=90))
    assert detalhe(ctx,ident)['estados']['INCERTO'] == 1
    assert not tick(sender,MONDAY+timedelta(hours=2))
    assert sender.call_count == 1
    _,outro=criar(ctx,'94999990003')
    ativar(ctx,outro)
    cli.post(BASE+f'/campanhas/{outro}/acao',json={'acao':'cancelar'},headers=h)
    assert detalhe(ctx,outro)['estados']['CANCELADO'] == 1


def test_sem_envio_duplicado_e_atendimento(ctx):
    _,a=criar(ctx)
    _,b=criar(ctx)
    _,c=criar(ctx,'94999990005')
    ativar(ctx,a);ativar(ctx,b);ativar(ctx,c)
    sender=Mock(return_value=(True, {}, 'id'))
    assert tick(sender)
    assert not tick(sender,MONDAY+timedelta(seconds=91))
    assert not tick(sender,MONDAY+timedelta(seconds=182),ocupado=lambda _:True)
    assert detalhe(ctx,b)['estados']['BLOQUEADO']==1
    assert detalhe(ctx,c)['estados']['BLOQUEADO']==1
    assert sender.call_count==1


def test_horario_e_optout_sem_campanha(ctx):
    assert not crm.horario_permitido(datetime(2026,12,13,9))
    assert not crm.horario_permitido(datetime(2026,12,14,18))
    assert crm.registrar_retorno('94999990001','SAIR') is None

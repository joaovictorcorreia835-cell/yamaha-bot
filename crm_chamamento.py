"""Fila persistente de chamamento. O Yamaha Bot é o único remetente."""
import hmac
import os
import re
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, jsonify, request
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, UniqueConstraint, and_, or_
from sqlalchemy.exc import IntegrityError
from database import Base, SessionLocal, AgendamentoRevisao, Disparo

bp = Blueprint("crm_chamamento_api", __name__, url_prefix="/api/crm-revisoes")
MAX_CLIENTES = 500
COOLDOWN = timedelta(days=30)
FOLLOWUP = timedelta(minutes=90)
OPTOUT = {"SAIR", "PARAR", "DESCADASTRAR", "CANCELAR CHAMAMENTO", "STOP", "NAO QUERO RECEBER MENSAGENS"}
ATIVOS = {"AGENDADO", "CONFIRMADO", "REAGENDADO"}
FINALIZADOS = {"FINALIZADO", "CONCLUIDO", "REALIZADO"}
_lock = threading.Lock()
_started = False


class Campanha(Base):
    __tablename__ = "crm_revisao_campanhas"
    id = Column(String(36), primary_key=True)
    nome = Column(String(120), nullable=False)
    unidade = Column(String(100), nullable=False, index=True)
    operador = Column(String(80), nullable=False)
    status = Column(String(20), nullable=False, default="RASCUNHO", index=True)
    criado_em = Column(DateTime, nullable=False, default=datetime.now)
    atualizado_em = Column(DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)


class Contato(Base):
    __tablename__ = "crm_revisao_contatos"
    __table_args__ = (UniqueConstraint("campanha_id", "telefone"),)
    id = Column(Integer, primary_key=True)
    campanha_id = Column(String(36), ForeignKey(Campanha.id), nullable=False, index=True)
    nome = Column(String(160), nullable=False)
    telefone = Column(String(13), nullable=False, index=True)
    modelo = Column(String(100), nullable=False)
    periodo = Column(String(80), nullable=False)
    status = Column(String(20), nullable=False, default="PENDENTE", index=True)
    motivo = Column(String(100), nullable=False, default="")
    tentativa_em = Column(DateTime)
    enviado_em = Column(DateTime)
    provedor_id = Column(String(120))
    resposta_em = Column(DateTime)
    retorno = Column(String(20))
    followup = Column(String(20), nullable=False, default="PENDENTE")
    followup_tentativa_em = Column(DateTime)
    followup_em = Column(DateTime)
    agendamento_id = Column(Integer, unique=True)


class Descadastro(Base):
    __tablename__ = "crm_revisao_descadastros"
    telefone = Column(String(13), primary_key=True)
    criado_em = Column(DateTime, nullable=False, default=datetime.now)


class Ritmo(Base):
    __tablename__ = "crm_revisao_ritmo"
    id = Column(Integer, primary_key=True)
    proximo_em = Column(DateTime, nullable=False)
    lote = Column(Integer, nullable=False, default=0)


def normalizar(valor):
    return " ".join("".join(c for c in unicodedata.normalize("NFKD", str(valor or ""))
                            if not unicodedata.combining(c)).upper().split())


def unidade_chave(valor):
    return normalizar(valor).removeprefix("MOTOSHOW ")


def telefone_normalizado(valor):
    numero = re.sub(r"\D", "", str(valor or ""))
    if len(numero) in (10, 11):
        numero = "55" + numero
    return numero if re.fullmatch(r"55[1-9][0-9][2-9][0-9]{7,8}", numero) else ""


def unidades():
    return [n.strip() for n in os.getenv("CRM_CHAMAMENTO_UNIDADES", "Parauapebas").split(",") if n.strip()]


def liberado():
    return os.getenv("CRM_CHAMAMENTO_ATIVO", "").lower() == "true"


def operacao_habilitada():
    return (liberado() and token_configurado()
            and os.getenv("MENSAGENS_BOT_ATIVAS", "").lower() in ("true", "1", "sim", "yes", "on")
            and all(os.getenv(k, "").strip() for k in ("ZAPI_INSTANCE_ID", "ZAPI_TOKEN", "ZAPI_CLIENT_TOKEN")))


def token_configurado():
    return len(os.getenv("CRM_CHAMAMENTO_TOKEN", "")) >= 32


def horario_permitido(agora=None):
    local = agora or datetime.now(ZoneInfo("America/Sao_Paulo"))
    return local.weekday() < 6 and 8 <= local.hour < 18


def iso(data):
    return data.isoformat(timespec="seconds") if data else None


def texto_mensagem(c, unidade, followup=False):
    saudacao = f"Olá, {c.nome.split()[0].title()}! Aqui é da Motoshow Yamaha, {unidade}."
    if followup:
        corpo = f"Passando para saber se deseja agendar a revisão de {c.periodo} da sua {c.modelo}."
    else:
        corpo = f"Sua {c.modelo} está na lista de chamamento para a revisão de {c.periodo}. Podemos ajudar a agendar?"
    return f"{saudacao}\n\n{corpo}\n\nResponda AGENDAR para marcar a revisão ou CONSULTOR para falar com nossa equipe.\nSe não desejar receber chamamentos, responda SAIR."


@bp.before_request
def autenticar():
    esperado = os.getenv("CRM_CHAMAMENTO_TOKEN", "")
    recebido = request.headers.get("Authorization", "")
    if not token_configurado() or not hmac.compare_digest(recebido.encode(), ("Bearer " + esperado).encode()):
        abort(401)


@bp.after_request
def sem_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def resumo(db, campanha):
    contatos = db.query(Contato).filter_by(campanha_id=campanha.id).all()
    ids = [c.agendamento_id for c in contatos if c.agendamento_id]
    ags = {ag.id: ag for ag in db.query(AgendamentoRevisao).filter(AgendamentoRevisao.id.in_(ids)).all()} if ids else {}
    estados = {}
    for c in contatos:
        estados[c.status] = estados.get(c.status, 0) + 1
    respondidos = sum(bool(c.resposta_em) for c in contatos)
    agendados = sum(normalizar(ag.status) in ATIVOS | FINALIZADOS for ag in ags.values())
    realizados = sum(normalizar(ag.status) in FINALIZADOS for ag in ags.values())
    return dict(id=campanha.id, nome=campanha.nome, unidade=campanha.unidade,
                operador=campanha.operador, status=campanha.status, criado_em=iso(campanha.criado_em),
                total=len(contatos), estados=estados, enviados=sum(bool(c.enviado_em) for c in contatos),
                respondidos=respondidos, agendados=agendados, realizados=realizados,
                followups=sum(bool(c.followup_em) for c in contatos)), contatos, ags


@bp.get("/campanhas")
def listar():
    with SessionLocal() as db:
        query = db.query(Campanha)
        unidade = request.args.get("unidade", "")
        if unidade:
            query = query.filter(Campanha.unidade == unidade)
        campanhas = query.order_by(Campanha.criado_em.desc()).limit(100).all()
        return jsonify(campanhas=[resumo(db, c)[0] for c in campanhas],
                       unidades=unidades(), disparos_liberados=operacao_habilitada(),
                       horario="Segunda a sábado, 08h às 18h (Brasília)")


def campo(valor, maximo):
    if not isinstance(valor, str):
        raise ValueError("Campo inválido.")
    valor = " ".join(valor.split())
    if not valor or len(valor) > maximo:
        raise ValueError(f"Campo obrigatório, até {maximo} caracteres.")
    return valor


@bp.post("/campanhas")
def criar():
    if request.content_length and request.content_length > 600_000:
        return jsonify(erro="Arquivo muito grande."), 413
    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return jsonify(erro="Dados inválidos."), 400
    try:
        ident = str(uuid.UUID(dados.get("id", "")))
        nome = campo(dados.get("nome"), 120)
        operador = campo(dados.get("operador"), 80)
        unidade = next((u for u in unidades() if unidade_chave(u) == unidade_chave(dados.get("unidade"))), None)
        if not unidade:
            raise ValueError("Unidade não habilitada no Yamaha Bot.")
        if dados.get("autorizado") is not True:
            raise ValueError("Confirme que os clientes autorizaram o contato.")
        linhas = dados.get("contatos")
        if not isinstance(linhas, list) or not 1 <= len(linhas) <= MAX_CLIENTES:
            raise ValueError(f"Importe de 1 a {MAX_CLIENTES} clientes.")
        vistos = set()
        contatos = []
        for i, linha in enumerate(linhas, 2):
            try:
                if not isinstance(linha, dict):
                    raise ValueError("Linha inválida.")
                fone = telefone_normalizado(linha.get("telefone"))
                if not fone:
                    raise ValueError("Telefone brasileiro inválido.")
                if fone in vistos:
                    raise ValueError("Telefone duplicado; mantenha somente uma revisão por número.")
                if linha.get("cidade") and unidade_chave(linha["cidade"]) != unidade_chave(unidade):
                    raise ValueError("Cidade diferente da unidade da campanha.")
                vistos.add(fone)
                contatos.append(Contato(campanha_id=ident, telefone=fone,
                                        nome=campo(linha.get("nome"), 160),
                                        modelo=campo(linha.get("modelo"), 100),
                                        periodo=campo(linha.get("periodo"), 80)))
            except ValueError as e:
                raise ValueError(f"Linha {i}: {e}") from e
    except (ValueError, TypeError, AttributeError) as e:
        return jsonify(erro=str(e) or "Importação inválida."), 400
    with SessionLocal() as db:
        anterior = db.get(Campanha, ident)
        if anterior:
            return jsonify(id=ident, status=anterior.status), 200
        campanha = Campanha(id=ident, nome=nome, unidade=unidade, operador=operador)
        try:
            db.add(campanha)
            db.flush()
            db.add_all(contatos)
            db.commit()
        except IntegrityError:
            db.rollback()
            if db.get(Campanha, ident):
                return jsonify(id=ident), 200
            raise
    return jsonify(id=ident, status="RASCUNHO"), 201


@bp.get("/campanhas/<ident>")
def detalhe(ident):
    with SessionLocal() as db:
        campanha = db.get(Campanha, ident)
        if not campanha:
            abort(404)
        dados, contatos, ags = resumo(db, campanha)
        dados["contatos"] = []
        for c in contatos:
            ag = ags.get(c.agendamento_id)
            dados["contatos"].append(dict(id=c.id, nome=c.nome, telefone=c.telefone, modelo=c.modelo,
                periodo=c.periodo, status=c.status, motivo=c.motivo, enviado_em=iso(c.enviado_em),
                resposta_em=iso(c.resposta_em), retorno=c.retorno, followup=c.followup,
                followup_em=iso(c.followup_em), protocolo=ag.protocolo if ag else None,
                agendamento_status=ag.status if ag else None,
                data_agendada=ag.data_agendada if ag else None,
                horario=ag.horario if ag else None))
        return jsonify(campanha=dados, disparos_liberados=operacao_habilitada())


@bp.post("/campanhas/<ident>/acao")
def acao(ident):
    dados = request.get_json(silent=True) or {}
    acao = dados.get("acao") if isinstance(dados, dict) else ""
    estados = {"iniciar": (("RASCUNHO", "PAUSADA"), "ATIVA"),
               "pausar": (("ATIVA",), "PAUSADA"),
               "cancelar": (("RASCUNHO", "ATIVA", "PAUSADA"), "CANCELADA")}
    if acao not in estados:
        return jsonify(erro="Ação inválida."), 400
    if acao == "iniciar" and (not operacao_habilitada() or dados.get("confirmado") is not True):
        return jsonify(erro="Disparos desligados ou confirmação ausente."), 409
    permitido, novo = estados[acao]
    with SessionLocal() as db:
        alterados = db.query(Campanha).filter(Campanha.id == ident, Campanha.status.in_(permitido)).update(
            {Campanha.status: novo, Campanha.atualizado_em: datetime.now()}, synchronize_session=False)
        if not alterados:
            return jsonify(erro="Campanha indisponível para esta ação."), 409
        if acao == "cancelar":
            db.query(Contato).filter(Contato.campanha_id == ident, Contato.status == "PENDENTE").update(
                {Contato.status: "CANCELADO", Contato.motivo: "Campanha cancelada"}, synchronize_session=False)
            db.query(Contato).filter(Contato.campanha_id == ident, Contato.followup == "PENDENTE").update(
                {Contato.followup: "CANCELADO"}, synchronize_session=False)
        db.commit()
    return jsonify(status=novo)


def registrar_retorno(telefone, texto, agora=None):
    """Chamado apenas para eventos de clientes já aceitos pelo webhook."""
    fone = telefone_normalizado(telefone)
    if not fone or not texto:
        return None
    agora = agora or datetime.now()
    resposta = normalizar(texto)
    with SessionLocal() as db:
        conhecido = db.query(Contato.id).filter_by(telefone=fone).first() is not None
        sair = resposta in OPTOUT and (conhecido or resposta == "CANCELAR CHAMAMENTO")
        if sair:
            if not db.get(Descadastro, fone):
                db.add(Descadastro(telefone=fone, criado_em=agora))
                try:
                    db.flush()
                except IntegrityError:
                    db.rollback()
            db.query(Contato).filter_by(telefone=fone, status="PENDENTE").update(
                {Contato.status: "BLOQUEADO", Contato.motivo: "Descadastro"}, synchronize_session=False)
            db.query(Contato).filter_by(telefone=fone, followup="PENDENTE").update(
                {Contato.followup: "BLOQUEADO"}, synchronize_session=False)
        contato = db.query(Contato).filter(
            Contato.telefone == fone, Contato.tentativa_em >= agora - COOLDOWN,
            Contato.status.in_(["ENVIANDO", "ENVIADO", "INCERTO"])
        ).order_by(Contato.tentativa_em.desc()).first()
        if contato:
            if not contato.resposta_em:
                contato.resposta_em = agora
            if contato.followup == "PENDENTE":
                contato.followup = "BLOQUEADO"
            if sair:
                contato.retorno = "SAIR"
            elif resposta in {"AGENDAR", "AGENDAR REVISAO", "MARCAR REVISAO"}:
                contato.retorno = "AGENDAR"
            elif resposta in {"CONSULTOR", "FALAR CONSULTOR", "FALAR COM CONSULTOR"}:
                contato.retorno = "CONSULTOR"
            elif not contato.retorno:
                contato.retorno = "OUTRO"
        db.commit()
        return "SAIR" if sair else None


def registrar_agendamento(agendamento):
    """Vincula apenas após intenção explícita e correspondência de telefone, cidade e modelo."""
    fone = telefone_normalizado(agendamento.telefone)
    if not fone or not agendamento.criado_em:
        return
    with SessionLocal() as db:
        candidatos = db.query(Contato, Campanha).join(Campanha, Campanha.id == Contato.campanha_id).filter(
            Contato.telefone == fone, Contato.enviado_em.isnot(None), Contato.retorno == "AGENDAR",
            Contato.agendamento_id.is_(None), Contato.resposta_em <= agendamento.criado_em,
            Contato.enviado_em >= agendamento.criado_em - COOLDOWN
        ).all()
        validos = [c for c, ca in candidatos if unidade_chave(ca.unidade) == unidade_chave(agendamento.cidade)
                   and normalizar(c.modelo) == normalizar(agendamento.modelo)]
        if len(validos) == 1:
            validos[0].agendamento_id = agendamento.id
            db.commit()


def bloqueio(db, contato, agora, ocupado, followup):
    if db.get(Descadastro, contato.telefone):
        return "Descadastro"
    if followup and contato.enviado_em and contato.enviado_em < agora - COOLDOWN:
        return "Chamamento antigo"
    if followup and (contato.resposta_em or contato.agendamento_id):
        return "Cliente respondeu ou agendou"
    if not followup:
        recente = db.query(Contato.id).filter(
            Contato.telefone == contato.telefone, Contato.id != contato.id,
            Contato.tentativa_em >= agora - COOLDOWN,
            Contato.status.in_(["ENVIANDO", "ENVIADO", "INCERTO"])).first()
        legado = db.query(Disparo.id).filter(Disparo.telefone == contato.telefone,
            Disparo.data_envio >= agora - COOLDOWN).first()
        if recente or legado:
            return "Chamamento recente; aguarde 30 dias"
    agendas = db.query(AgendamentoRevisao).filter(
        AgendamentoRevisao.telefone.in_([contato.telefone, contato.telefone[2:]])).all()
    if any(normalizar(a.status) in ATIVOS for a in agendas):
        return "Cliente possui agendamento ativo"
    if ocupado(contato.telefone):
        return "Cliente em atendimento"
    return ""


def inicializar_ritmo(db, agora):
    if not db.get(Ritmo, 1):
        db.add(Ritmo(id=1, proximo_em=agora, lote=0))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()


def concluir_campanhas(db):
    ids = db.query(Campanha.id).filter(Campanha.status == "ATIVA").all()
    for (ident,) in ids:
        tem_fila = db.query(Contato.id).filter(Contato.campanha_id == ident, or_(
            Contato.status.in_(["PENDENTE", "ENVIANDO"]),
            and_(Contato.status == "ENVIADO", Contato.resposta_em.is_(None),
                 Contato.followup.in_(["PENDENTE", "ENVIANDO"]))
        )).first()
        if not tem_fila:
            db.query(Campanha).filter(Campanha.id == ident, Campanha.status == "ATIVA").update(
                {Campanha.status: "CONCLUIDA"}, synchronize_session=False)


def processar_proximo(enviar, ocupado, pode_enviar, agora=None, local=None):
    """Uma tentativa por chamada. Claim e ritmo são persistidos ANTES da chamada externa."""
    if not liberado() or not token_configurado() or not pode_enviar() or not horario_permitido(local):
        return False
    agora = agora or datetime.now()
    with SessionLocal() as db:
        inicializar_ritmo(db, agora)
        # Nunca reenviar automaticamente uma tentativa cujo resultado é desconhecido.
        db.query(Contato).filter(Contato.status == "ENVIANDO", Contato.tentativa_em < agora - timedelta(minutes=5)).update(
            {Contato.status: "INCERTO", Contato.motivo: "Tentativa interrompida; verificar WhatsApp"}, synchronize_session=False)
        db.query(Contato).filter(Contato.followup == "ENVIANDO", Contato.followup_tentativa_em < agora - timedelta(minutes=5)).update(
            {Contato.followup: "INCERTO"}, synchronize_session=False)
        db.commit()
        # UPDATE condicional serializa os despachantes, inclusive em múltiplos processos.
        gate = db.query(Ritmo).filter(Ritmo.id == 1, Ritmo.proximo_em <= agora).update(
            {Ritmo.proximo_em: agora + timedelta(seconds=90)}, synchronize_session=False)
        if not gate:
            db.rollback()
            return False
        q = db.query(Contato, Campanha).join(Campanha, Campanha.id == Contato.campanha_id).filter(Campanha.status == "ATIVA")
        par = q.filter(Contato.status == "ENVIADO", Contato.followup == "PENDENTE",
            Contato.enviado_em <= agora - FOLLOWUP, Contato.resposta_em.is_(None)).order_by(Contato.enviado_em).first()
        followup = par is not None
        if not par:
            par = q.filter(Contato.status == "PENDENTE").order_by(Campanha.criado_em, Contato.id).first()
        if not par:
            db.rollback()
            concluir_campanhas(db)
            db.commit()
            return False
        c, campanha = par
        reason = ("Unidade não habilitada" if unidade_chave(campanha.unidade) not in {unidade_chave(u) for u in unidades()}
                  else bloqueio(db, c, agora, ocupado, followup))
        if reason:
            if followup:
                c.followup = "BLOQUEADO"
            else:
                c.status, c.motivo = "BLOQUEADO", reason
            db.flush()
            concluir_campanhas(db)
            db.commit()
            return False
        if followup:
            c.followup, c.followup_tentativa_em = "ENVIANDO", agora
        else:
            c.status, c.tentativa_em = "ENVIANDO", agora
        texto = texto_mensagem(c, campanha.unidade, followup)
        ident, fone, campanha_id = c.id, c.telefone, campanha.id
        ritmo = db.get(Ritmo, 1)
        ritmo.lote += 1
        if ritmo.lote >= 25:
            ritmo.lote = 0
            ritmo.proximo_em = agora + timedelta(minutes=30)
        db.commit()
    # Verifica cancelamento/descadastro mais uma vez antes de efetuar a tentativa.
    with SessionLocal() as db:
        c = db.get(Contato, ident)
        ca = db.get(Campanha, campanha_id)
        if ca.status != "ATIVA" or not liberado() or not pode_enviar() or db.get(Descadastro, fone) or (followup and c.resposta_em):
            if followup:
                c.followup = "BLOQUEADO"
            else:
                c.status, c.motivo = "BLOQUEADO", "Pausa, cancelamento ou descadastro antes do envio"
            db.commit()
            return False
    try:
        ok, _, provider_id = enviar(fone, texto)
        ok = bool(ok and provider_id)
    except Exception:
        ok, provider_id = False, ""
    with SessionLocal() as db:
        c = db.get(Contato, ident)
        if followup:
            c.followup = "ENVIADO" if ok else "INCERTO"
            if ok:
                c.followup_em = datetime.now()
        else:
            c.status = "ENVIADO" if ok else "INCERTO"
            if ok:
                c.enviado_em, c.provedor_id = agora, str(provider_id)[:120]
            else:
                c.motivo = "Resultado não confirmado; conferir WhatsApp antes de novo contato"
        db.flush()
        concluir_campanhas(db)
        db.commit()
    return ok


def iniciar_worker(enviar, ocupado, pode_enviar):
    """Worker isolado; iniciar após fork no Gunicorn, nunca durante a importação."""
    global _started
    if not liberado() or not token_configurado():
        return
    with _lock:
        if _started:
            return
        _started = True
    def loop():
        while True:
            try:
                processar_proximo(enviar, ocupado, pode_enviar)
            except Exception:
                # Não propagar dados pessoais/credenciais aos logs da fila.
                print("[CRM REVISOES] Falha no processamento; fila preservada.", flush=True)
            time.sleep(15)
    threading.Thread(target=loop, name="crm_revisoes", daemon=True).start()

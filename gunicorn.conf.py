"""Inicia somente o worker de chamamento após o fork do Gunicorn."""
def post_worker_init(worker):
    from app import iniciar_worker_crm
    iniciar_worker_crm()

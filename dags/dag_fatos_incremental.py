import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _isolated_import import import_project_modules
from _resilience import run_per_empresa

from airflow import DAG
from airflow.operators.python import PythonOperator

_config_empresas, _extract, _load = import_project_modules("config.empresas", "extract", "load")
get_empresas = _config_empresas.get_empresas
ColetorGeneralLedger = _extract.ColetorGeneralLedger
ColetorInvoices = _extract.ColetorInvoices
ColetorPayments = _extract.ColetorPayments
ColetorProfitAndLoss = _extract.ColetorProfitAndLoss
process_table = _load.process_table

_JANELA_DIAS = 90
_MESES_GENERAL_LEDGER = 3  # meses "fechados" revisitados — o QBO permite editar lançamentos passados

_DEFAULT_ARGS = {
    "owner": "jpgroup",
    "depends_on_past": False,
    "retries": 1,
    "retry_delay": timedelta(minutes=5),
    "email_on_failure": False,
    "email_on_retry": False,
}


def _run_invoice_incremental() -> None:
    hoje = date.today()
    data_inicial = (hoje - timedelta(days=_JANELA_DIAS)).strftime("%Y-%m-%d")
    data_final = hoje.strftime("%Y-%m-%d")

    def _processar(empresa):
        process_table("tb_invoice", ColetorInvoices(empresa, data_inicial, data_final).process())

    run_per_empresa(get_empresas(), _processar, "tb_invoice")


def _run_payment_incremental() -> None:
    hoje = date.today()
    data_inicial = (hoje - timedelta(days=_JANELA_DIAS)).strftime("%Y-%m-%d")
    data_final = hoje.strftime("%Y-%m-%d")

    def _processar(empresa):
        process_table("tb_payment", ColetorPayments(empresa, data_inicial, data_final).process())

    run_per_empresa(get_empresas(), _processar, "tb_payment")


def _n_meses_atras(d: date, n: int) -> date:
    total = d.year * 12 + (d.month - 1) - n
    ano, mes = divmod(total, 12)
    return date(ano, mes + 1, 1)


def _run_general_ledger_incremental() -> None:
    hoje = date.today()
    data_inicial = _n_meses_atras(hoje, _MESES_GENERAL_LEDGER - 1).strftime("%Y-%m-%d")
    data_final = hoje.strftime("%Y-%m-%d")

    def _processar(empresa):
        df = ColetorGeneralLedger(empresa, data_inicial, data_final).process()
        if not df.empty:
            process_table("tb_general_ledger", df)

    run_per_empresa(get_empresas(), _processar, "tb_general_ledger")


def _run_profit_and_loss_incremental() -> None:
    # DRE do ano corrente (1º de janeiro até hoje) — o ano ainda não fechou, então
    # reprocessa tudo a cada execução (1 chamada à API por empresa).
    hoje = date.today()
    data_inicial = date(hoje.year, 1, 1).strftime("%Y-%m-%d")
    data_final = hoje.strftime("%Y-%m-%d")

    def _processar(empresa):
        df = ColetorProfitAndLoss(empresa, data_inicial, data_final).process()
        if not df.empty:
            process_table("tb_profit_and_loss", df)

    run_per_empresa(get_empresas(), _processar, "tb_profit_and_loss")


def _falhar_run() -> None:
    raise RuntimeError("Há task(s) com falha neste run — ver o log de cada uma (falha na empresa N).")


with DAG(
    dag_id="jpgroup_incremental",
    default_args=_DEFAULT_ARGS,
    description=(
        "Carga incremental de tb_invoice/tb_payment (últimos 90 dias) e "
        "tb_general_ledger (últimos 3 meses fechados) e tb_profit_and_loss (ano corrente, 1º/jan até hoje), "
        "3x/dia às 7h/12h/17h (Brasília)"
    ),
    schedule="0 10,15,20 * * *",  # 07:00/12:00/17:00 America/Sao_Paulo (UTC-3) = 10:00/15:00/20:00 UTC
    start_date=datetime(2026, 8, 1),
    catchup=False,
    tags=["jpgroup", "incremental"],
) as dag:

    op_invoice = PythonOperator(
        task_id="invoice_ultimos_90_dias",
        python_callable=_run_invoice_incremental,
    )
    # trigger_rule="all_done": a falha de uma empresa marca a task como falha, mas não
    # pode impedir as tabelas seguintes de serem carregadas para as demais.
    op_payment = PythonOperator(
        task_id="payment_ultimos_90_dias",
        python_callable=_run_payment_incremental,
        trigger_rule="all_done",
    )
    op_general_ledger = PythonOperator(
        task_id="general_ledger_ultimos_3_meses",
        python_callable=_run_general_ledger_incremental,
        trigger_rule="all_done",
    )

    op_profit_and_loss = PythonOperator(
        task_id="profit_and_loss_ano_atual",
        python_callable=_run_profit_and_loss_incremental,
        trigger_rule="all_done",
    )

    op_invoice >> op_payment >> op_general_ledger >> op_profit_and_loss

    # O estado do DAG run vem das tasks finais: sem esta, uma falha em invoice com o
    # P&L ok deixaria o run "success". Roda só se alguma falhou (senão fica skipped).
    op_verifica_falhas = PythonOperator(
        task_id="verifica_falhas",
        python_callable=_falhar_run,
        trigger_rule="one_failed",
        retries=0,
    )
    [op_invoice, op_payment, op_general_ledger, op_profit_and_loss] >> op_verifica_falhas

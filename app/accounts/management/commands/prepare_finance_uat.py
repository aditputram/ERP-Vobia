import os
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, migrations, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from accounts.access import MODULES
from finance.models import FINANCE_OPENING_DATE, Account, JournalEntry, JournalLine


UAT_DATABASE = "vobia_finance_uat"
UAT_LOCK = 260901071
HISTORICAL_DATA_MIGRATIONS = (
    ("finance", "0002_seed_accurate_coa"),
    ("finance", "0003_stage_opening_trial_balance"),
    ("inventory", "0015_restate_fifo_opening_from_stock_opname"),
    ("inventory", "0016_pre_cutover_sellable_returns"),
    ("purchasing", "0008_restate_legacy_po_wip"),
    ("purchasing", "0009_cleanup_operation_uat"),
    ("purchasing", "0010_audit_operation_uat_links"),
    ("purchasing", "0011_cleanup_operation_uat_retry"),
    ("purchasing", "0012_supplemental_po_wip"),
)


def migrate_test_database():
    executor = MigrationExecutor(connection)
    for migration_id in HISTORICAL_DATA_MIGRATIONS:
        migration = executor.loader.graph.nodes.get(migration_id)
        if migration:
            migration.operations = [
                operation
                for operation in migration.operations
                if not isinstance(operation, migrations.RunPython)
            ]
    executor.migrate(executor.loader.graph.leaf_nodes())


def prepare_account(username, password_variable, *, superuser=False):
    users = get_user_model()
    existing = users.objects.filter(username=username).first()
    access = {key: "approve" if key == "finance" else "none" for key, _ in MODULES}
    if existing:
        if not superuser and existing.module_access != access:
            existing.module_access = access
            existing.save(update_fields=["module_access"])
        return

    password = os.environ.get(password_variable, "")
    if len(password) < 20:
        raise CommandError(f"Atur {password_variable} dengan password minimal 20 karakter.")

    user = users(
        username=username,
        first_name="Finance UAT",
        is_staff=superuser,
        is_superuser=superuser,
        module_access=access,
    )
    try:
        validate_password(password, user)
    except ValidationError as exc:
        raise CommandError(f"{password_variable} gagal validasi password.") from exc
    user.set_password(password)
    user.save()


def demo_account(code, name, account_type, *, parent=None, postable=True):
    account, _ = Account.objects.get_or_create(
        code=code,
        defaults={
            "name": name,
            "account_type": account_type,
            "parent": parent,
            "is_postable": postable,
        },
    )
    return account


def create_example_journal(number, entry_date, description, accounts, amount, *, opening=False):
    journal = JournalEntry.objects.create(
        number=number,
        entry_date=entry_date,
        description=description,
        reference="DATA-CONTOH-UAT",
        source=JournalEntry.Source.OPENING if opening else JournalEntry.Source.MANUAL,
        source_metadata={"environment": "UAT"},
    )
    JournalLine.objects.bulk_create(
        [
            JournalLine(entry=journal, line_number=1, account=accounts[0], debit=amount),
            JournalLine(entry=journal, line_number=2, account=accounts[1], credit=amount),
        ]
    )


@transaction.atomic
def seed_test_data():
    if JournalEntry.objects.filter(source=JournalEntry.Source.OPENING).exclude(
        source_metadata__environment="UAT"
    ).exists():
        raise CommandError("Database berisi opening yang bukan data contoh Finance UAT.")

    prepare_account("finance-uat-admin", "FINANCE_UAT_ADMIN_PASSWORD", superuser=True)
    prepare_account("finance-uat-tester", "FINANCE_UAT_TESTER_PASSWORD")
    if os.environ.get("FINANCE_UAT_PIC_PASSWORD"):
        prepare_account("finance-uat-pic", "FINANCE_UAT_PIC_PASSWORD")
    if JournalEntry.objects.filter(number="OPENING-20260831").exists():
        return

    cash = demo_account("110101", "Kas Uji", "BANK")
    equity = demo_account("300001", "Ekuitas Saldo Awal Uji", "EQTY")
    receivable = demo_account("110301", "Piutang Uji", "AREC")
    demo_account("110401", "Persediaan Uji", "INTR")
    demo_account("5101", "COGS Uji", "COGS")
    demo_account("9100", "Beban Selisih Inbound Uji", "OEXP")
    revenue_group = demo_account("4100", "Pendapatan Uji", "REVE", postable=False)
    revenue = demo_account("410101", "Pendapatan Produk Uji", "REVE", parent=revenue_group)
    deductions = demo_account("4401", "Pengurang Pendapatan Uji", "REVE", postable=False)
    demo_account("440101", "Diskon Uji", "REVE", parent=deductions)
    demo_account("440103", "Retur Uji", "REVE", parent=deductions)

    create_example_journal(
        "OPENING-20260831",
        FINANCE_OPENING_DATE,
        "Saldo awal contoh Finance UAT",
        (cash, equity),
        Decimal("1000000"),
        opening=True,
    )
    create_example_journal(
        "UAT-DEMO-001",
        max(FINANCE_OPENING_DATE, timezone.localdate()),
        "Contoh Jurnal Penjualan UAT",
        (receivable, revenue),
        Decimal("150000"),
    )


class Command(BaseCommand):
    help = "Menyiapkan schema, akun, dan data contoh Finance di database UAT tersendiri."
    requires_system_checks = []

    def handle(self, *args, **options):
        if (
            os.environ.get("VOBIA_FINANCE_SANDBOX") != "1"
            or not settings.FINANCE_UAT_MODE
            or connection.vendor != "postgresql"
            or connection.settings_dict["NAME"] != UAT_DATABASE
        ):
            raise CommandError("Bootstrap hanya tersedia untuk PostgreSQL vobia_finance_uat.")

        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(%s)", [UAT_LOCK])
            try:
                migrate_test_database()
                seed_test_data()
            finally:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [UAT_LOCK])
        self.stdout.write(self.style.SUCCESS("Finance UAT siap dengan data contoh."))

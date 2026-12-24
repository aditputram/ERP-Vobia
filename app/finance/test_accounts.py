from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils.html import escapejs

from audit.models import AuditEvent
from master_data.models import Category, Product, ProductStatus

from .forms import JournalLineForm
from .models import Account, JournalEntry, JournalLine, ProductSalesAccount


class AccountActionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="approver", module_access={"finance": "approve"}, tab_access={"finance": ["accounts"]}
        )
        self.client.force_login(self.user)
        self.url = reverse("finance:accounts")
        self.account = Account.objects.create(code="TEST-01", name="Kas Uji", account_type="BANK")

    def act(self, action="delete"):
        return self.client.post(self.url, {"action": action, "account_id": self.account.pk}, follow=True)

    def line(self, **kwargs):
        entry = JournalEntry.objects.create(number="TEST", entry_date=date(2026, 9, 1), **kwargs)
        return JournalLine.objects.create(entry=entry, account=self.account, line_number=1, debit=100)

    def test_empty_delete_confirmation_and_audit(self):
        page = self.client.get(self.url, {"q": self.account.code})
        label = f"{escapejs(self.account.code)} · {escapejs(self.account.name)}"
        self.assertContains(page, f"Hapus permanen {label}?")
        self.assertContains(page, f"Nonaktifkan {label}?")
        self.assertContains(self.act(), "berhasil dihapus")
        self.assertFalse(Account.objects.filter(pk=self.account.pk).exists())
        event = AuditEvent.objects.get(action="finance_account_deleted", entity_id=self.account.pk)
        self.assertEqual(event.actor, self.user)
        self.assertEqual(event.before_values["code"], self.account.code)
        self.assertContains(self.act(), "sudah dihapus")

    def test_draft_posted_and_opening_block_delete(self):
        line = self.line()
        self.assertContains(self.act(), "jurnal Draft atau Posted")
        line.entry.status = JournalEntry.Status.POSTED
        line.entry.save()
        self.assertContains(self.act(), "jurnal Draft atau Posted")
        line.entry.source = JournalEntry.Source.OPENING
        line.entry.save()
        self.assertContains(self.act(), "saldo awal (opening)")
        line.refresh_from_db()
        self.account.refresh_from_db()

    def test_child_and_product_mapping(self):
        Account.objects.create(code="TEST-02", name="Child", account_type="BANK", parent=self.account)
        self.assertContains(self.act(), "masih memiliki sub-account")
        self.account = Account.objects.create(
            code="TEST-03", name="Revenue", account_type="REVE", parent=Account.objects.get(code="4100")
        )
        product = Product.objects.create(
            code="TEST", name="Test", status=ProductStatus.objects.create(code="TEST", name="Test"),
            category=Category.objects.create(code="TEST", name="Test"),
        )
        mapping = ProductSalesAccount.objects.create(product=product, sales_account=self.account)
        self.assertContains(self.act(), "masih digunakan di Sales Setting Product")
        self.act("deactivate")
        mapping.refresh_from_db()
        self.assertEqual(mapping.sales_account_id, self.account.pk)
        self.assertFalse(mapping.sales_account.is_active)

    def test_editor_deactivates_without_changing_posted_balance(self):
        self.user.module_access = {"finance": "edit"}
        self.user.save()
        line = self.line(status=JournalEntry.Status.POSTED)
        self.assertNotContains(self.client.get(self.url), 'value="delete"')
        self.assertEqual(self.act().status_code, 403)
        self.assertContains(self.act("deactivate"), ">Nonaktif<")
        self.account.refresh_from_db()
        self.assertFalse(self.account.is_active)
        line.refresh_from_db()
        self.assertEqual((line.account_id, line.debit, line.entry.status), (self.account.pk, 100, "POSTED"))
        form = JournalLineForm(data={"account": self.account.pk, "debit": 100, "credit": 0})
        self.assertIn("account", form.errors)
        event = AuditEvent.objects.get(action="finance_account_deactivated", entity_id=self.account.pk)
        self.assertEqual(event.actor, self.user)
        self.assertTrue(event.before_values["is_active"])
        self.assertFalse(event.after_values["is_active"])

    def test_post_tab_level_and_csrf_required(self):
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        for action in ("delete", "deactivate"):
            data = {"account_id": self.account.pk, "action": action}
            self.client.get(self.url, data)
            self.assertEqual(strict.post(self.url, data).status_code, 403)
        for level, tab in (("view", "accounts"), ("approve", "journals")):
            self.user.module_access = {"finance": level}
            self.user.tab_access = {"finance": [tab]}
            self.user.save()
            for action in ("delete", "deactivate"):
                self.assertEqual(self.act(action).status_code, 403)
        self.account.refresh_from_db()
        self.assertTrue(self.account.is_active)

    def test_system_account_and_edit_bypass(self):
        self.account = Account.objects.get(code="300001")
        for action in ("delete", "deactivate"):
            self.assertContains(self.act(action), "Akun sistem Finance")
        response = self.client.post(self.url, {
            "account_id": self.account.pk, "code": "OTHER", "name": "Updated",
            "account_type": "EQTY", "currency": "IDR", "is_postable": "on",
        })
        self.assertIn("is_active", response.context["account_form"].errors)
        self.account.refresh_from_db()
        self.assertTrue(self.account.is_active)
        self.assertEqual(self.account.code, "300001")

    def test_conflict_rolls_back_delete(self):
        with patch("finance.services.record_audit", side_effect=IntegrityError):
            self.assertContains(self.act(), "masih dipakai atau sedang diubah")
        self.account.refresh_from_db()
        self.assertFalse(AuditEvent.objects.filter(entity_id=self.account.pk).exists())

    def test_removed_journal_still_counts_as_use(self):
        line = self.line()
        self.user.tab_access = {"finance": ["accounts", "journals"]}
        self.user.save()
        self.client.post(reverse("finance:journal_delete", args=[line.entry_id]))
        self.assertFalse(self.account.journal_lines.exists())
        self.assertContains(self.act(), "pernah digunakan")
        self.account.refresh_from_db()

    def test_invalid_edit_id_cannot_create_account(self):
        for invalid in ("", "invalid"):
            response = self.client.post(self.url, {
                "account_id": invalid, "name": "Invalid", "code": "INVALID",
                "account_type": "BANK", "currency": "IDR", "is_active": "on",
            }, follow=True)
            self.assertContains(response, "ID akun tidak valid")
        self.assertFalse(Account.objects.filter(code="INVALID").exists())
        self.assertContains(self.client.get(self.url, {"edit": "invalid"}, follow=True), "ID akun tidak valid")

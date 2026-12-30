from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import User
from audit.models import AuditEvent
from merchandising import test_revision_delete as fixtures
from merchandising.services.workflows import delete_draft_scenario

from .models import PPICProductionPlan, PPICProductionPlanLine, PPICRequirement, PurchaseOrder
from .services.requirement_delete import delete_requirement


class RequirementDeleteTests(TestCase):
    def setUp(self):
        fixtures.RevisionDeleteTests.setUp(self)
        fixtures.RevisionDeleteTests.revise(self)
        self.list_url = reverse("purchasing:requirements")
        self.url = reverse("purchasing:requirement_delete", args=[self.req.pk])
        self.audit = AuditEvent.objects.filter(action="ppic_requirement_deleted")
        self.actor.tab_access = {"operation": ["ppic_requirement"]}
        self.actor.save()

    def detach(self):
        owner = User.objects.create_user(username="owner", is_superuser=True)
        delete_draft_scenario(self.scenario.pk, owner, expected_status="REVISION_DRAFT", confirm_ppic=True)
        self.req.refresh_from_db()

    def preview(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ya, hapus requirement")
        self.assertContains(response, self.sku.sku)
        self.assertContains(response, "12 pcs")
        return response.context["confirmation"]

    def assert_preserved(self):
        self.req.refresh_from_db()
        self.assertEqual(self.req.revisions.count(), 1)
        self.assertFalse(self.audit.exists())

    def test_confirm_one_detached_row_and_preserve_filters_history_and_other_rows(self):
        self.detach()
        other = PPICRequirement.objects.create(
            need_month=self.month.replace(month=10), sku=self.sku, approved_qty=4, created_by=self.actor,
        )
        filters = "?need_month=2026-09&allocation_status=Open"
        page = self.client.get(self.list_url + filters)
        self.assertContains(page, self.url + "?need_month=2026-09&amp;allocation_status=Open")
        self.assertContains(page, "Review Production Plan")
        self.assertNotContains(page, str(other.pk))
        token = self.preview()
        self.assert_preserved()
        post = {"confirmation": token, "requirement": [str(other.pk)]}
        response = self.client.post(self.url + filters, post)
        self.assertRedirects(response, self.list_url + filters, fetch_redirect_response=False)
        self.assertFalse(PPICRequirement.objects.filter(pk=self.req.pk).exists())
        other.refresh_from_db()
        self.assertEqual(other.approved_qty, 4)
        event = self.audit.get()
        self.assertEqual(event.actor, self.actor)
        self.assertEqual(event.entity_id, str(self.req.pk))
        self.assertEqual(event.before_values["sku"], self.sku.sku)
        self.assertEqual(event.before_values["revisions"][0]["approved_qty"], "12.0000")
        self.client.post(self.url, post)
        self.assertEqual(self.audit.count(), 1)

    def test_linked_source_is_locked_even_if_open(self):
        page = self.client.get(self.list_url)
        self.assertContains(page, "Terhubung ke Planning Builder")
        self.assertNotContains(page, self.url)
        self.assertRedirects(self.client.get(self.url), self.list_url)
        self.assert_preserved()

    def test_source_relinked_before_post(self):
        plan = self.req.incoming_plan
        PPICRequirement.objects.filter(pk=self.req.pk).update(incoming_plan=None)
        token = self.preview()
        PPICRequirement.objects.filter(pk=self.req.pk).update(incoming_plan=plan)
        response = self.client.post(self.url, {"confirmation": token}, follow=True)
        self.assertContains(response, "Requirement terkunci")
        self.assert_preserved()

    def test_production_plan_added_before_post(self):
        self.detach()
        token = self.preview()
        plan = PPICProductionPlan.objects.create(need_month=self.month, production_method="CMT", created_by=self.actor)
        PPICProductionPlanLine.objects.create(requirement=self.req, plan=plan, quantity=1)
        response = self.client.post(self.url, {"confirmation": token}, follow=True)
        self.assertContains(response, "Ada Production Plan")
        self.assertNotContains(response, self.url)
        self.assert_preserved()

    def test_po_even_before_inbound(self):
        self.detach()
        token = self.preview()
        fixtures.RevisionDeleteTests.create_line(self, self.req)
        self.client.post(self.url, {"confirmation": token})
        self.assert_preserved()

    def test_cancelled_po_with_partial_receipt_still_blocks(self):
        self.detach()
        token = self.preview()
        line = fixtures.RevisionDeleteTests.create_line(self, self.req)
        fixtures.RevisionDeleteTests.receive(self, line)
        PurchaseOrder.objects.filter(pk=line.po_id).update(status="CANCELLED")
        response = self.client.post(self.url, {"confirmation": token}, follow=True)
        self.assertContains(response, "Ada riwayat PO")
        self.assertNotContains(response, self.url)
        self.assert_preserved()

    def test_no_confirmation_tampered_or_stale(self):
        self.detach()
        token = self.preview()
        for bad in ("", token + "x"):
            self.client.post(self.url, {"confirmation": bad})
            self.assert_preserved()
        PPICRequirement.objects.filter(pk=self.req.pk).update(approved_qty=13)
        self.client.post(self.url, {"confirmation": token})
        self.assert_preserved()

    def test_csrf_and_no_get_side_effect(self):
        self.detach()
        token = self.preview()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.actor)
        self.assertEqual(client.post(self.url, {"confirmation": token}).status_code, 403)
        self.assertEqual(client.get(self.url, {"confirmation": token}).status_code, 200)
        self.assert_preserved()

    def test_view_edit_or_wrong_tab_blocked(self):
        self.detach()
        token = self.preview()
        for level, tabs in (("view", ["ppic_requirement"]), ("edit", ["ppic_requirement"]), ("approve", ["purchase_order"])):
            self.actor.module_access = {"operation": level}
            self.actor.tab_access = {"operation": tabs}
            self.actor.save()
            if "ppic_requirement" in tabs:
                self.assertNotContains(self.client.get(self.list_url), self.url)
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertEqual(self.client.post(self.url, {"confirmation": token}).status_code, 403)
            with self.assertRaises(PermissionDenied):
                delete_requirement(self.req.pk, self.actor, token)
            self.assert_preserved()

    def test_superadmin_cannot_reuse_another_users_confirmation(self):
        self.detach()
        token = self.preview()
        admin = User.objects.create_user(username="admin", is_superuser=True, module_access={"operation": "none"})
        self.client.force_login(admin)
        self.client.post(self.url, {"confirmation": token})
        self.assert_preserved()
        self.client.post(self.url, {"confirmation": self.preview()})
        self.assertEqual(self.audit.get().actor, admin)

    def test_rollback_includes_audit_and_history(self):
        self.detach()
        token = self.preview()
        with patch.object(PPICRequirement, "delete", side_effect=RuntimeError("abort")):
            with self.assertRaises(RuntimeError):
                delete_requirement(self.req.pk, self.actor, token)
        self.assert_preserved()

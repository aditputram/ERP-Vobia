from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import TestCase

from audit.models import AuditEvent
from merchandising import test_revision_delete as fixtures
from merchandising.services.workflows import delete_draft_scenario, save_scenario_draft
from purchasing.models import PPICProductionPlan, PPICProductionPlanLine, PPICRequirement, PurchaseOrder

cleanup = import_module("purchasing.migrations.0023_retire_detached_requirements")


class DetachedRequirementTests(TestCase):
    def setUp(self):
        setup = fixtures.RevisionDeleteTests
        setup.setUp(self)
        setup.revise(self)
        self.enterContext(patch.object(cleanup, "NEED_MONTH", self.month))
        self.source = str(self.scenario.pk)
        self.enterContext(patch.object(cleanup, "SOURCE", cleanup.digest(self.source)))
        self.enterContext(patch.object(cleanup, "BATCH", cleanup.digest(f"{self.req.pk}|{self.sku.sku}|12")))
        self.editor = connection.schema_editor()

    def detach(self):
        delete_draft_scenario(self.source, self.actor, expected_status="REVISION_DRAFT", confirm_ppic=True)
        self.req.refresh_from_db()

    def assert_preserved(self):
        cleanup.retire(apps, self.editor)
        self.req.refresh_from_db()
        self.assertEqual(self.req.revisions.count(), 1)
        self.assertFalse(AuditEvent.objects.filter(action=cleanup.REMOVED).exists())

    def test_roundtrip_and_repeat(self):
        self.detach()
        original = cleanup.snapshot([self.req])
        history = cleanup.snapshot(self.req.revisions.all())
        cleanup.retire(apps, self.editor)
        cleanup.retire(apps, self.editor)
        self.assertFalse(PPICRequirement.objects.filter(pk=self.req.pk).exists())
        self.assertEqual(AuditEvent.objects.filter(action=cleanup.REMOVED).count(), 1)
        cleanup.restore(apps, self.editor)
        cleanup.restore(apps, self.editor)
        self.req.refresh_from_db()
        self.assertEqual(original, cleanup.snapshot([self.req]))
        self.assertEqual(history, cleanup.snapshot(self.req.revisions.all()))

    def test_edited_revision_uses_opening_audit(self):
        save_scenario_draft(self.scenario.pk, self.actor, incoming_values={str(self.projection.pk): "20"})
        self.detach()
        cleanup.retire(apps, self.editor)
        self.assertFalse(PPICRequirement.objects.filter(pk=self.req.pk).exists())

    def test_not_deleted(self):
        self.assert_preserved()

    def test_other_month(self):
        self.detach()
        with patch.object(cleanup, "NEED_MONTH", self.month.replace(month=10)):
            self.assert_preserved()

    def test_other_source(self):
        self.detach()
        with patch.object(cleanup, "SOURCE", "unrelated"):
            self.assert_preserved()

    def test_incomplete_set(self):
        self.detach()
        with patch.object(cleanup, "BATCH", "different"):
            self.assert_preserved()

    def test_changed_quantity(self):
        self.detach()
        PPICRequirement.objects.filter(pk=self.req.pk).update(approved_qty=13)
        self.assert_preserved()

    def test_production_plan(self):
        self.detach()
        plan = PPICProductionPlan.objects.create(need_month=self.month, production_method="CMT", created_by=self.actor)
        PPICProductionPlanLine.objects.create(requirement=self.req, plan=plan, quantity=1)
        self.assert_preserved()

    def test_cancelled_po_with_partial_receipt(self):
        self.detach()
        line = fixtures.RevisionDeleteTests.create_line(self, self.req)
        fixtures.RevisionDeleteTests.receive(self, line)
        PurchaseOrder.objects.filter(pk=line.po_id).update(status="CANCELLED")
        self.assert_preserved()

    def test_failure_rolls_back_archive_and_history(self):
        self.detach()
        with patch("django.db.models.query.QuerySet.delete", side_effect=RuntimeError("stop")):
            with self.assertRaises(RuntimeError):
                cleanup.retire(apps, self.editor)
        self.req.refresh_from_db()
        self.assertEqual(self.req.revisions.count(), 1)
        self.assertFalse(AuditEvent.objects.filter(action=cleanup.REMOVED).exists())

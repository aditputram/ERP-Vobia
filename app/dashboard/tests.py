from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from unittest.mock import patch

from .models import EmployeeDevelopmentProgram, EmployeeIdea, MobileLegendsResult


class DashboardAccessTests(TestCase):
    def test_dashboard_requires_login(self):
        response = self.client.get(reverse("dashboard:index"))
        self.assertRedirects(
            response,
            f"{reverse('accounts:login')}?next={reverse('dashboard:index')}",
        )

    def test_authenticated_superadmin_can_open_dashboard(self):
        user = get_user_model().objects.create_superuser(
            username="vobiasuperadmin",
            password="AmanSekali-ERP-2026!",
        )
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard:index"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Vobia Space")
        self.assertContains(response, "<title>Vobia Space - Pilih Modul</title>", html=True)
        self.assertContains(response, "vobia-tiktok-app-icon.png")
        self.assertContains(response, "Play For Legacy")
        self.assertContains(response, "module-space-brand")
        self.assertContains(response, "Vobia Business Connected")
        self.assertContains(response, "Tempat Untuk Bekerja, Berkarya dan Tertawa")
        self.assertContains(response, "VOBIA SPACE")
        self.assertContains(response, "User Setting")
        self.assertContains(response, reverse("accounts:user_list"))
        self.assertContains(response, "Log Out")
        self.assertNotContains(response, "Pilih modul kerja")
        self.assertNotContains(response, "Mulai dari Sales")
        for module_name in ("Sales", "Operation", "RnD", "Marketing", "Finance", "Human Resource"):
            self.assertContains(response, module_name)
        for image_name in (
            "module-sales.jpg",
            "module-operation.jpg",
            "module-rnd.jpg",
            "module-marketing.jpg",
            "module-finance.jpg",
            "module-vobia-space.jpg",
            "module-human-resource.jpg",
        ):
            self.assertContains(response, image_name)

    def test_regular_user_setting_opens_password_change(self):
        user = get_user_model().objects.create_user(
            username="staff",
            password="AmanSekali-ERP-2026!",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("dashboard:index"))

        self.assertContains(response, reverse("accounts:password_change"))
        self.assertNotContains(response, reverse("accounts:user_list"))

    def test_inaccessible_module_uses_warning_dialog_and_server_guard(self):
        user = get_user_model().objects.create_user(
            username="sales.manager",
            password="AmanSekali-ERP-2026!",
            module_access={"sales": "approve", "operation": "none", "marketing": "none"},
        )
        self.client.force_login(user)

        dashboard = self.client.get(reverse("dashboard:index"))
        self.assertContains(dashboard, '<button class="module-card-action" type="button" data-access-warning>', count=4)
        self.assertContains(dashboard, "yang tidak berkepentingan dilarang masuk!")

        denied = self.client.get(reverse("dashboard:enter_module", args=["operation"]), follow=True)
        self.assertRedirects(denied, reverse("dashboard:index"))
        self.assertContains(denied, "yang tidak berkepentingan dilarang masuk!")

    def test_marketing_user_can_open_marketing_pages(self):
        user = get_user_model().objects.create_user(
            username="marketing.staff",
            password="AmanSekali-ERP-2026!",
            module_access={"marketing": "approve"},
        )
        self.client.force_login(user)

        with patch("dashboard.instagram_report.get_report", return_value=(None, "")):
            marketing = self.client.get(reverse("dashboard:instagram_dashboard"))
            self.assertEqual(marketing.status_code, 200)
            self.assertContains(marketing, '<summary class="secondary-button">Kelola koneksi</summary>', html=True)
            self.assertContains(marketing, ">Apply</button>", html=False)
            self.assertContains(marketing, reverse("dashboard:instagram_connection"))
            self.assertContains(marketing, reverse("dashboard:tiktok_connection"))
        self.assertEqual(self.client.get(reverse("dashboard:campaign_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("dashboard:partnership_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("dashboard:instagram_connection")).status_code, 403)

    def test_sales_module_sets_context_and_opens_sales_dashboard(self):
        user = get_user_model().objects.create_superuser(
            username="vobiasuperadmin",
            password="AmanSekali-ERP-2026!",
        )
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard:enter_module", args=["sales"]))
        self.assertRedirects(response, reverse("sales:dashboard"))
        self.assertEqual(self.client.session["active_module"], "sales")

    def test_operation_module_sets_context_and_opens_merchandising(self):
        user = get_user_model().objects.create_superuser(
            username="vobiasuperadmin",
            password="AmanSekali-ERP-2026!",
        )
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard:enter_module", args=["operation"]))
        self.assertRedirects(response, reverse("merchandising:overview"))
        self.assertEqual(self.client.session["active_module"], "operation")

    def test_rnd_module_sets_context_and_opens_foundation_dashboard(self):
        user = get_user_model().objects.create_superuser(
            username="vobiasuperadmin",
            password="AmanSekali-ERP-2026!",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("dashboard:enter_module", args=["rnd"]))

        self.assertRedirects(response, reverse("rnd:dashboard"))
        self.assertEqual(self.client.session["active_module"], "rnd")
        dashboard = self.client.get(reverse("rnd:dashboard"))
        self.assertContains(dashboard, "Collection R&amp;D")
        self.assertContains(dashboard, "Buat Collection")

    def test_rnd_dashboard_respects_module_access(self):
        user = get_user_model().objects.create_user(
            username="rnd.blocked",
            password="AmanSekali-ERP-2026!",
            module_access={"rnd": "none"},
        )
        self.client.force_login(user)

        self.assertEqual(self.client.get(reverse("rnd:dashboard")).status_code, 403)

    def test_existing_user_without_rnd_setting_does_not_gain_access(self):
        user = get_user_model().objects.create_user(
            username="legacy.user",
            password="AmanSekali-ERP-2026!",
            module_access={"sales": "edit"},
        )
        self.client.force_login(user)

        selector = self.client.get(reverse("dashboard:index"))
        rnd_module = next(item for item in selector.context["modules"] if item["slug"] == "rnd")
        self.assertFalse(rnd_module["accessible"])
        self.assertEqual(self.client.get(reverse("rnd:dashboard")).status_code, 403)

    def test_finance_module_opens_foundation_dashboard(self):
        user = get_user_model().objects.create_superuser(
            username="vobiasuperadmin",
            password="AmanSekali-ERP-2026!",
        )
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard:enter_module", args=["finance"]))
        self.assertRedirects(response, reverse("finance:dashboard"))
        self.assertEqual(self.client.session["active_module"], "finance")

    def test_future_module_stays_on_selector_with_clear_status(self):
        user = get_user_model().objects.create_superuser(
            username="vobiasuperadmin",
            password="AmanSekali-ERP-2026!",
        )
        self.client.force_login(user)
        response = self.client.get(
            reverse("dashboard:enter_module", args=["human-resource"]),
            follow=True,
        )
        self.assertRedirects(response, reverse("dashboard:index"))
        self.assertContains(response, "Modul Human Resource sudah masuk roadmap")

    def test_all_operational_modules_render_for_superadmin(self):
        user = get_user_model().objects.create_superuser(
            username="vobiasuperadmin",
            password="AmanSekali-ERP-2026!",
        )
        self.client.force_login(user)
        for url_name in (
            "sales:dashboard",
            "imports:sales_list",
            "traffic:overview",
            "merchandising:overview",
            "purchasing:overview",
            "inventory:overview",
            "reconciliation:overview",
        ):
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name))
                self.assertEqual(response.status_code, 200)


class EmployeeSpaceTests(TestCase):
    def test_module_entry_opens_for_all_without_exposing_legacy_tabs(self):
        user = get_user_model().objects.create_user(username="deni")
        self.client.force_login(user)
        development = reverse("dashboard:employee_development")
        creativity = reverse("dashboard:employee_creativity")
        self.assertEqual(self.client.get(development).status_code, 403)
        self.assertEqual(self.client.get(creativity).status_code, 403)
        self.assertEqual(self.client.get(reverse("dashboard:mobile_legends_cup")).status_code, 200)

        user.module_access = {"vobia_space": "edit"}
        user.tab_access = {"vobia_space": ["employee_creativity"]}
        user.save(update_fields=["module_access", "tab_access"])
        entry = self.client.get(reverse("dashboard:enter_module", args=["vobia_space"]))
        self.assertRedirects(entry, reverse("dashboard:vobia_space_home"))
        self.assertEqual(self.client.session["active_module"], "vobia_space")
        self.assertEqual(self.client.get(development).status_code, 403)
        self.assertContains(self.client.get(creativity), "Ajukan Ide")

    def test_supervisor_creates_and_edits_a_program_staff_can_read(self):
        development = reverse("dashboard:employee_development")
        supervisor = get_user_model().objects.create_user(
            username="aditya", module_access={"vobia_space": "supervisor"},
        )
        self.client.force_login(supervisor)
        program_data = {"title": "Pelatihan", "description": "Sesi internal", "starts_on": "2026-12-15"}
        self.assertRedirects(self.client.post(development, program_data), development)
        program = EmployeeDevelopmentProgram.objects.get()
        edit = reverse("dashboard:employee_program_edit", args=[program.pk])
        self.assertContains(self.client.get(edit), 'value="2026-12-15"')
        program_data["title"] = "Pelatihan Desember"
        self.assertRedirects(self.client.post(edit, program_data), development)

        staff = get_user_model().objects.create_user(
            username="space.staff", module_access={"vobia_space": "approve"},
        )
        self.client.force_login(staff)
        self.assertContains(self.client.get(development), "Pelatihan Desember")
        self.assertNotContains(self.client.get(development), "Tambah Program")
        self.assertEqual(self.client.get(edit).status_code, 403)
        self.assertEqual(self.client.post(development, program_data).status_code, 403)
        self.assertEqual(EmployeeDevelopmentProgram.objects.count(), 1)

    def test_idea_visible_to_submitter_and_supervisor(self):
        creativity = reverse("dashboard:employee_creativity")
        owner, colleague, supervisor = (
            get_user_model().objects.create_user(username=username, module_access={"vobia_space": level})
            for username, level in (("deni", "edit"), ("colleague", "edit"), ("supervisor", "supervisor"))
        )
        self.client.force_login(owner)
        idea_data = {"title": "Usulan Workshop", "description": "Belajar dari tim desain", "submitted_by": colleague.pk}
        self.assertRedirects(self.client.post(creativity, idea_data), creativity)
        self.assertEqual(EmployeeIdea.objects.get().submitted_by, owner)
        self.assertContains(self.client.get(creativity), idea_data["title"])
        self.client.force_login(colleague)
        self.assertNotContains(self.client.get(creativity), idea_data["title"])
        self.assertEqual(self.client.post(creativity, idea_data).status_code, 403)
        self.client.force_login(supervisor)
        self.assertContains(self.client.get(creativity), idea_data["title"])


class MobileLegendsCupTests(TestCase):
    def test_program_card_and_empty_standings_for_twelve_fixtures(self):
        cup = reverse("dashboard:mobile_legends_cup")
        self.assertRedirects(self.client.get(cup), f"{reverse('accounts:login')}?next={cup}")
        user = get_user_model().objects.create_user(
            username="cup.viewer", module_access={"vobia_space": "none"}, tab_access={"vobia_space": []},
        )
        self.client.force_login(user)
        index = self.client.get(reverse("dashboard:index"))
        self.assertTrue(next(module for module in index.context["modules"] if module["slug"] == "vobia_space")["accessible"])
        home = self.client.get(reverse("dashboard:vobia_space_home"))
        self.assertContains(home, "mobile-legends.webp")
        self.assertContains(home, cup)
        self.assertNotContains(home, '<aside class="sidebar">')

        response = self.client.get(cup)
        self.assertNotContains(response, '<aside class="sidebar">')
        self.assertNotContains(response, "Simpan Hasil")
        teams = {"MATADOR", "SERDADU", "JAYA", "BANGUN"}
        fixtures = [(match["home"], match["away"]) for leg in response.context["legs"] for match in leg]
        self.assertCountEqual(fixtures, [(home, away) for home in teams for away in teams if home != away])
        self.assertEqual({row["team"] for row in response.context["standings"]}, teams)
        for row in response.context["standings"]:
            self.assertEqual((row["play"], row["points"], row["pd"]), (0, 0, 0))
        self.assertEqual(self.client.post(cup, {"fixture": "MATADOR-SERDADU", "home_score": 2, "away_score": 0}).status_code, 403)

    def test_only_three_named_accounts_can_record_even_with_other_role_settings(self):
        cup = reverse("dashboard:mobile_legends_cup")
        data = {"fixture": "MATADOR-SERDADU", "home_score": 2, "away_score": 0}
        user_model = get_user_model()
        for username in ("aditya", "deni", "fahmi"):
            with self.subTest(editor=username):
                user = user_model.objects.create_user(
                    username=username, module_access={"vobia_space": "none"}, tab_access={"vobia_space": []},
                )
                self.client.force_login(user)
                self.assertContains(self.client.get(cup), "Simpan Hasil")
                self.assertRedirects(self.client.post(cup, data), cup)
        for user in (
            user_model.objects.create_user(username="cup.approver", module_access={"vobia_space": "approve"}),
            user_model.objects.create_superuser(username="other.admin"),
        ):
            with self.subTest(viewer=user.username):
                self.client.force_login(user)
                self.assertNotContains(self.client.get(cup), "Simpan Hasil")
                self.assertEqual(self.client.post(cup, {**data, "home_score": 3}).status_code, 403)
        self.assertEqual(MobileLegendsResult.objects.get().home_score, 2)

    def test_record_and_correct_results_without_double_counting(self):
        editor = get_user_model().objects.create_user(username="deni")
        self.client.force_login(editor)
        cup = reverse("dashboard:mobile_legends_cup")
        first_result = {"fixture": "MATADOR-SERDADU", "home_score": 2, "away_score": 0}
        self.assertRedirects(self.client.post(cup, first_result), cup)
        self.assertRedirects(self.client.post(cup, first_result), cup)
        self.assertRedirects(self.client.post(cup, {"fixture": "JAYA-BANGUN", "home_score": 1, "away_score": 1}), cup)
        self.assertRedirects(self.client.post(cup, {"fixture": "SERDADU-MATADOR", "home_score": 3, "away_score": 0}), cup)

        standings = self.client.get(cup).context["standings"]
        self.assertEqual([row["team"] for row in standings], ["SERDADU", "MATADOR", "JAYA", "BANGUN"])
        self.assertEqual(
            [(row["play"], row["win"], row["draw"], row["lose"], row["scored"], row["conceded"], row["pd"], row["points"])
             for row in standings],
            [(2, 1, 0, 1, 3, 2, 1, 3), (2, 1, 0, 1, 2, 3, -1, 3), (1, 0, 1, 0, 1, 1, 0, 1), (1, 0, 1, 0, 1, 1, 0, 1)],
        )

        edit = f"{cup}?fixture=SERDADU-MATADOR"
        self.assertContains(self.client.get(edit), 'value="3"')
        self.assertRedirects(self.client.post(edit, {"home_score": 1, "away_score": 1}), cup)
        standings = self.client.get(cup).context["standings"]
        self.assertEqual([(row["team"], row["points"]) for row in standings], [("MATADOR", 4), ("JAYA", 1), ("BANGUN", 1), ("SERDADU", 1)])
        self.assertEqual(MobileLegendsResult.objects.count(), 3)

        invalid = self.client.post(cup, {"fixture": "MATADOR-MATADOR", "home_score": -1, "away_score": 0})
        self.assertEqual(set(invalid.context["form"].errors), {"fixture", "home_score"})
        self.assertEqual(MobileLegendsResult.objects.count(), 3)

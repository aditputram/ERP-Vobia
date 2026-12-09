from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import MiniSoccerMatch, MiniSoccerRegistration


class MiniSoccerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user_model = get_user_model()
        cls.fahmi = user_model.objects.create_user(username="fahmi")
        cls.player = user_model.objects.create_user(username="reguler", first_name="Pemain")
        cls.admin = user_model.objects.create_superuser(username="aditya")

    def test_only_fahmi_can_open_registration_for_a_match_date(self):
        program = reverse("dashboard:mini_soccer")
        matches = reverse("dashboard:mini_soccer_matches")
        match_data = {"playing_date": "2026-12-13"}
        self.assertRedirects(self.client.get(program), f"{reverse('accounts:login')}?next={program}")

        for user in (self.player, self.admin):
            with self.subTest(username=user.username):
                self.client.force_login(user)
                self.assertEqual(self.client.get(matches).status_code, 403)
                self.assertEqual(self.client.post(matches, match_data).status_code, 403)

        self.client.force_login(self.fahmi)
        self.assertContains(self.client.get(program), "Registrasi dibuka setelah Fahmi membuat pertandingan.")
        self.assertContains(self.client.get(program), matches)
        self.assertRedirects(self.client.post(matches, match_data), matches)
        self.assertRedirects(self.client.post(matches, match_data), matches)
        self.assertEqual(MiniSoccerMatch.objects.count(), 1)

    def test_player_registers_once_for_a_date_created_by_fahmi(self):
        program = reverse("dashboard:mini_soccer")
        matches = reverse("dashboard:mini_soccer_matches")
        registration = {"match": 999, "name": "Nama Pemain", "position": "STRIKER"}
        self.client.force_login(self.player)
        self.assertContains(self.client.get(reverse("dashboard:vobia_space_home")), "mini-soccer.jpg")
        self.assertNotContains(self.client.get(program), "Daftar Bermain")
        self.client.post(program, registration)
        self.assertFalse(MiniSoccerRegistration.objects.exists())

        self.client.force_login(self.fahmi)
        self.assertRedirects(self.client.post(matches, {"playing_date": "2026-12-13"}), matches)
        self.client.force_login(self.player)
        form = self.client.get(program).context["form"]
        self.assertEqual(
            [label for value, label in form.fields["position"].choices if value],
            ["Striker", "Right Winger", "Left Winger", "Right Back", "Left Back", "Central Back", "Goal Keeper"],
        )
        match = MiniSoccerMatch.objects.get()
        registration["match"] = match.pk
        invalid = self.client.post(program, {**registration, "position": "MIDFIELDER"})
        self.assertTrue(invalid.context["form"].has_error("position"))
        self.assertRedirects(self.client.post(program, registration), program)
        self.assertRedirects(self.client.post(program, {**registration, "position": "GOAL_KEEPER"}), program)
        self.assertEqual(MiniSoccerRegistration.objects.get(player=self.player, match=match).position, "GOAL_KEEPER")
        self.assertContains(self.client.get(program), "Goal Keeper")

        self.client.force_login(self.admin)
        self.assertNotContains(self.client.get(program), registration["name"])
        self.client.force_login(self.fahmi)
        self.assertContains(self.client.get(matches), registration["name"])

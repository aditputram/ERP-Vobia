from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from accounts.access import module_level
from audit.services import record_audit

from .models import MobileLegendsResult


TEAMS = ("MATADOR", "SERDADU", "JAYA", "BANGUN")
FIRST_LEG = (
    ("MATADOR", "SERDADU"),
    ("JAYA", "BANGUN"),
    ("BANGUN", "MATADOR"),
    ("SERDADU", "JAYA"),
    ("MATADOR", "JAYA"),
    ("BANGUN", "SERDADU"),
)
FIXTURES = {
    f"{home}-{away}": (home, away)
    for home, away in FIRST_LEG + tuple((away, home) for home, away in FIRST_LEG)
}


class MatchResultForm(forms.Form):
    fixture = forms.ChoiceField(
        label="Pertandingan",
        choices=[("", "Pilih pertandingan")] + [
            (fixture, f"{home} vs {away}") for fixture, (home, away) in FIXTURES.items()
        ],
    )
    home_score = forms.IntegerField(label="Skor Home", min_value=0, max_value=32767)
    away_score = forms.IntegerField(label="Skor Away", min_value=0, max_value=32767)


def standings_for(results):
    standings = {
        team: dict(team=team, play=0, win=0, draw=0, lose=0, scored=0, conceded=0)
        for team in TEAMS
    }
    for fixture, result in results.items():
        home, away = FIXTURES[fixture]
        for team, scored, conceded in (
            (home, result.home_score, result.away_score),
            (away, result.away_score, result.home_score),
        ):
            row = standings[team]
            outcome = "win" if scored > conceded else "lose" if scored < conceded else "draw"
            row["play"] += 1
            row[outcome] += 1
            row["scored"] += scored
            row["conceded"] += conceded

    for row in standings.values():
        row["pd"] = row["scored"] - row["conceded"]
        row["points"] = row["win"] * 3 + row["draw"]
    return sorted(
        standings.values(), key=lambda row: (row["points"], row["pd"], row["scored"]), reverse=True,
    )


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def mobile_legends_cup(request):
    can_record = request.user.is_superuser or module_level(request.user, "vobia_space") in {"supervisor", "approve"}
    if request.method == "POST" and not can_record:
        return HttpResponseForbidden("Input hasil memerlukan akses Supervisor atau Approve.")

    results = MobileLegendsResult.objects.in_bulk(FIXTURES)
    form = None
    selected_fixture = request.GET.get("fixture")
    if can_record:
        initial = {}
        if selected_fixture in FIXTURES:
            initial["fixture"] = selected_fixture
            result = results.get(selected_fixture)
            if result is not None:
                initial.update(home_score=result.home_score, away_score=result.away_score)
        form = MatchResultForm(request.POST if request.method == "POST" else None, initial=initial)
        form.fields["fixture"].disabled = "fixture" in initial

    if request.method == "POST":
        if form.is_valid():
            scores = {field: form.cleaned_data[field] for field in ("home_score", "away_score")}
            with transaction.atomic():
                result, created = MobileLegendsResult.objects.select_for_update().get_or_create(
                    fixture=form.cleaned_data["fixture"], defaults=scores,
                )
                previous = {} if created else {"home_score": result.home_score, "away_score": result.away_score}
                if previous != scores:
                    if not created:
                        result.home_score = scores["home_score"]
                        result.away_score = scores["away_score"]
                        result.save(update_fields=("home_score", "away_score"))
                    record_audit(
                        actor=request.user,
                        action="mobile_legends_result_saved",
                        entity_type="mobile_legends_result",
                        entity_id=result.pk,
                        before_values=previous,
                        after_values=scores,
                    )
            messages.success(request, "Hasil pertandingan disimpan. Klasemen sudah diperbarui.")
            return redirect("dashboard:mobile_legends_cup")

    matches = [
        {"fixture": fixture, "home": home, "away": away, "result": results.get(fixture)}
        for fixture, (home, away) in FIXTURES.items()
    ]
    leg_size = len(FIRST_LEG)
    return render(
        request,
        "dashboard/mobile_legends_cup.html",
        {
            "standings": standings_for(results),
            "legs": (matches[:leg_size], matches[leg_size:]),
            "form": form,
            "fixed_fixture": selected_fixture in FIXTURES,
        },
    )

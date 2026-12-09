from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from audit.services import record_audit

from .models import MiniSoccerMatch, MiniSoccerRegistration


MINI_SOCCER_PIC = "fahmi"


class RegistrationForm(forms.ModelForm):
    match = forms.ModelChoiceField(
        label="Tanggal bermain",
        queryset=MiniSoccerMatch.objects.all(),
        empty_label="Pilih tanggal bermain",
    )

    class Meta:
        model = MiniSoccerRegistration
        fields = ("name", "position", "match")
        widgets = {"name": forms.TextInput(attrs={"autocomplete": "name"})}


class MatchForm(forms.Form):
    playing_date = forms.DateField(
        label="Tanggal bermain",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "date"}),
    )


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def mini_soccer(request):
    can_create_match = request.user.get_username() == MINI_SOCCER_PIC
    form = RegistrationForm(
        request.POST if request.method == "POST" else None,
        initial={"name": request.user.get_full_name() or request.user.get_username()},
    )
    if request.method == "POST" and form.is_valid():
        _, created = MiniSoccerRegistration.objects.update_or_create(
            match=form.cleaned_data["match"],
            player=request.user,
            defaults={"name": form.cleaned_data["name"], "position": form.cleaned_data["position"]},
        )
        messages.success(request, "Registrasi disimpan." if created else "Registrasi diperbarui.")
        return redirect("dashboard:mini_soccer")

    return render(
        request,
        "dashboard/mini_soccer.html",
        {
            "form": form,
            "has_matches": form.fields["match"].queryset.exists(),
            "can_create_match": can_create_match,
            "registrations": MiniSoccerRegistration.objects.filter(player=request.user)
            .select_related("match")
            .order_by("match__playing_date"),
        },
    )


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def mini_soccer_matches(request):
    if request.user.get_username() != MINI_SOCCER_PIC:
        return HttpResponseForbidden("Pertandingan hanya dapat dibuat oleh PIC Mini Soccer.")

    form = MatchForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            match, created = MiniSoccerMatch.objects.get_or_create(playing_date=form.cleaned_data["playing_date"])
            if created:
                record_audit(
                    actor=request.user,
                    action="mini_soccer_match_created",
                    entity_type="mini_soccer_match",
                    entity_id=match.pk,
                    metadata={"playing_date": match.playing_date.isoformat()},
                )
        if created:
            messages.success(request, "Pertandingan dibuat. Registrasi untuk tanggal ini sudah dibuka.")
        else:
            messages.info(request, "Pertandingan untuk tanggal ini sudah tersedia.")
        return redirect("dashboard:mini_soccer_matches")

    return render(
        request,
        "dashboard/mini_soccer.html",
        {
            "form": form,
            "can_create_match": True,
            "is_match_menu": True,
            "matches": MiniSoccerMatch.objects.prefetch_related("registrations"),
        },
    )

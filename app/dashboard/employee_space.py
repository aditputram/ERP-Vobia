from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from accounts.access import can_edit_vobia_space, module_level
from audit.services import record_audit

from .models import EmployeeDevelopmentProgram, EmployeeIdea


class ProgramForm(forms.ModelForm):
    class Meta:
        model = EmployeeDevelopmentProgram
        fields = ("title", "description", "starts_on")
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "starts_on": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        }


class IdeaForm(forms.ModelForm):
    class Meta:
        model = EmployeeIdea
        fields = ("title", "description")
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}


@login_required
@require_http_methods(["GET", "HEAD"])
def vobia_space_home(request):
    return render(request, "dashboard/employee_space_home.html")


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def employee_development(request, program_id=None):
    can_manage = can_edit_vobia_space(request.user) and (
        request.user.is_superuser or module_level(request.user, "vobia_space") in {"supervisor", "approve"}
    )
    if (program_id is not None or request.method == "POST") and not can_manage:
        return HttpResponseForbidden("Akun ini tidak memiliki akses untuk mengelola program.")
    program = get_object_or_404(EmployeeDevelopmentProgram, pk=program_id) if program_id is not None else None
    form = None
    if can_manage:
        form = ProgramForm(request.POST if request.method == "POST" else None, instance=program)
        if request.method == "POST" and form.is_valid():
            with transaction.atomic():
                saved_program = form.save()
                record_audit(
                    actor=request.user,
                    action="employee_program_updated" if program_id is not None else "employee_program_created",
                    entity_type="employee_development_program",
                    entity_id=saved_program.pk,
                )
            messages.success(request, "Program pengembangan disimpan.")
            return redirect("dashboard:employee_development")

    return render(
        request,
        "dashboard/employee_space.html",
        {
            "page_title": "Employee Development",
            "form_title": "Edit Program" if program_id is not None else "Tambah Program",
            "form": form,
            "editing": program_id is not None,
            "records": EmployeeDevelopmentProgram.objects.all(),
            "can_manage": can_manage,
            "empty_message": "Belum ada program pengembangan.",
        },
    )


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def employee_creativity(request):
    level = module_level(request.user, "vobia_space")
    can_manage = request.user.is_superuser or level in {"supervisor", "approve"}
    can_submit = can_edit_vobia_space(request.user) and (can_manage or level == "edit")
    if request.method == "POST" and not can_submit:
        return HttpResponseForbidden("Pengajuan ide memerlukan akses Input / Edit.")
    form = None
    if can_submit:
        form = IdeaForm(request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            idea = form.save(commit=False)
            idea.submitted_by = request.user
            with transaction.atomic():
                idea.save()
                record_audit(
                    actor=request.user,
                    action="employee_idea_submitted",
                    entity_type="employee_idea",
                    entity_id=idea.pk,
                )
            messages.success(request, "Ide berhasil dikirim.")
            return redirect("dashboard:employee_creativity")

    ideas = EmployeeIdea.objects.select_related("submitted_by")
    if not can_manage:
        ideas = ideas.filter(submitted_by=request.user)
    return render(
        request,
        "dashboard/employee_space.html",
        {
            "page_title": "Kreativitas Karyawan",
            "form_title": "Ajukan Ide",
            "form": form,
            "records": ideas,
            "can_manage": can_manage,
            "is_ideas": True,
            "empty_message": "Belum ada ide yang diajukan.",
        },
    )

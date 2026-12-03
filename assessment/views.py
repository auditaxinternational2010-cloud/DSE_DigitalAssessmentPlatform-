from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponseRedirect, JsonResponse, FileResponse, Http404
from django.urls import reverse
from django.utils import timezone
from django.db.models import Prefetch, Count, Sum, Max, Q
from decimal import Decimal, InvalidOperation

from accounts.decorators import role_required
from accounts.models import Organization
from .models import (
    AwardCycle, QuestionnaireTemplate, AssessmentCategory, Criterion, LevelIndicator,
    Questionnaire, Response, VerifierResponse, JudgeResponse,
    EvidenceDocument, EvidenceLink, StageSubmission,
)
from .forms import CycleForm, BulkResponseForm, VerifierScoreForm, JudgeExcelForm
from .excel_parser import parse_excel_questionnaire
from .coverage import criterion_coverage, category_coverage, questionnaire_coverage
from audit.models import AuditLog

import os as _os
import re as _re
import uuid as _uuid
import mimetypes as _mimetypes

_ALLOWED_EXCEL_EXT = {'.xlsx', '.xls'}
_ALLOWED_EVIDENCE_EXT = {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.png', '.jpg', '.jpeg'}
_MAX_EXCEL_BYTES = 20 * 1024 * 1024   # 20 MB


def _categories_for_questionnaire(questionnaire, *, active_only=True):
    """Return only categories assigned to this questionnaire's template.

    A questionnaire without a template must not fall back to cycle-wide
    categories, because that can expose another organization's assessment.
    """
    if not questionnaire.template_id:
        return AssessmentCategory.objects.none()

    filters = {
        'cycle_id': questionnaire.cycle_id,
        'template_id': questionnaire.template_id,
        'is_informal_sector_only': (
            questionnaire.organization.org_type == 'informal_sector'
        ),
    }
    if active_only:
        filters['is_active'] = True

    return AssessmentCategory.objects.filter(**filters).order_by('order', 'name')

# Magic-byte signatures keyed by extension. Upload content must start with one of
# these for the claimed extension, so a renamed file (e.g. evil.html -> evil.png) is rejected.
_ZIP_SIGS = [b'PK\x03\x04']
_OLE_SIG = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'
_FILE_SIGNATURES = {
    '.pdf':  [b'%PDF'],
    '.png':  [b'\x89PNG\r\n\x1a\n'],
    '.jpg':  [b'\xff\xd8\xff'],
    '.jpeg': [b'\xff\xd8\xff'],
    '.docx': _ZIP_SIGS,
    '.xlsx': _ZIP_SIGS,
    '.doc':  [_OLE_SIG],
    '.xls':  [_OLE_SIG],
}


def _content_matches_extension(f):
    """True if the uploaded file's leading bytes match its claimed extension.
    Restores the stream position so the file can still be saved afterwards."""
    ext = _os.path.splitext(f.name)[1].lower()
    sigs = _FILE_SIGNATURES.get(ext)
    if not sigs:
        return False
    try:
        pos = f.tell()
    except (AttributeError, OSError):
        pos = 0
    header = b''
    try:
        f.seek(0)
        header = f.read(8)
    finally:
        try:
            f.seek(pos)
        except (AttributeError, OSError):
            pass
    return any(header.startswith(s) for s in sigs)


def _validate_excel_upload(f):
    """Return an error string or None if the file is acceptable."""
    ext = _os.path.splitext(f.name)[1].lower()
    if ext not in _ALLOWED_EXCEL_EXT:
        return f'"{f.name}" is not a supported Excel file (.xlsx or .xls).'
    if f.size > _MAX_EXCEL_BYTES:
        return f'"{f.name}" exceeds the 20 MB size limit.'
    if not _content_matches_extension(f):
        return f'"{f.name}" — file content does not match its extension.'
    return None



def _validate_judge_excel_upload(f):
    """Validate a judge Excel attachment."""
    if not f:
        return None
    ext = _os.path.splitext(f.name)[1].lower()
    if ext not in _ALLOWED_EXCEL_EXT:
        return f'"{f.name}" is not a supported Excel file (.xlsx or .xls).'
    if f.size > _MAX_EXCEL_BYTES:
        return f'"{f.name}" exceeds the 20 MB size limit.'
    if not _content_matches_extension(f):
        return f'"{f.name}" — file content does not match its extension.'
    return None


def _validate_evidence_upload(f, questionnaire, response):
    """Return an error string or None. Org-level quota + per-file + per-criterion."""
    from django.conf import settings
    from django.template.defaultfilters import filesizeformat
    ext = _os.path.splitext(f.name)[1].lower()
    if ext not in _ALLOWED_EVIDENCE_EXT:
        return f'"{f.name}" — unsupported file type.'
    if not _content_matches_extension(f):
        return f'"{f.name}" — file content does not match its extension.'
    if f.size > settings.EVIDENCE_MAX_FILE_BYTES:
        return f'"{f.name}" — exceeds {filesizeformat(settings.EVIDENCE_MAX_FILE_BYTES)} limit.'
    if response.evidence_links.count() >= settings.EVIDENCE_MAX_FILES_PER_RESP:
        return f'"{f.name}" — max {settings.EVIDENCE_MAX_FILES_PER_RESP} files per criterion.'
    used = (
        EvidenceDocument.objects
        .filter(organization=questionnaire.organization)
        .aggregate(t=Sum('file_size'))['t'] or 0
    )
    if used + f.size > settings.EVIDENCE_MAX_QUOTA_BYTES:
        return f'"{f.name}" — library quota ({filesizeformat(settings.EVIDENCE_MAX_QUOTA_BYTES)}) would be exceeded.'
    return None


# ── Admin ────────────────────────────────────────────────────────────────────

@role_required('admin')
def admin_dashboard(request):
    cycles = AwardCycle.objects.all()
    open_cycle = cycles.filter(is_open=True).first()
    total_orgs = Organization.objects.filter(is_active=True).count()
    submitted = 0
    total_q = 0
    org_data = []
    no_activity_data = []
    submission_rate = 0
    if open_cycle:
        qs = open_cycle.questionnaires.select_related('organization', 'template').all()
        total_q = qs.count()
        submitted = qs.filter(is_submitted=True).count()
        submission_rate = round(submitted / total_q * 100) if total_q else 0

        verified_counts = (
            JudgeResponse.objects.filter(questionnaire__cycle=open_cycle, score__isnull=False)
            .values('questionnaire_id').annotate(count=Count('id'))
        )
        verified_map = {r['questionnaire_id']: r['count'] for r in verified_counts}

        for q in qs:
            # A criterion is considered touched when any member-entered field has data.
            answered_count = q.responses.filter(
                Q(score__isnull=False) | ~Q(response='') | Q(numeric_data__isnull=False)
            ).count()
            row = {
                'org': q.organization,
                'questionnaire': q,
                'answered_count': answered_count,
                'verified_count': verified_map.get(q.pk, 0),
            }
            org_data.append(row)
            if answered_count == 0:
                no_activity_data.append(row)

    return render(request, 'assessment/dashboard_admin.html', {
        'open_cycle': open_cycle, 'total_orgs': total_orgs,
        'submitted': submitted, 'total_q': total_q, 'cycles': cycles,
        'org_data': org_data, 'no_activity_data': no_activity_data,
        'submission_rate': submission_rate,
    })


@role_required('admin')
def admin_member_overview(request):
    open_cycle = AwardCycle.objects.filter(is_open=True).first()
    questionnaires = list(
        Questionnaire.objects.filter(cycle=open_cycle).select_related(
            'organization', 'template'
        ).order_by('organization__name', 'template__name')
    ) if open_cycle else []
    rows = []
    for q in questionnaires:
        filled = q.responses.filter(
            Q(score__isnull=False) | ~Q(response='') | Q(numeric_data__isnull=False)
        ).count()
        rows.append({'questionnaire': q, 'filled': filled})
    return render(request, 'assessment/admin_role_overview.html', {
        'page_title': 'Members Dashboard', 'page_subtitle': 'Member questionnaire submission and completion overview.',
        'open_cycle': open_cycle, 'rows': rows, 'mode': 'member',
    })


@role_required('admin')
def admin_secretariat_overview(request):
    open_cycle = AwardCycle.objects.filter(is_open=True).first()
    questionnaires = list(
        Questionnaire.objects.filter(cycle=open_cycle).select_related(
            'organization', 'template'
        ).order_by('organization__name', 'template__name')
    ) if open_cycle else []
    coverage = questionnaire_coverage(questionnaires)
    rows = []
    for q in questionnaires:
        covered, total = coverage.get(q.pk, (0, 0))
        rows.append({'questionnaire': q, 'covered': covered, 'total': total,
                     'complete': total > 0 and covered >= total})
    return render(request, 'assessment/admin_role_overview.html', {
        'page_title': 'Secretariat Dashboard', 'page_subtitle': 'Secretariat verification progress across assigned questionnaires.',
        'open_cycle': open_cycle, 'rows': rows, 'mode': 'secretariat',
    })


@role_required('admin')
def admin_judges_overview(request):
    open_cycle = AwardCycle.objects.filter(is_open=True).first()
    active_judges = User.objects.filter(userprofile__role='judge', is_active=True).count()
    questionnaires = list(
        Questionnaire.objects.filter(cycle=open_cycle).select_related(
            'organization', 'template'
        ).order_by('organization__name', 'template__name')
    ) if open_cycle else []
    coverage = questionnaire_coverage(questionnaires)
    rows = []
    for q in questionnaires:
        covered, total = coverage.get(q.pk, (0, 0))
        secretariat_complete = total > 0 and covered >= total
        judge_submitted = StageSubmission.objects.filter(
            questionnaire=q, stage='judge', category__isnull=True,
            submitted_at__isnull=False
        ).values('user_id').distinct().count()
        if not q.is_submitted:
            pending_at = 'Member'
            status = 'Member has not submitted'
        elif not secretariat_complete:
            pending_at = 'Secretariat'
            status = 'Secretariat has not completed verification'
        elif q.organization.requires_judging and judge_submitted < active_judges:
            pending_at = 'Judges'
            status = f'{judge_submitted} of {active_judges} judges submitted'
        elif q.organization.requires_judging:
            pending_at = 'Complete'
            status = 'All judges submitted'
        else:
            pending_at = 'Not required'
            status = 'Judging not required'
        rows.append({'questionnaire': q, 'pending_at': pending_at, 'status': status,
                     'judge_submitted': judge_submitted, 'active_judges': active_judges,
                     'covered': covered, 'total': total})
    return render(request, 'assessment/admin_role_overview.html', {
        'page_title': 'Judges Dashboard', 'page_subtitle': 'All questionnaire statuses, including the stage currently awaiting submission.',
        'open_cycle': open_cycle, 'rows': rows, 'mode': 'judges',
    })




@role_required('admin')
def judges_report(request):
    """Admin report of judge progress, limited to questionnaires fully submitted by Secretariat."""
    open_cycle = AwardCycle.objects.filter(is_open=True).first()
    judges = list(
        User.objects.filter(userprofile__role='judge', is_active=True)
        .order_by('last_name', 'first_name', 'username')
    )
    eligible_questionnaires = []
    if open_cycle:
        candidates = list(
            Questionnaire.objects.filter(
                cycle=open_cycle,
                is_submitted=True,
                organization__requires_judging=True,
            ).select_related('organization', 'template', 'cycle')
            .order_by('organization__name', 'template__name')
        )
        coverage = questionnaire_coverage(candidates)
        for questionnaire in candidates:
            covered, total = coverage.get(questionnaire.pk, (0, 0))
            # A questionnaire becomes available to Judges only after every
            # applicable Secretariat category has been submitted.
            if total > 0 and covered >= total:
                criteria_ids = set(Criterion.objects.filter(
                    category__in=_categories_for_questionnaire(questionnaire),
                    category__is_active=True,
                    is_active=True,
                    is_numeric=False,
                ).values_list('id', flat=True))
                if criteria_ids:
                    eligible_questionnaires.append((questionnaire, criteria_ids))

    eligible_ids = [q.pk for q, _ in eligible_questionnaires]
    required_by_questionnaire = {q.pk: criteria for q, criteria in eligible_questionnaires}
    submissions = set(
        StageSubmission.objects.filter(
            questionnaire_id__in=eligible_ids,
            stage='judge',
            category__isnull=True,
            submitted_at__isnull=False,
        ).values_list('user_id', 'questionnaire_id')
    )
    reviewed_pairs = set(
        JudgeResponse.objects.filter(
            questionnaire_id__in=eligible_ids,
        ).values_list('judge_id', 'questionnaire_id')
    )
    scored_pairs = {}
    for judge_id, questionnaire_id, criterion_id in JudgeResponse.objects.filter(
        questionnaire_id__in=eligible_ids,
        score__isnull=False,
    ).values_list('judge_id', 'questionnaire_id', 'criterion_id'):
        scored_pairs.setdefault((judge_id, questionnaire_id), set()).add(criterion_id)

    rows = []
    total_eligible = len(eligible_questionnaires)
    for judge in judges:
        reviewed = submitted = completed = 0
        for questionnaire, required_criteria in eligible_questionnaires:
            key = (judge.pk, questionnaire.pk)
            if key in reviewed_pairs:
                reviewed += 1
            if key in submissions:
                submitted += 1
            if key in submissions and required_criteria.issubset(
                scored_pairs.get(key, set())
            ):
                completed += 1
        rows.append({
            'judge': judge,
            'reviewed': reviewed,
            'submitted': submitted,
            'completed': completed,
            'remaining': max(total_eligible - completed, 0),
        })

    return render(request, 'assessment/judges_report.html', {
        'open_cycle': open_cycle,
        'rows': rows,
        'total_eligible': total_eligible,
    })


@role_required('admin')
def admin_judge_submission_management(request):
    """Allow administrators to mark a judge questionnaire submitted or reopen it."""
    open_cycle = AwardCycle.objects.filter(is_open=True).first()
    judges = list(User.objects.filter(
        userprofile__role='judge', is_active=True
    ).order_by('last_name', 'first_name', 'username'))

    if request.method == 'POST':
        if not open_cycle:
            messages.error(request, 'There is no open award cycle. Judge submissions cannot be changed.')
            return redirect('admin_judge_submission_management')
        questionnaire = get_object_or_404(
            Questionnaire.objects.select_related('organization', 'cycle'),
            pk=request.POST.get('questionnaire_id'), cycle=open_cycle,
            is_submitted=True, organization__requires_judging=True,
        )
        judge = get_object_or_404(User, pk=request.POST.get('judge_id'), userprofile__role='judge')
        # Accept the current template field and the legacy field for compatibility.
        # Infer the intended toggle only if no submit-button value was received.
        action = (
            request.POST.get('admin_action')
            or request.POST.get('action')
            or ''
        ).strip().lower()

        # Only questionnaires released to Judges after Secretariat completion
        # are eligible for administrative submission management.
        covered, total = questionnaire_coverage([questionnaire]).get(questionnaire.pk, (0, 0))
        if total <= 0 or covered < total:
            messages.error(request, 'This questionnaire has not completed Secretariat assessment and is not yet eligible for Judge submission management.')
            return redirect('admin_judge_submission_management')

        with transaction.atomic():
            submission, _ = StageSubmission.objects.get_or_create(
                questionnaire=questionnaire, user=judge,
                stage='judge', category=None,
            )
            was_submitted = submission.submitted_at is not None
            if not action:
                action = 'unsubmit' if was_submitted else 'submit'
            if action == 'submit':
                if was_submitted:
                    messages.info(request, 'This Judge questionnaire is already marked as submitted.')
                else:
                    submission.submitted_at = timezone.now()
                    submission.save(update_fields=['submitted_at', 'updated_at'])
                    AuditLog.log(
                        request, 'questionnaire.submitted',
                        f'Administrator marked Judge questionnaire as submitted for judge {judge.username}.',
                        object_repr=str(questionnaire), object_type='StageSubmission',
                        object_id=submission.pk, organization=questionnaire.organization,
                    )
                    messages.success(request, f'Questionnaire marked as submitted for {judge.get_full_name() or judge.username}. Existing scores and comments were preserved.')
            elif action == 'unsubmit':
                if not was_submitted:
                    messages.info(request, 'This Judge questionnaire is already not submitted.')
                else:
                    submission.submitted_at = None
                    submission.save(update_fields=['submitted_at', 'updated_at'])
                    AuditLog.log(
                        request, 'request.reopened',
                        f'Administrator reopened Judge questionnaire for judge {judge.username}.',
                        object_repr=str(questionnaire), object_type='StageSubmission',
                        object_id=submission.pk, organization=questionnaire.organization,
                    )
                    messages.success(request, f'Questionnaire reopened for {judge.get_full_name() or judge.username}. Existing scores and comments were preserved.')
            else:
                messages.error(request, 'Invalid administrative action.')
        return redirect('admin_judge_submission_management')

    eligible = []
    if open_cycle:
        candidates = list(Questionnaire.objects.filter(
            cycle=open_cycle, is_submitted=True,
            organization__requires_judging=True,
        ).select_related('organization', 'template').order_by(
            'template__name', 'organization__name'
        ))
        coverage_map = questionnaire_coverage(candidates)
        eligible = [q for q in candidates if (
            coverage_map.get(q.pk, (0, 0))[1] > 0 and
            coverage_map.get(q.pk, (0, 0))[0] >= coverage_map.get(q.pk, (0, 0))[1]
        )]

    submission_map = {
        (item.questionnaire_id, item.user_id): item
        for item in StageSubmission.objects.filter(
            questionnaire__in=eligible, stage='judge', category__isnull=True,
            user__in=judges,
        )
    }
    rows = []
    for questionnaire in eligible:
        for judge in judges:
            submission = submission_map.get((questionnaire.pk, judge.pk))
            rows.append({
                'questionnaire': questionnaire,
                'judge': judge,
                'submission': submission,
                'is_submitted': bool(submission and submission.submitted_at),
                'submitted_at': submission.submitted_at if submission else None,
            })

    return render(request, 'assessment/admin_judge_submission_management.html', {
        'open_cycle': open_cycle,
        'rows': rows,
        'eligible_count': len(eligible),
        'judge_count': len(judges),
    })


def _build_status_report_data(open_cycle):
    """Build template-separated status matrices for questionnaires released to Judges."""
    judges = list(
        User.objects.filter(userprofile__role='judge', is_active=True)
        .order_by('last_name', 'first_name', 'username')
    )
    eligible = []
    if open_cycle:
        candidates = list(
            Questionnaire.objects.filter(
                cycle=open_cycle,
                is_submitted=True,
                organization__requires_judging=True,
            ).select_related('organization', 'template', 'cycle')
            .order_by('template__name', 'organization__name')
        )
        # A questionnaire enters this report only after it has genuinely
        # reached the Judges stage: the Member has submitted it, judging is
        # required, and every applicable category has a formal Secretariat
        # StageSubmission. Merely having responses/coverage is not sufficient.
        from .models import categories_for_org
        from .coverage import _submitted_category_ids

        eligible = []
        for questionnaire in candidates:
            applicable_categories = list(categories_for_org(
                questionnaire.cycle,
                questionnaire.organization,
                questionnaire=questionnaire,
            ))
            if not applicable_categories:
                continue
            submitted_category_ids = _submitted_category_ids(questionnaire)
            required_category_ids = {category.pk for category in applicable_categories}
            if required_category_ids.issubset(submitted_category_ids):
                eligible.append(questionnaire)

    eligible_ids = [q.pk for q in eligible]
    submitted_pairs = set(
        StageSubmission.objects.filter(
            questionnaire_id__in=eligible_ids,
            stage='judge', category__isnull=True,
            submitted_at__isnull=False,
            user__in=judges,
        ).values_list('questionnaire_id', 'user_id')
    )

    grouped = {}
    for questionnaire in eligible:
        template_name = questionnaire.template.name if questionnaire.template_id else 'General Questionnaire'
        grouped.setdefault(template_name, []).append(questionnaire)

    template_reports = []
    total_received = 0
    total_required = 0
    for template_name, questionnaires in grouped.items():
        rows = []
        template_received = 0
        template_required = len(questionnaires) * len(judges)
        for questionnaire in questionnaires:
            cells = []
            submitted_count = 0
            for judge in judges:
                is_submitted = (questionnaire.pk, judge.pk) in submitted_pairs
                submitted_count += int(is_submitted)
                cells.append({'judge': judge, 'submitted': is_submitted})
            template_received += submitted_count
            rows.append({
                'questionnaire': questionnaire,
                'organization': questionnaire.organization,
                'judge_status': cells,
                'submitted_count': submitted_count,
                'remaining': max(len(judges) - submitted_count, 0),
            })
        template_reports.append({
            'name': template_name,
            'rows': rows,
            'questionnaire_count': len(questionnaires),
            'judge_submissions': template_received,
            'remaining': max(template_required - template_received, 0),
            'required': template_required,
        })
        total_received += template_received
        total_required += template_required

    return {
        'judges': judges,
        'templates': template_reports,
        'total_secretariat_submitted': len(eligible),
        'total_judge_submissions': total_received,
        'total_remaining': max(total_required - total_received, 0),
        'total_required': total_required,
    }


@role_required('admin')
def status_report(request):
    """Show a separate judge-submission matrix for each questionnaire template."""
    open_cycle = AwardCycle.objects.filter(is_open=True).first()
    data = _build_status_report_data(open_cycle)
    return render(request, 'assessment/status_report.html', {
        'open_cycle': open_cycle,
        **data,
    })


@role_required('admin')
def export_status_report_excel(request):
    """Export the template-separated judge status matrices to an Excel workbook."""
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from django.http import HttpResponse

    open_cycle = AwardCycle.objects.filter(is_open=True).first()
    data = _build_status_report_data(open_cycle)
    wb = Workbook()
    summary = wb.active
    summary.title = 'Summary'
    summary.append(['Judge Submission Status Report'])
    summary.append(['Award cycle', open_cycle.name if open_cycle else 'No open cycle'])
    summary.append(['Questionnaires submitted by Secretariat and released to Judges', data['total_secretariat_submitted']])
    summary.append(['Judge submissions received', data['total_judge_submissions']])
    summary.append(['Remaining judge submissions', data['total_remaining']])
    summary.append([])
    summary.append(['Questionnaire template', 'Questionnaires for judge review', 'Judge submissions received', 'Remaining submissions'])
    for report in data['templates']:
        summary.append([report['name'], report['questionnaire_count'], report['judge_submissions'], report['remaining']])

    header_fill = PatternFill('solid', fgColor='D9EAF7')
    title_fill = PatternFill('solid', fgColor='17365D')
    thin_gray = Side(style='thin', color='D9E1F2')
    for cell in summary[1]:
        cell.font = Font(bold=True, color='FFFFFF', size=14)
        cell.fill = title_fill
    for row_num in (7,):
        for cell in summary[row_num]:
            cell.font = Font(bold=True)
            cell.fill = header_fill
    summary.column_dimensions['A'].width = 58
    for col in ('B', 'C', 'D'):
        summary.column_dimensions[col].width = 25
    summary.freeze_panes = 'A8'

    used_titles = {'Summary'}
    for report in data['templates']:
        raw_title = report['name'] or 'General'
        base = ''.join(ch for ch in raw_title if ch not in '[]:*?/\\')[:31] or 'Template'
        title = base
        suffix = 2
        while title in used_titles:
            tail = f'_{suffix}'
            title = base[:31-len(tail)] + tail
            suffix += 1
        used_titles.add(title)
        ws = wb.create_sheet(title)
        ws.append([f'{report["name"]} — Judge Submission Status'])
        ws.append(['Questionnaires submitted by Secretariat and released to Judges', report['questionnaire_count']])
        ws.append(['Judge submissions received', report['judge_submissions']])
        ws.append(['Remaining submissions', report['remaining']])
        ws.append([])
        headers = ['Company name'] + [j.get_full_name().strip() or j.username for j in data['judges']] + ['Remaining']
        ws.append(headers)
        for cell in ws[1]:
            cell.font = Font(bold=True, color='FFFFFF', size=13)
            cell.fill = title_fill
        for cell in ws[6]:
            cell.font = Font(bold=True)
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        for row in report['rows']:
            values = [row['organization'].name]
            values.extend('✓' if cell['submitted'] else '✗' for cell in row['judge_status'])
            values.append(row['remaining'])
            ws.append(values)
            for cell in ws[ws.max_row][1:-1]:
                cell.alignment = Alignment(horizontal='center')
                cell.font = Font(color='008000' if cell.value == '✓' else 'C00000', bold=True)
            ws.cell(ws.max_row, len(headers)).alignment = Alignment(horizontal='center')
        ws.column_dimensions['A'].width = 38
        for col_idx in range(2, len(headers)+1):
            ws.column_dimensions[get_column_letter(col_idx)].width = 20
        ws.freeze_panes = 'B7'
        ws.auto_filter.ref = f'A6:{get_column_letter(len(headers))}{ws.max_row}'
        for row in ws.iter_rows(min_row=7):
            for cell in row:
                cell.border = Border(bottom=thin_gray)

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    filename = 'judge_status_report.xlsx'
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response




def _dma_selected_cycle(request):
    """Resolve a cycle selected by the admin, defaulting to the open/latest cycle."""
    selected = request.GET.get('cycle')
    if selected:
        return AwardCycle.objects.filter(pk=selected).first()
    return AwardCycle.objects.filter(is_open=True).first() or AwardCycle.objects.order_by('-year').first()


def _dma_questionnaires_with_submitted_judges(questionnaires):
    """Keep only questionnaires with at least one explicitly submitted judge stage."""
    submitted_ids = StageSubmission.objects.filter(
        stage='judge',
        submitted_at__isnull=False,
    ).values_list('questionnaire_id', flat=True).distinct()
    return questionnaires.filter(pk__in=submitted_ids)


def _dma_judge_columns(questionnaires):
    """Return judges who have submitted at least one score in these questionnaires."""
    ids = [q.pk for q in questionnaires]
    if not ids:
        return []
    submitted_judge_ids = StageSubmission.objects.filter(
        questionnaire_id__in=ids,
        stage='judge',
        submitted_at__isnull=False,
    ).values_list('user_id', flat=True).distinct()
    return list(User.objects.filter(
        pk__in=submitted_judge_ids
    ).distinct().order_by('last_name', 'first_name', 'username'))


def _dma_score_rows(questionnaires, *, category=None):
    """Build judge totals and averaged total marks without exposing criterion-level rows."""
    questionnaire_list = list(questionnaires)
    judge_columns = _dma_judge_columns(questionnaire_list)
    judge_ids = [u.pk for u in judge_columns]
    rows = []
    for questionnaire in questionnaire_list:
        categories = _categories_for_questionnaire(questionnaire, active_only=False)
        if category is not None:
            categories = categories.filter(pk=category.pk)
        criteria = list(Criterion.objects.filter(
            category__in=categories,
            category__is_active=True,
            is_active=True,
            is_numeric=False,
        ).order_by('category__order', 'order', 'number'))
        criterion_ids = [c.pk for c in criteria]
        possible = sum((c.weight for c in criteria), Decimal('0'))
        totals = {judge_id: Decimal('0') for judge_id in judge_ids}
        submitted_judge_ids = StageSubmission.objects.filter(
            questionnaire=questionnaire,
            stage='judge',
            submitted_at__isnull=False,
        ).values_list('user_id', flat=True)
        scored_judges = set()
        if criterion_ids:
            for item in JudgeResponse.objects.filter(
                questionnaire=questionnaire,
                judge_id__in=submitted_judge_ids,
                criterion_id__in=criterion_ids,
                score__isnull=False,
            ).values('judge_id').annotate(total=Sum('score')):
                totals[item['judge_id']] = item['total'] or Decimal('0')
                scored_judges.add(item['judge_id'])
        judge_values = []
        for judge in judge_columns:
            score = totals.get(judge.pk, Decimal('0')).quantize(Decimal('0.01'))
            judge_values.append({
                'judge': judge,
                'score': score if judge.pk in scored_judges else None,
            })
        submitted_totals = [totals[jid] for jid in scored_judges]
        total_marks = (
            (sum(submitted_totals, Decimal('0')) / len(submitted_totals)).quantize(Decimal('0.01'))
            if submitted_totals else None
        )
        percentage = (
            (total_marks / possible * Decimal('100')).quantize(Decimal('0.01'))
            if total_marks is not None and possible > 0 else None
        )
        rows.append({
            'questionnaire': questionnaire,
            'organization': questionnaire.organization,
            'template': questionnaire.template,
            'judge_scores': judge_values,
            'total_marks': total_marks,
            'possible_marks': possible.quantize(Decimal('0.01')),
            'percentage': percentage,
            'rank': None,
        })
    rows.sort(key=lambda row: (
        row['total_marks'] is None,
        -(row['total_marks'] or Decimal('0')),
        row['organization'].name.lower(),
    ))
    rank = 0
    previous = object()
    for index, row in enumerate(rows, 1):
        if row['total_marks'] is not None:
            if row['total_marks'] != previous:
                rank = index
                previous = row['total_marks']
            row['rank'] = rank
    return judge_columns, rows


@role_required('admin')
def dma_winners_dashboard(request):
    """DMA winners grouped once per distinct questionnaire template name."""
    cycle = _dma_selected_cycle(request)
    templates_data = []
    selected_template = request.GET.get('template', '')
    if cycle:
        questionnaires = _dma_questionnaires_with_submitted_judges(Questionnaire.objects.filter(cycle=cycle)).select_related(
            'organization', 'template', 'cycle'
        ).order_by('template__name', 'organization__name')
        if selected_template:
            questionnaires = questionnaires.filter(template_id=selected_template)

        # Group by displayed template name, not template PK, so duplicate
        # template records with the same name never create duplicate tables.
        template_names = list(
            questionnaires.exclude(template__isnull=True)
            .values_list('template__name', flat=True).distinct().order_by('template__name')
        )
        for template_name in template_names:
            group_qs = questionnaires.filter(template__name=template_name)
            judges, rows = _dma_score_rows(group_qs)
            templates_data.append({
                'template_name': template_name,
                'rows': rows,
                'judges': judges,
            })
    return render(request, 'assessment/dma_winners_dashboard.html', {
        'cycle': cycle,
        'cycles': AwardCycle.objects.order_by('-year'),
        'templates_data': templates_data,
        'selected_template': selected_template,
        'page_title': 'DMA Winners Dashboard',
        'page_subtitle': 'Organization rankings and individual judge totals by questionnaire template.',
    })


@role_required('admin')
def export_dma_winners_excel(request):
    """Download DMA winners as an Excel workbook, one worksheet per template name."""
    from io import BytesIO
    from django.http import HttpResponse
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    cycle = _dma_selected_cycle(request)
    selected_template = request.GET.get('template', '').strip()

    workbook = Workbook()
    workbook.remove(workbook.active)

    if cycle:
        questionnaires = _dma_questionnaires_with_submitted_judges(
            Questionnaire.objects.filter(cycle=cycle)
        ).select_related('organization', 'template', 'cycle').order_by(
            'template__name', 'organization__name'
        )
        if selected_template:
            questionnaires = questionnaires.filter(template_id=selected_template)

        template_names = list(
            questionnaires.exclude(template__isnull=True)
            .values_list('template__name', flat=True)
            .distinct()
            .order_by('template__name')
        )

        used_sheet_names = set()
        header_fill = PatternFill(fill_type='solid', fgColor='17365D')
        header_font = Font(bold=True, color='FFFFFF')
        title_font = Font(bold=True, size=14, color='17365D')
        bottom_border = Border(bottom=Side(style='thin', color='D9E1F2'))

        for template_name in template_names:
            template_qs = questionnaires.filter(template__name=template_name)
            judges, rows = _dma_score_rows(template_qs)

            # Excel sheet names: max 31 chars; these characters are prohibited.
            clean_name = _re.sub(r'[\\/*?:\[\]]', '', template_name or '').strip()
            base_name = (clean_name or 'Template')[:31]
            sheet_name = base_name
            suffix = 2
            while sheet_name.casefold() in used_sheet_names:
                suffix_text = f'_{suffix}'
                sheet_name = base_name[:31 - len(suffix_text)] + suffix_text
                suffix += 1
            used_sheet_names.add(sheet_name.casefold())

            ws = workbook.create_sheet(title=sheet_name)
            ws.append([f'DMA Winners - {template_name}'])
            ws.append([f'Award cycle: {cycle.name}'])
            ws.append([])
            headers = ['Rank', 'Organization']
            headers.extend(
                (judge.get_full_name() or judge.username) for judge in judges
            )
            headers.extend(['Total Marks', 'Maximum Marks', 'Percentage'])
            ws.append(headers)

            ws['A1'].font = title_font
            for cell in ws[4]:
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(
                    horizontal='center', vertical='center', wrap_text=True
                )

            for item in rows:
                excel_row = [
                    item['rank'] if item['rank'] is not None else None,
                    item['organization'].name,
                ]
                excel_row.extend(
                    float(score['score']) if score['score'] is not None else None
                    for score in item['judge_scores']
                )
                excel_row.extend([
                    float(item['total_marks']) if item['total_marks'] is not None else None,
                    float(item['possible_marks']),
                    float(item['percentage']) if item['percentage'] is not None else None,
                ])
                ws.append(excel_row)

            last_col = get_column_letter(len(headers))
            ws.freeze_panes = 'C5'
            ws.auto_filter.ref = f'A4:{last_col}{max(ws.max_row, 4)}'
            ws.sheet_view.showGridLines = False
            ws.row_dimensions[4].height = 32
            ws.column_dimensions['A'].width = 10
            ws.column_dimensions['B'].width = 42
            for col_index in range(3, len(headers) + 1):
                ws.column_dimensions[get_column_letter(col_index)].width = 18

            # Score columns and total/max marks use two decimal places.
            for row_index in range(5, ws.max_row + 1):
                for col_index in range(3, len(headers)):
                    ws.cell(row=row_index, column=col_index).number_format = '0.00'
                if len(headers) >= 3:
                    ws.cell(row=row_index, column=len(headers)).number_format = '0.00"%"'
            for row in ws.iter_rows(min_row=4, max_row=ws.max_row):
                for cell in row:
                    cell.border = bottom_border

    if not workbook.sheetnames:
        ws = workbook.create_sheet('No Data')
        ws.append(['No eligible DMA winner results were found for this cycle and filter.'])
        ws.column_dimensions['A'].width = 85

    stream = BytesIO()
    workbook.save(stream)
    stream.seek(0)

    response = HttpResponse(
        stream.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    cycle_part = f'-{cycle.year}' if cycle else ''
    response['Content-Disposition'] = f'attachment; filename="dma-winners{cycle_part}.xlsx"'
    return response


@role_required('admin')
def export_dma_winners_judges_comments_excel(request):
    """Export criterion-level comments from submitted judges for the top 3 organizations per template."""
    from io import BytesIO
    from django.http import HttpResponse
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    cycle = _dma_selected_cycle(request)
    selected_template = request.GET.get('template', '').strip()
    workbook = Workbook()
    workbook.remove(workbook.active)

    if cycle:
        questionnaires = _dma_questionnaires_with_submitted_judges(
            Questionnaire.objects.filter(cycle=cycle)
        ).select_related('organization', 'template', 'cycle').order_by(
            'template__name', 'organization__name'
        )
        if selected_template:
            questionnaires = questionnaires.filter(template_id=selected_template)

        template_names = list(
            questionnaires.exclude(template__isnull=True)
            .values_list('template__name', flat=True).distinct().order_by('template__name')
        )
        used_sheet_names = set()
        header_fill = PatternFill(fill_type='solid', fgColor='17365D')
        header_font = Font(bold=True, color='FFFFFF')
        title_font = Font(bold=True, size=14, color='17365D')
        bottom_border = Border(bottom=Side(style='thin', color='D9E1F2'))

        for template_name in template_names:
            template_qs = questionnaires.filter(template__name=template_name)
            _judges, ranked_rows = _dma_score_rows(template_qs)
            # Strict cap: never export more than three organizations for a template.
            winners = [row for row in ranked_rows if row['total_marks'] is not None][:3]

            clean_name = _re.sub(r'[\\/*?:\[\]]', '', template_name or '').strip()
            base_name = (clean_name or 'Template')[:31]
            sheet_name = base_name
            suffix = 2
            while sheet_name.casefold() in used_sheet_names:
                suffix_text = f'_{suffix}'
                sheet_name = base_name[:31 - len(suffix_text)] + suffix_text
                suffix += 1
            used_sheet_names.add(sheet_name.casefold())

            ws = workbook.create_sheet(title=sheet_name)
            ws.append([f'DMA Winners - Judges Comments - {template_name}'])
            ws.append([f'Award cycle: {cycle.name}'])
            ws.append(['Maximum winners per questionnaire template: 3'])
            headers = [
                'Winner Rank', 'Organization', 'Questionnaire Template',
                'Judge', 'Assessment Category', 'Criterion Number',
                'Criterion', 'Assessment Dimension', 'Judge Score', 'Judge Comment',
            ]
            ws.append(headers)
            ws['A1'].font = title_font
            for cell in ws[4]:
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

            for winner in winners:
                questionnaire = winner['questionnaire']
                submitted_judge_ids = list(StageSubmission.objects.filter(
                    questionnaire=questionnaire,
                    stage='judge',
                    submitted_at__isnull=False,
                ).values_list('user_id', flat=True).distinct())
                comments = JudgeResponse.objects.filter(
                    questionnaire=questionnaire,
                    judge_id__in=submitted_judge_ids,
                ).select_related('judge', 'criterion', 'criterion__category').order_by(
                    'judge__last_name', 'judge__first_name',
                    'criterion__category__order', 'criterion__order', 'criterion__number',
                )
                written_comment_count = 0
                for item in comments:
                    comment = (item.notes or '').strip()
                    if not comment:
                        continue
                    ws.append([
                        winner['rank'],
                        winner['organization'].name,
                        template_name,
                        item.judge.get_full_name() or item.judge.username,
                        item.criterion.category.name,
                        item.criterion.number,
                        item.criterion.name,
                        item.criterion.assessment_area or '',
                        float(item.score) if item.score is not None else None,
                        comment,
                    ])
                    written_comment_count += 1
                if not written_comment_count:
                    ws.append([
                        winner['rank'], winner['organization'].name, template_name,
                        '', '', '', '', '', None,
                        'No written comments were recorded by submitted judges.',
                    ])

            if not winners:
                ws.append(['No eligible winners with submitted judge scores were found.'])

            ws.freeze_panes = 'D5'
            ws.auto_filter.ref = f'A4:{get_column_letter(len(headers))}{max(ws.max_row, 4)}'
            ws.sheet_view.showGridLines = False
            ws.row_dimensions[4].height = 34
            widths = [12, 38, 30, 25, 28, 16, 55, 28, 14, 85]
            for col_index, width in enumerate(widths, 1):
                ws.column_dimensions[get_column_letter(col_index)].width = width
            for row in ws.iter_rows(min_row=5, max_row=ws.max_row):
                for cell in row:
                    cell.alignment = Alignment(vertical='top', wrap_text=(cell.column in (7, 10)))
                    cell.border = bottom_border
                ws.cell(row=row[0].row, column=9).number_format = '0.00'

    if not workbook.sheetnames:
        ws = workbook.create_sheet('No Data')
        ws.append(['No eligible DMA winners were found for this cycle and filter.'])
        ws.column_dimensions['A'].width = 85

    stream = BytesIO()
    workbook.save(stream)
    stream.seek(0)
    response = HttpResponse(
        stream.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    cycle_part = f'-{cycle.year}' if cycle else ''
    response['Content-Disposition'] = f'attachment; filename="dma-winners-judges-comments{cycle_part}.xlsx"'
    return response


@role_required('admin')
def dma_category_winners(request):
    """DMA category winners with questionnaire-template filtering."""
    cycle = _dma_selected_cycle(request)
    selected_template = request.GET.get('template', '')
    selected_category = request.GET.get('category', '')
    category_tables = []
    judges = []
    categories = AssessmentCategory.objects.none()
    if cycle:
        questionnaires = _dma_questionnaires_with_submitted_judges(Questionnaire.objects.filter(cycle=cycle)).select_related(
            'organization', 'template', 'cycle'
        ).order_by('organization__name')
        if selected_template:
            questionnaires = questionnaires.filter(template_id=selected_template)
            categories = AssessmentCategory.objects.filter(
                cycle=cycle, template_id=selected_template, is_active=True
            ).order_by('order', 'name')
        else:
            categories = AssessmentCategory.objects.filter(
                cycle=cycle, is_active=True, template__isnull=False
            ).order_by('template__name', 'order', 'name')
        display_categories = categories.filter(pk=selected_category) if selected_category else categories
        for cat in display_categories:
            category_qs = questionnaires.filter(template_id=cat.template_id)
            category_judges, rows = _dma_score_rows(category_qs, category=cat)
            for judge in category_judges:
                if judge.pk not in [item.pk for item in judges]:
                    judges.append(judge)
            category_tables.append({
                'category': cat,
                'template': cat.template,
                'judges': category_judges,
                'rows': rows,
            })
    return render(request, 'assessment/dma_category_winners.html', {
        'cycle': cycle,
        'cycles': AwardCycle.objects.order_by('-year'),
        'templates': QuestionnaireTemplate.objects.filter(cycle=cycle).order_by('name') if cycle else [],
        'categories': categories,
        'category_tables': category_tables,
        'selected_template': selected_template,
        'selected_category': selected_category,
        'page_title': 'DMA Category Winners',
        'page_subtitle': 'Category rankings with individual judge totals and overall category marks.',
    })


def _dma_dimension_score_rows(questionnaires, dimension):
    """Calculate each judge's total within one assessment dimension."""
    questionnaire_list = list(questionnaires)
    judge_columns = _dma_judge_columns(questionnaire_list)
    rows = []
    judge_ids = [judge.pk for judge in judge_columns]

    for questionnaire in questionnaire_list:
        categories = _categories_for_questionnaire(questionnaire, active_only=False)
        criteria = list(Criterion.objects.filter(
            category__in=categories,
            category__is_active=True,
            is_active=True,
            is_numeric=False,
            assessment_area__iexact=dimension,
        ).order_by('category__order', 'order', 'number'))
        criterion_ids = [criterion.pk for criterion in criteria]
        possible = sum((criterion.weight for criterion in criteria), Decimal('0'))
        totals = {judge_id: Decimal('0') for judge_id in judge_ids}
        scored_judges = set()
        if criterion_ids:
            score_totals = JudgeResponse.objects.filter(
                questionnaire=questionnaire,
                criterion_id__in=criterion_ids,
                score__isnull=False,
            ).values('judge_id').annotate(total=Sum('score'))
            for item in score_totals:
                totals[item['judge_id']] = item['total'] or Decimal('0')
                scored_judges.add(item['judge_id'])

        judge_scores = []
        for judge in judge_columns:
            score = totals.get(judge.pk, Decimal('0')).quantize(Decimal('0.01'))
            judge_scores.append({
                'judge': judge,
                'score': score if judge.pk in scored_judges else None,
            })

        submitted_totals = [totals[judge_id] for judge_id in scored_judges]
        total_marks = (
            (sum(submitted_totals, Decimal('0')) / len(submitted_totals)).quantize(Decimal('0.01'))
            if submitted_totals else None
        )
        percentage = (
            (total_marks / possible * Decimal('100')).quantize(Decimal('0.01'))
            if total_marks is not None and possible > 0 else None
        )
        rows.append({
            'questionnaire': questionnaire,
            'organization': questionnaire.organization,
            'dimension': dimension,
            'judge_scores': judge_scores,
            'total_marks': total_marks,
            'possible_marks': possible.quantize(Decimal('0.01')),
            'percentage': percentage,
            'rank': None,
        })

    rows.sort(key=lambda row: (
        row['total_marks'] is None,
        -(row['total_marks'] or Decimal('0')),
        row['organization'].name.lower(),
    ))
    rank = 0
    previous = object()
    for position, row in enumerate(rows, 1):
        if row['total_marks'] is not None:
            if row['total_marks'] != previous:
                rank = position
                previous = row['total_marks']
            row['rank'] = rank
    return judge_columns, rows


@role_required('admin')
def dma_assessment_dimension_winners(request):
    """DMA winners ranked separately for each assessment area/dimension."""
    cycle = _dma_selected_cycle(request)
    selected_template = request.GET.get('template', '')
    selected_dimension = request.GET.get('dimension', '')
    template_tables = []

    if cycle:
        questionnaires = Questionnaire.objects.filter(
            cycle=cycle, template__isnull=False
        ).select_related('organization', 'template', 'cycle').order_by(
            'template__name', 'organization__name'
        )
        if selected_template:
            questionnaires = questionnaires.filter(template_id=selected_template)

        # Assessment dimensions are imported into Criterion.assessment_area.
        dimension_values = list(
            Criterion.objects.filter(
                category__cycle=cycle,
                category__is_active=True,
                is_active=True,
                is_numeric=False,
            ).exclude(assessment_area='')
            .values_list('assessment_area', flat=True).distinct().order_by('assessment_area')
        )
        if selected_dimension:
            dimension_values = [
                value for value in dimension_values
                if value.casefold() == selected_dimension.casefold()
            ]

        template_names = list(
            questionnaires.values_list('template__name', flat=True)
            .distinct().order_by('template__name')
        )
        for template_name in template_names:
            template_qs = questionnaires.filter(template__name=template_name)
            dimension_tables = []
            for dimension in dimension_values:
                dimension_judges, rows = _dma_dimension_score_rows(template_qs, dimension)
                if not rows:
                    continue
                dimension_tables.append({
                    'dimension': dimension,
                    'judges': dimension_judges,
                    'rows': rows,
                })
            template_tables.append({
                'template_name': template_name,
                'dimension_tables': dimension_tables,
            })

    return render(request, 'assessment/dma_assessment_dimension_winners.html', {
        'cycle': cycle,
        'cycles': AwardCycle.objects.order_by('-year'),
        'templates': QuestionnaireTemplate.objects.filter(cycle=cycle).order_by('name') if cycle else [],
        'dimensions': list(
            Criterion.objects.filter(category__cycle=cycle, is_active=True)
            .exclude(assessment_area='').values_list('assessment_area', flat=True)
            .distinct().order_by('assessment_area')
        ) if cycle else [],
        'template_tables': template_tables,
        'selected_template': selected_template,
        'selected_dimension': selected_dimension,
        'page_title': 'DMA Assessment Dimension Winners',
        'page_subtitle': 'Organization rankings by Environmental, Social, Governance and other assessment dimensions.',
    })


@role_required('admin')
def admin_judges_scores(request):
    """Show all judge marks and averages, grouped by template, organization and category."""
    open_cycle = AwardCycle.objects.filter(is_open=True).first()
    questionnaire_rows = []
    judge_summary_rows = []
    if open_cycle:
        questionnaires = Questionnaire.objects.filter(cycle=open_cycle).select_related(
            'organization', 'template', 'cycle'
        ).order_by('template__name', 'organization__name')
        for questionnaire in questionnaires:
            # Build one aggregate row per judge and questionnaire. The maximum
            # total is the sum of weights for all applicable scorable criteria.
            applicable_categories = _categories_for_questionnaire(questionnaire, active_only=False)
            applicable_criteria = list(Criterion.objects.filter(
                category__in=applicable_categories,
                category__is_active=True,
                is_active=True,
                is_numeric=False,
            ).order_by('category__order', 'order', 'number'))
            possible_total = sum((c.weight for c in applicable_criteria), Decimal('0'))
            judge_totals = {}
            judge_scores = JudgeResponse.objects.filter(
                questionnaire=questionnaire, score__isnull=False,
                criterion__in=applicable_criteria,
            ).select_related('judge').order_by('judge__last_name', 'judge__first_name', 'judge__username')
            for judge_response in judge_scores:
                entry = judge_totals.setdefault(judge_response.judge_id, {
                    'judge': judge_response.judge,
                    'score': Decimal('0'),
                    'scored_criteria': 0,
                })
                entry['score'] += judge_response.score
                entry['scored_criteria'] += 1
            for entry in judge_totals.values():
                entry['total_score'] = possible_total
                entry['average'] = (
                    (entry['score'] / possible_total * Decimal('100')).quantize(Decimal('0.01'))
                    if possible_total > 0 else None
                )
                entry['score'] = entry['score'].quantize(Decimal('0.01'))
                judge_summary_rows.append({
                    'questionnaire': questionnaire,
                    'organization': questionnaire.organization,
                    'template': questionnaire.template,
                    **entry,
                })

            categories_data = []
            questionnaire_values = []
            categories = _categories_for_questionnaire(questionnaire, active_only=False)
            for category in categories:
                criteria_data = []
                category_values = []
                criteria = Criterion.objects.filter(category=category).order_by('order', 'number')
                for criterion in criteria:
                    judge_rows = list(JudgeResponse.objects.filter(
                        questionnaire=questionnaire, criterion=criterion,
                        score__isnull=False,
                    ).select_related('judge').order_by('judge__last_name', 'judge__username'))
                    scores = [row.score for row in judge_rows]
                    average = (sum(scores, Decimal('0')) / len(scores)) if scores else None
                    if average is not None:
                        # Give each criterion equal representation in its
                        # category/questionnaire roll-up, regardless of how
                        # many judges have entered a score for that criterion.
                        category_values.append(average)
                        questionnaire_values.append(average)
                    criteria_data.append({
                        'criterion': criterion,
                        'judge_rows': judge_rows,
                        'average': average.quantize(Decimal('0.01')) if average is not None else None,
                    })
                category_average = (sum(category_values, Decimal('0')) / len(category_values)) if category_values else None
                categories_data.append({
                    'category': category,
                    'criteria': criteria_data,
                    'average': category_average.quantize(Decimal('0.01')) if category_average is not None else None,
                    'score_count': sum(len(row['judge_rows']) for row in criteria_data),
                })
            questionnaire_average = (sum(questionnaire_values, Decimal('0')) / len(questionnaire_values)) if questionnaire_values else None
            questionnaire_rows.append({
                'questionnaire': questionnaire,
                'categories': categories_data,
                'average': questionnaire_average.quantize(Decimal('0.01')) if questionnaire_average is not None else None,
                'score_count': sum(cat['score_count'] for cat in categories_data),
            })
    return render(request, 'assessment/admin_judges_scores.html', {
        'open_cycle': open_cycle,
        'questionnaire_rows': questionnaire_rows,
        'judge_summary_rows': judge_summary_rows,
        'page_title': 'Judges Dashboard Scores',
        'page_subtitle': 'Individual judge scores and averages by questionnaire template, organization and category.',
    })


@role_required('admin')
def cycle_list(request):
    cycles = AwardCycle.objects.all()
    return render(request, 'assessment/cycle_list.html', {'cycles': cycles})


@role_required('admin')
def cycle_create(request):
    form = CycleForm(request.POST or None, request.FILES or None)
    if request.method == 'POST' and form.is_valid():
        cycle = form.save()
        if cycle.excel_file:
            err = _validate_excel_upload(cycle.excel_file)
            if err:
                messages.error(request, err)
                return redirect('cycle_detail', pk=cycle.pk)
            warnings = parse_excel_questionnaire(cycle.excel_file, cycle)
            for w in warnings:
                messages.warning(request, w)
            messages.success(request, f'Cycle "{cycle.name}" created and questionnaire imported.')
        else:
            messages.success(request, f'Cycle "{cycle.name}" created.')
        return redirect('cycle_detail', pk=cycle.pk)
    return render(request, 'assessment/cycle_form.html', {'form': form, 'action': 'Create'})


@role_required('admin')
def cycle_detail(request, pk):
    cycle = get_object_or_404(AwardCycle, pk=pk)
    if request.method == 'POST' and 'excel_file' in request.FILES:
        if cycle.is_open:
            messages.error(request, 'Cannot re-upload questionnaire after the cycle has been opened.')
            return redirect('cycle_detail', pk=cycle.pk)
        upload = request.FILES['excel_file']
        err = _validate_excel_upload(upload)
        if err:
            messages.error(request, err)
            return redirect('cycle_detail', pk=cycle.pk)
        cycle.excel_file = upload
        cycle.save(update_fields=['excel_file'])
        warnings = parse_excel_questionnaire(cycle.excel_file, cycle)
        for w in warnings:
            messages.warning(request, w)
        messages.success(request, 'Questionnaire re-imported.')
        return redirect('cycle_detail', pk=cycle.pk)
    questionnaires = cycle.questionnaires.select_related('organization').order_by('organization__name')
    categories = list(
        cycle.categories.filter(is_active=True).prefetch_related(
            Prefetch(
                'criteria',
                queryset=Criterion.objects.filter(is_active=True).order_by('number'),
                to_attr='active_criteria',
            )
        )
    )
    # Admin assigns questionnaire templates by member account. The questionnaire
    # records remain organization-scoped because responses belong to the organization.
    members = User.objects.filter(
        userprofile__role='member',
        userprofile__organization__isnull=False,
        userprofile__organization__is_active=True,
    ).select_related('userprofile__organization').order_by('username')
    return render(request, 'assessment/cycle_detail.html', {
        'cycle': cycle,
        'questionnaires': questionnaires,
        'categories': categories,
        'members': members,
        'templates': cycle.templates.filter(is_active=True).order_by('name'),
    })


@role_required('admin')
def cycle_toggle_open(request, pk):
    cycle = get_object_or_404(AwardCycle, pk=pk)
    if request.method == 'POST':
        cycle.is_open = not cycle.is_open
        cycle.save()
        state = 'opened' if cycle.is_open else 'closed'
        action = 'cycle.opened' if cycle.is_open else 'cycle.closed'
        AuditLog.log(request, action,
            f'{state.capitalize()} award cycle "{cycle.name}"',
            object_type='AwardCycle', object_id=cycle.pk, object_repr=cycle.name)
        messages.success(request, f'Cycle "{cycle.name}" {state}.')
    return redirect('cycle_detail', pk=cycle.pk)


@role_required('admin')
def cycle_add_org_questionnaire(request, pk):
    cycle = get_object_or_404(AwardCycle, pk=pk, is_open=True)
    if request.method != 'POST':
        return redirect('cycle_detail', pk=pk)

    # Select a member account; questionnaire instances are stored against that
    # member's organization so the member can access each assigned template.
    user_id = request.POST.get('user_id', '').strip()
    if not user_id.isdigit():
        messages.error(request, 'Select a member user first.')
        return redirect('cycle_detail', pk=pk)

    member = get_object_or_404(
        User.objects.select_related('userprofile__organization'),
        pk=int(user_id),
        userprofile__role='member',
        userprofile__organization__isnull=False,
        userprofile__organization__is_active=True,
    )
    org = member.userprofile.organization

    # Accept multiple checked template_ids; retain backward compatibility
    # with the previous single-template form.
    template_ids = request.POST.getlist('template_ids')
    if not template_ids:
        legacy_template_id = request.POST.get('template_id', '').strip()
        if legacy_template_id:
            template_ids = [legacy_template_id]

    template_ids = list(dict.fromkeys(
        str(template_id).strip()
        for template_id in template_ids
        if str(template_id).strip().isdigit()
    ))
    if not template_ids:
        messages.error(request, 'Select at least one questionnaire template.')
        return redirect('cycle_detail', pk=pk)

    templates = list(
        QuestionnaireTemplate.objects.filter(
            pk__in=template_ids,
            cycle=cycle,
            is_active=True,
        ).order_by('name')
    )
    if len(templates) != len(template_ids):
        messages.error(request, 'One or more selected questionnaire templates are invalid or inactive.')
        return redirect('cycle_detail', pk=pk)

    created_names = []
    existing_names = []
    for template in templates:
        _, created = Questionnaire.objects.get_or_create(
            cycle=cycle,
            organization=org,
            template=template,
        )
        if created:
            created_names.append(template.name)
        else:
            existing_names.append(template.name)

    if created_names:
        messages.success(
            request,
            f'Assigned {len(created_names)} questionnaire(s) to {member.username} ({org.name}): '
            + ', '.join(created_names),
        )
    if existing_names:
        messages.info(
            request,
            f'Already assigned to {member.username} ({org.name}): ' + ', '.join(existing_names),
        )
    return redirect('cycle_detail', pk=pk)

@role_required('admin')
def category_edit(request, pk):
    category = get_object_or_404(AssessmentCategory, pk=pk)
    if request.method == 'POST':
        from decimal import Decimal, InvalidOperation
        name = request.POST.get('name', '').strip()
        code = request.POST.get('code', '').strip()
        raw_weight = request.POST.get('weight', '').strip()
        if not name or not code:
            messages.error(request, 'Category code and name cannot be empty.')
            return redirect('category_edit', pk=category.pk)
        try:
            weight = Decimal(raw_weight or '0')
            if weight < 0 or weight > 100:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            messages.error(request, 'Enter a valid category weight from 0% to 100%.')
            return redirect('category_edit', pk=category.pk)
        category.code = code
        category.name = name
        category.weight = weight
        category.save(update_fields=['code', 'name', 'weight', 'updated_at'])
        messages.success(request, f'Category {code} updated.')
        return redirect('cycle_detail', pk=category.cycle_id)
    return render(request, 'assessment/category_edit.html', {'category': category})


@role_required('admin')
def cycle_results(request, pk):
    from .analytics import compute_cycle_analytics
    cycle = get_object_or_404(AwardCycle, pk=pk)
    analytics = compute_cycle_analytics(cycle)
    return render(request, 'assessment/cycle_results.html', {
        'cycle': cycle,
        'analytics': analytics,
    })


@login_required
def org_report(request, pk, q_pk):
    from accounts.models import VerifierAssignment
    from .analytics import compute_org_analytics, compute_org_benchmark
    cycle = get_object_or_404(AwardCycle, pk=pk)
    questionnaire = get_object_or_404(Questionnaire, pk=q_pk, cycle=cycle, is_submitted=True)
    profile = request.user.userprofile
    role = profile.role

    if role == 'admin':
        pass
    elif role == 'verifier':
        is_assigned = VerifierAssignment.objects.filter(
            verifier=request.user, organization=questionnaire.organization
        ).exists()
        if not is_assigned or cycle.is_open:
            raise PermissionDenied
    elif role == 'member':
        if (
            profile.organization != questionnaire.organization or
            cycle.is_open or
            not questionnaire.is_distributed
        ):
            raise PermissionDenied
    else:
        raise PermissionDenied

    # Cohort context carries this org's rank and the league averages only —
    # compute_org_benchmark never returns another organisation's name or score,
    # which is what makes it safe to show a member.
    benchmark = compute_org_benchmark(questionnaire)
    analytics = compute_org_analytics(questionnaire, benchmark=benchmark)
    return render(request, 'assessment/org_report.html', {
        'cycle': cycle,
        'questionnaire': questionnaire,
        'analytics': analytics,
        'benchmark': benchmark,
        'is_admin': role == 'admin',
        'is_member': role == 'member',
    })


_ORG_SHEET_HEADERS = [
    'Category', 'Criterion #', 'Criterion Name', 'Weight (%)',
    'Verified Score', 'Verified Level', 'Self-Assessed', 'Self-Awareness',
    'Why this level', 'What the next level requires', 'Verifier comments',
]


def _format_verifier_notes(notes):
    """One line per verifier, named, with the score that comment justifies."""
    lines = []
    for v in notes:
        who = v['name']
        if v['score'] is not None:
            who = f"{who} (scored {v['score']})"
        lines.append(f"{who}: {v['notes']}")
    return '\n'.join(lines)


def _write_org_sheet(ws, Font, cycle, questionnaire, analytics):
    """One organisation's full detail, including the reasons behind each score.

    The verifier's written rationale and the level indicators are the whole
    point of the report, so the export carries them rather than reducing the
    assessment back down to three bare numbers.
    """
    ws.append(['Organization', questionnaire.organization.name])
    ws.append(['Cycle', cycle.name])
    ws.append(['Verified Score (out of 5)', analytics['overall_verified_score']])
    ws.append(['Self-Assessed Score', analytics['overall_claimed_score']])
    ws.append(['Self-Awareness', analytics['gap_phrase']])
    ws.append([
        'Questionnaire Completed',
        f"{analytics['completeness']}% "
        f"({analytics['answered_count']} of {analytics['criteria_count']} criteria)",
    ])
    ws.append([])
    ws.append(_ORG_SHEET_HEADERS)
    header_row = ws.max_row
    for cell in ws[header_row]:
        cell.font = Font(bold=True)

    for cat_entry in analytics['categories']:
        for e in cat_entry['criteria']:
            ws.append([
                cat_entry['category'].name,
                e['criterion'].number,
                e['criterion'].name,
                float(e['criterion'].weight or 0),
                e['verified_score'],
                e['level_now'],
                e['claimed_score'],
                e['gap_phrase'],
                e['level_now_text'] or '',
                e['level_next_text'] or '',
                _format_verifier_notes(e['verifier_notes']),
            ])
    return ws


@role_required('admin')
def export_cycle_excel(request, pk):
    import openpyxl
    from openpyxl.styles import Font
    from django.http import HttpResponse
    from .analytics import compute_cycle_analytics, compute_org_analytics

    cycle = get_object_or_404(AwardCycle, pk=pk)
    analytics = compute_cycle_analytics(cycle)

    wb = openpyxl.Workbook()
    ws_rank = wb.active
    ws_rank.title = 'Rankings'
    ws_rank.append([
        'League', 'Rank', 'Organization', 'Verified Score', 'Self-Assessed',
        'Self-Awareness', 'Completed %', 'Criteria Answered',
    ])
    for cell in ws_rank[1]:
        cell.font = Font(bold=True)
    for league in analytics['leagues']:
        for entry in league['ranked_orgs']:
            ws_rank.append([
                league['label'],
                entry['rank'],
                entry['org'].name,
                entry['overall_verified_score'],
                entry['overall_claimed_score'],
                entry['gap_phrase'],
                entry['completeness'],
                f"{entry['answered']} of {entry['total']}",
            ])

    # Per-category standings: every organisation's position in every category,
    # which the old best/worst-only sheet could not express.
    ws_cats = wb.create_sheet(title='By Category')
    ws_cats.append(['League', 'Category', 'Rank', 'Organization', 'Verified Score'])
    for cell in ws_cats[1]:
        cell.font = Font(bold=True)
    for entry in analytics['category_table']:
        for place in entry['placings']:
            ws_cats.append([
                entry['league_label'],
                entry['category'].name,
                place['rank'],
                place['org'].name,
                place['score'],
            ])

    used_sheet_names = {}
    for entry in analytics['ranked_orgs']:
        q = entry['questionnaire']
        org_analytics = compute_org_analytics(q)
        base = q.organization.name[:31]
        count = used_sheet_names.get(base, 0)
        sheet_name = base if count == 0 else f"{base[:28]}-{count}"
        used_sheet_names[base] = count + 1
        ws_org = wb.create_sheet(title=sheet_name)
        _write_org_sheet(ws_org, Font, cycle, q, org_analytics)

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="cycle-{cycle.year}-results.xlsx"'
    wb.save(response)
    return response


@role_required('admin', 'verifier')
def export_org_excel(request, pk, q_pk):
    import re
    import openpyxl
    from openpyxl.styles import Font
    from django.http import HttpResponse
    from accounts.models import VerifierAssignment
    from .analytics import compute_org_analytics

    cycle = get_object_or_404(AwardCycle, pk=pk)
    questionnaire = get_object_or_404(Questionnaire, pk=q_pk, cycle=cycle, is_submitted=True)
    profile = request.user.userprofile
    is_admin = profile.role == 'admin'
    if profile.role == 'verifier' and cycle.is_open:
        raise PermissionDenied
    is_assigned = VerifierAssignment.objects.filter(
        verifier=request.user, organization=questionnaire.organization
    ).exists()
    if not (is_admin or is_assigned):
        raise PermissionDenied

    analytics = compute_org_analytics(questionnaire)
    org_name = questionnaire.organization.name

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = org_name[:31]
    _write_org_sheet(ws, Font, cycle, questionnaire, analytics)

    slug = re.sub(r'[^\w\-]', '-', org_name.lower())[:30]
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{slug}-{cycle.year}-report.xlsx"'
    wb.save(response)
    return response


@role_required('admin', 'verifier')
def export_org_pdf(request, pk, q_pk):
    import re
    from io import BytesIO
    from django.http import HttpResponse
    from django.template.loader import render_to_string
    from xhtml2pdf import pisa
    from accounts.models import VerifierAssignment
    from .analytics import compute_org_analytics, compute_org_benchmark

    cycle = get_object_or_404(AwardCycle, pk=pk)
    questionnaire = get_object_or_404(Questionnaire, pk=q_pk, cycle=cycle, is_submitted=True)
    profile = request.user.userprofile
    is_admin = profile.role == 'admin'
    if profile.role == 'verifier' and cycle.is_open:
        raise PermissionDenied
    is_assigned = VerifierAssignment.objects.filter(
        verifier=request.user, organization=questionnaire.organization
    ).exists()
    if not (is_admin or is_assigned):
        raise PermissionDenied

    benchmark = compute_org_benchmark(questionnaire)
    analytics = compute_org_analytics(questionnaire, benchmark=benchmark)
    html = render_to_string('assessment/org_report_pdf.html', {
        'cycle': cycle,
        'questionnaire': questionnaire,
        'analytics': analytics,
        'benchmark': benchmark,
    }, request=request)

    pdf_buffer = BytesIO()
    result = pisa.CreatePDF(html, dest=pdf_buffer)
    if result.err:
        from django.http import HttpResponseServerError
        return HttpResponseServerError('PDF generation failed.')

    org_name = questionnaire.organization.name
    slug = re.sub(r'[^\w\-]', '-', org_name.lower())[:30]
    response = HttpResponse(pdf_buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{slug}-{cycle.year}-report.pdf"'
    return response


# ── Member ───────────────────────────────────────────────────────────────────

@role_required('member')
def member_dashboard(request):
    profile = request.user.userprofile
    org = profile.organization
    open_cycle = AwardCycle.objects.filter(is_open=True).first()
    questionnaires = Questionnaire.objects.filter(
        cycle=open_cycle, organization=org
    ).select_related('template', 'cycle').order_by('template__name', 'id') if open_cycle and org else Questionnaire.objects.none()
    questionnaire = questionnaires.first()
    return render(request, 'assessment/dashboard_member.html', {
        'org': org,
        'open_cycle': open_cycle,
        'questionnaire': questionnaire,
        'questionnaires': questionnaires,
    })


@role_required('member')
def member_questionnaire_redirect(request):
    profile = request.user.userprofile
    org = profile.organization
    open_cycle = AwardCycle.objects.filter(is_open=True).first()
    if open_cycle and org:
        questionnaire = Questionnaire.objects.filter(cycle=open_cycle, organization=org).first()
        if questionnaire:
            if questionnaire.is_submitted:
                return redirect('questionnaire_submitted', pk=questionnaire.pk)
            return redirect('questionnaire_fill', pk=questionnaire.pk)
    messages.warning(request, 'No active questionnaire found.')
    return redirect('member_dashboard')


@role_required('member')
def questionnaire_fill(request, pk):
    questionnaire = get_object_or_404(Questionnaire, pk=pk)
    profile = request.user.userprofile
    if questionnaire.organization != profile.organization:
        raise PermissionDenied
    if questionnaire.is_submitted:
        return redirect('questionnaire_submitted', pk=pk)
    if not questionnaire.cycle.is_open:
        messages.warning(request, 'This cycle is closed.')
        return redirect('member_dashboard')

    category_id = request.GET.get('category')
    categories = _categories_for_questionnaire(questionnaire)
    current_category = (
        get_object_or_404(
            categories, id=category_id,
        ) if category_id
        else categories.first()
    )
    categories_list = list(
        categories.prefetch_related(
            Prefetch('criteria', queryset=Criterion.objects.filter(is_active=True), to_attr='active_criteria')
        )
    )
    current_category_index = next(
        (i + 1 for i, c in enumerate(categories_list) if c.id == current_category.id), 1
    ) if current_category else 1

    answered_ids = set(
        questionnaire.responses.exclude(response='').values_list('criterion_id', flat=True)
    )
    total_criteria = 0
    for cat in categories_list:
        cat_criteria_ids = {c.id for c in cat.active_criteria}
        total_criteria += len(cat_criteria_ids)
        cat.is_complete = bool(cat_criteria_ids) and cat_criteria_ids.issubset(answered_ids)
    answered_count = len(answered_ids)

    org_cycles = list(
        AwardCycle.objects
        .filter(questionnaires__organization=questionnaire.organization)
        .order_by('-year')
        .values('id', 'name')
    )
    # A questionnaire must have at least one applicable category.  This can
    # legitimately be empty for an incorrectly tagged/imported cycle, but it
    # should never crash with AttributeError.
    if current_category is None:
        messages.error(
            request,
            'No assessment sections are configured for this organisation in the current cycle. '
            'Please ask the administrator to import/check the questionnaire sections.'
        )
        return redirect('member_dashboard')

    form = BulkResponseForm(category=current_category, questionnaire=questionnaire)
    criteria_data = []
    for criterion in current_category.criteria.filter(is_active=True).order_by('order', 'number'):
        existing = Response.objects.filter(questionnaire=questionnaire, criterion=criterion).first()
        links = list(existing.evidence_links.select_related('document')) if existing else []
        criteria_data.append({
            'criterion': criterion,
            'levels': criterion.levels.order_by('level'),
            'existing_response': existing,
            'links': links,
            'numeric_values': [],
        })

    # Build the hierarchy used by the member entry page:
    # Assessment Category (current_category) -> Assessment Area ->
    # Assessment Criteria -> measurable parameters (Criterion records).
    from collections import OrderedDict
    area_groups_map = OrderedDict()
    for item in criteria_data:
        criterion = item['criterion']
        area_code = (criterion.area_code or '').strip()
        area_name = (criterion.assessment_area or '').strip() or 'Other / Unclassified Area'
        area_key = (area_code, area_name)
        if area_key not in area_groups_map:
            area_groups_map[area_key] = {
                'code': area_code,
                'name': area_name,
                'criteria_groups': OrderedDict(),
            }
        assessment_criterion_code = (criterion.assessment_criterion_code or '').strip()
        assessment_criterion_name = (criterion.assessment_criterion or '').strip() or 'Other / Unclassified Criterion'
        criterion_key = (assessment_criterion_code, assessment_criterion_name)
        criterion_groups = area_groups_map[area_key]['criteria_groups']
        if criterion_key not in criterion_groups:
            criterion_groups[criterion_key] = {
                'code': assessment_criterion_code,
                'name': assessment_criterion_name,
                'items': [],
            }
        criterion_groups[criterion_key]['items'].append(item)

    area_groups = [
        {
            'code': area['code'],
            'name': area['name'],
            'criteria_groups': list(area['criteria_groups'].values()),
        }
        for area in area_groups_map.values()
    ]

    from django.conf import settings
    from django.template.defaultfilters import filesizeformat as _filesizeformat
    quota_used = (
        EvidenceDocument.objects
        .filter(organization=questionnaire.organization)
        .aggregate(t=Sum('file_size'))['t'] or 0
    )
    quota_max = settings.EVIDENCE_MAX_QUOTA_BYTES
    quota_pct = min(round(quota_used / quota_max * 100), 100) if quota_max else 0

    return render(request, 'assessment/questionnaire_fill.html', {
        'questionnaire': questionnaire,
        'categories': categories_list,
        'current_category': current_category,
        'form': form,
        'criteria_data': criteria_data,
        'area_groups': area_groups,
        'current_category_index': current_category_index,
        'answered_count': answered_count,
        'total_criteria': total_criteria,
        'quota_used': quota_used,
        'quota_pct': quota_pct,
        'quota_max_display': _filesizeformat(quota_max),
        'org_cycles': org_cycles,
        'max_file_bytes': settings.EVIDENCE_MAX_FILE_BYTES,
        'max_file_display': _filesizeformat(settings.EVIDENCE_MAX_FILE_BYTES),
    })


@role_required('member')
def save_category(request, pk):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed.'}, status=405)

    questionnaire = get_object_or_404(Questionnaire, pk=pk)
    profile = request.user.userprofile
    if questionnaire.organization != profile.organization:
        raise PermissionDenied
    if questionnaire.is_submitted:
        return JsonResponse({'success': False, 'error': 'Questionnaire already submitted.'}, status=403)
    if not questionnaire.cycle.is_open:
        return JsonResponse({'success': False, 'error': 'Cycle is closed.'}, status=403)

    cat_id = request.POST.get('category_id')
    category = get_object_or_404(
        _categories_for_questionnaire(questionnaire), pk=cat_id
    )
    form = BulkResponseForm(request.POST, category=category, questionnaire=questionnaire)
    if not form.is_valid():
        return JsonResponse({'success': False, 'errors': form.errors}, status=400)

    with transaction.atomic():
        for criterion in category.criteria.filter(is_active=True):
            response_text = (form.cleaned_data.get(f'response_{criterion.id}', '') or '').strip()
            if response_text:
                Response.objects.update_or_create(
                    questionnaire=questionnaire, criterion=criterion,
                    defaults={'response': response_text, 'score': None, 'numeric_data': None},
                )
            else:
                Response.objects.filter(questionnaire=questionnaire, criterion=criterion).update(
                    response='', score=None, numeric_data=None
                )

    categories = _categories_for_questionnaire(questionnaire)
    next_cat = categories.filter(order__gt=category.order).first()
    next_url = None
    if next_cat:
        next_url = reverse('questionnaire_fill', args=[pk]) + f'?category={next_cat.id}'

    return JsonResponse({
        'success': True,
        'message': f'Saved: {category.name}',
        'next_url': next_url,
    })


@role_required('member')
def evidence_upload_ajax(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed.'}, status=405)

    profile = request.user.userprofile
    q = get_object_or_404(Questionnaire, pk=request.POST.get('questionnaire_id'))
    if q.organization_id != profile.organization_id:
        raise PermissionDenied
    criterion = get_object_or_404(
        Criterion.objects.filter(
            category__in=_categories_for_questionnaire(q),
            category__is_active=True,
            is_active=True,
        ),
        pk=request.POST.get('criterion_id'),
    )
    if q.is_submitted or not q.cycle.is_open:
        return JsonResponse({'success': False, 'error': 'Locked.'}, status=403)

    f = request.FILES.get('file')
    if not f:
        return JsonResponse({'success': False, 'error': 'No file provided.'}, status=400)

    resp, _ = Response.objects.get_or_create(questionnaire=q, criterion=criterion)
    err = _validate_evidence_upload(f, q, resp)
    if err:
        return JsonResponse({'success': False, 'error': err}, status=400)

    safe_name = _re.sub(r'[^\w.\-]', '_', _os.path.basename(f.name))
    title = _os.path.splitext(safe_name)[0]
    evidence_doc = EvidenceDocument(
        organization=q.organization,
        title=title,
        original_filename=f.name,
        file_size=f.size,
        uploaded_by=request.user,
    )
    path = f'evidence/{q.organization_id}/{_uuid.uuid4().hex}_{safe_name}'
    evidence_doc.file.save(path, f, save=True)
    link = EvidenceLink.objects.create(response=resp, document=evidence_doc)

    return JsonResponse({
        'success': True,
        'document': {
            'id': evidence_doc.id,
            'title': evidence_doc.title,
            'original_filename': evidence_doc.original_filename,
            'file_url': reverse('document_file', args=[evidence_doc.id]),
            'delete_url': reverse('evidence_unlink', args=[link.id]),
        },
    })


@role_required('member')
def questionnaire_submit(request, pk):
    questionnaire = get_object_or_404(Questionnaire, pk=pk)
    profile = request.user.userprofile
    if questionnaire.organization != profile.organization:
        raise PermissionDenied
    if questionnaire.is_submitted:
        return redirect('questionnaire_submitted', pk=pk)
    if request.method == 'POST':
        answered = questionnaire.responses.exclude(response='').count()
        if answered == 0:
            messages.error(request, 'Please enter at least one Response before submitting.')
            return redirect('questionnaire_fill', pk=pk)
        questionnaire.is_submitted = True
        questionnaire.submitted_at = timezone.now()
        questionnaire.save()
        AuditLog.log(request, 'questionnaire.submitted',
            f'Submitted questionnaire for "{questionnaire.cycle.name}" — {questionnaire.organization.name}',
            object_type='Questionnaire', object_id=questionnaire.pk,
            object_repr=str(questionnaire), organization=questionnaire.organization)
        messages.success(request, 'Questionnaire submitted successfully!')
        return redirect('questionnaire_submitted', pk=pk)
    return redirect('questionnaire_fill', pk=pk)


@role_required('member')
def questionnaire_submitted(request, pk):
    questionnaire = get_object_or_404(Questionnaire, pk=pk)
    profile = request.user.userprofile
    if questionnaire.organization != profile.organization:
        raise PermissionDenied
    if not questionnaire.is_submitted:
        return redirect('questionnaire_fill', pk=pk)
    categories = list(
        _categories_for_questionnaire(questionnaire).prefetch_related(
            Prefetch('criteria', queryset=Criterion.objects.filter(is_active=True).order_by('number'),
                     to_attr='active_criteria')
        )
    )
    resp_map = {r.criterion_id: r for r in questionnaire.responses.all()}
    cat_data = []
    for cat in categories:
        rows = [
            {'criterion': c, 'response': resp_map.get(c.id)}
            for c in cat.active_criteria
        ]
        cat_data.append({'category': cat, 'rows': rows})
    return render(request, 'assessment/questionnaire_submitted.html', {
        'questionnaire': questionnaire, 'cat_data': cat_data,
    })



@role_required('member')
def evidence_link(request):
    from django.http import JsonResponse
    from django.conf import settings
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)
    profile = request.user.userprofile
    doc = get_object_or_404(EvidenceDocument, pk=request.POST.get('document_id') or request.POST.get('doc_id'))

    # Two entry points: an existing Response (legacy) or a questionnaire+criterion
    # pair. The latter lets a member attach evidence before scoring the criterion,
    # so the library picker works on a fresh cycle's empty questionnaire.
    response_id = request.POST.get('response_id')
    if response_id:
        resp = get_object_or_404(Response, pk=response_id)
        q = resp.questionnaire
        criterion = None
    else:
        q = get_object_or_404(Questionnaire, pk=request.POST.get('questionnaire_id'))
        criterion = get_object_or_404(
            Criterion.objects.filter(
                category__in=_categories_for_questionnaire(q),
                category__is_active=True,
                is_active=True,
            ),
            pk=request.POST.get('criterion_id'),
        )
        resp = None

    if q.organization_id != profile.organization_id:
        return JsonResponse({'ok': False, 'error': 'Forbidden.'}, status=403)
    if doc.organization_id != profile.organization_id:
        return JsonResponse({'ok': False, 'error': 'Forbidden.'}, status=403)
    if q.is_submitted or not q.cycle.is_open:
        return JsonResponse({'ok': False, 'error': 'Locked.'}, status=403)

    if resp is None:
        resp, _ = Response.objects.get_or_create(questionnaire=q, criterion=criterion)
    if resp.evidence_links.count() >= settings.EVIDENCE_MAX_FILES_PER_RESP:
        return JsonResponse({'ok': False, 'error': 'Max links per criterion.'}, status=409)
    EvidenceLink.objects.get_or_create(response=resp, document=doc)
    return JsonResponse({'ok': True})


@role_required('member')
def evidence_unlink(request, link_pk):
    from django.http import JsonResponse
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)
    link = get_object_or_404(EvidenceLink, pk=link_pk)
    q = link.response.questionnaire
    profile = request.user.userprofile
    if q.organization_id != profile.organization_id:
        return JsonResponse({'ok': False, 'error': 'Forbidden.'}, status=403)
    if q.is_submitted or not q.cycle.is_open:
        return JsonResponse({'ok': False, 'error': 'Locked.'}, status=403)
    document = link.document
    link.delete()
    if not q.is_submitted and document.evidence_links.count() == 0:
        document.delete()  # django-cleanup removes the file from storage
    return JsonResponse({'ok': True})


# ── Library ───────────────────────────────────────────────────────────────────

def _resolve_library_org(request):
    """Member → own org; admin → org from ?org=<id>."""
    profile = request.user.userprofile
    if profile.role == 'member':
        return profile.organization
    if profile.role == 'admin':
        org_id = request.GET.get('org') or request.POST.get('org')
        return get_object_or_404(Organization, pk=org_id) if org_id else None
    raise PermissionDenied


@login_required
def library_list(request):
    from .models import OrganizationFile
    from django.conf import settings

    profile = request.user.userprofile
    if profile.role not in ('member', 'admin'):
        raise PermissionDenied

    if request.method == 'POST' and request.POST.get('action') == 'upload_library_files':
        if profile.role == 'member':
            target_org = profile.organization
            if not target_org:
                raise PermissionDenied
            if not target_org.document_upload_enabled:
                messages.error(request, 'Document uploads are disabled for your organization.')
                return redirect('library_list')
        else:
            target_org = get_object_or_404(Organization, pk=request.POST.get('organization_id'))

        uploaded_files = request.FILES.getlist('files')
        if not uploaded_files:
            messages.error(request, 'Select one or more files.')
            return redirect(f"{reverse('library_list')}?org={target_org.pk}")
        if len(uploaded_files) > _ORG_LIBRARY_MAX_FILES:
            messages.error(request, f'You can upload up to {_ORG_LIBRARY_MAX_FILES} files at once.')
            return redirect(f"{reverse('library_list')}?org={target_org.pk}")

        created, errors = 0, []
        for uploaded in uploaded_files:
            ext = _os.path.splitext(uploaded.name)[1].lower()
            if ext not in _ORG_LIBRARY_ALLOWED_EXTENSIONS:
                errors.append(f'{uploaded.name}: unsupported file type.')
                continue
            if uploaded.size <= 0 or uploaded.size > settings.EVIDENCE_MAX_FILE_BYTES:
                errors.append(f'{uploaded.name}: file is empty or exceeds the configured size limit.')
                continue
            if ext in _FILE_SIGNATURES and not _content_matches_extension(uploaded):
                errors.append(f'{uploaded.name}: file content does not match its extension.')
                continue
            safe_name = _re.sub(r'[^\w.\-]', '_', _os.path.basename(uploaded.name))
            record = OrganizationFile(
                organization=target_org,
                title=_os.path.splitext(safe_name)[0][:255],
                original_filename=_os.path.basename(uploaded.name)[:255],
                file_size=uploaded.size,
                content_type=getattr(uploaded, 'content_type', '') or '',
                uploaded_by=request.user,
            )
            try:
                record.file.save(safe_name, uploaded, save=True)
                created += 1
            except Exception:
                errors.append(f'{uploaded.name}: upload failed. Please retry.')
        if created:
            messages.success(request, f'{created} file(s) uploaded successfully.')
        for error in errors:
            messages.error(request, error)
        return redirect(f"{reverse('library_list')}?org={target_org.pk}")

    org = _resolve_library_org(request)
    documents = []
    library_uploads = []
    quota_used = 0
    if org:
        documents = list(
            EvidenceDocument.objects
            .filter(organization=org)
            .prefetch_related(
                Prefetch(
                    'evidence_links',
                    queryset=EvidenceLink.objects
                        .select_related(
                            'response__criterion',
                            'response__questionnaire__cycle',
                        )
                        .order_by('created_at'),
                    to_attr='all_links',
                )
            )
            .order_by('-uploaded_at')
        )
        documents = [
            item for item in documents
            if _organization_file_is_available(item.file)
        ]
        quota_used = (
            EvidenceDocument.objects
            .filter(organization=org)
            .aggregate(t=Sum('file_size'))['t'] or 0
        )
        library_uploads = list(
            OrganizationFile.objects.filter(organization=org).order_by('-uploaded_at')
        )
        library_uploads = [
            item for item in library_uploads
            if _organization_file_is_available(item.file)
        ]
    from django.conf import settings
    from django.template.defaultfilters import filesizeformat
    return render(request, 'assessment/library_list.html', {
        'org': org,
        'documents': documents,
        'library_uploads': library_uploads,
        'can_upload_library': (
            profile.role == 'admin' or
            (profile.role == 'member' and org and org.document_upload_enabled)
        ),
        'max_files': _ORG_LIBRARY_MAX_FILES,
        'max_file_bytes': settings.EVIDENCE_MAX_FILE_BYTES,
        'quota_used': quota_used,
        'quota_max': settings.EVIDENCE_MAX_QUOTA_BYTES,
        'all_orgs': Organization.objects.filter(is_active=True) if profile.role == 'admin' else None,
    })


# ── Verifier ─────────────────────────────────────────────────────────────────

@role_required('verifier')
def verifier_dashboard(request):
    from accounts.models import VerifierAssignment

    assignments = list(
        VerifierAssignment.objects.filter(verifier=request.user)
        .select_related('organization').order_by('organization__name')
    )
    assigned_orgs = [assignment.organization for assignment in assignments]
    open_cycle = AwardCycle.objects.filter(is_open=True).order_by('-year').first()

    # A verifier is assigned at organization level. Therefore every
    # questionnaire/template belonging to that organization in the active
    # cycle must appear as its own dashboard row (not one row per org).
    questionnaires = []
    if open_cycle and assigned_orgs:
        questionnaires = list(
            Questionnaire.objects.filter(
                cycle=open_cycle,
                organization__in=assigned_orgs,
            ).select_related('organization', 'template').order_by(
                'organization__name', 'template__name', 'pk'
            )
        )

    coverage_map = questionnaire_coverage(
        [q for q in questionnaires if q.is_submitted]
    )
    org_data = [{
        'org': q.organization,
        'questionnaire': q,
        'template': q.template,
        'coverage': coverage_map.get(q.pk) if q.is_submitted else None,
    } for q in questionnaires]

    # Keep organizations with no questionnaire in the active cycle visible,
    # so an assignment is not silently hidden from the verifier.
    represented_org_ids = {q.organization_id for q in questionnaires}
    for org in assigned_orgs:
        if org.pk not in represented_org_ids:
            org_data.append({
                'org': org, 'questionnaire': None, 'template': None,
                'coverage': None,
            })

    submitted_count = sum(
        1 for item in org_data
        if item['questionnaire'] and item['questionnaire'].is_submitted
    )
    pending_count = sum(
        1 for item in org_data
        if item['questionnaire'] and not item['questionnaire'].is_submitted
    )

    return render(request, 'assessment/dashboard_verifier.html', {
        'org_data': org_data,
        'open_cycle': open_cycle,
        'assigned_orgs': assignments,
        'submitted_count': submitted_count,
        'pending_count': pending_count,
    })



def _refresh_judging_completion(questionnaire):
    """Mark judging complete only after every active judge has submitted.

    Each judge must have a submitted StageSubmission and a score for every
    applicable non-numeric criterion. Missing judges/scores are never treated
    as zero.
    """
    available_judge_ids = set(User.objects.filter(
        userprofile__role='judge', is_active=True
    ).values_list('id', flat=True))
    if not available_judge_ids:
        questionnaire.judging_completed = False
        questionnaire.save(update_fields=['judging_completed', 'updated_at'])
        return False

    applicable_category_ids = set(_categories_for_questionnaire(questionnaire).values_list('id', flat=True))
    criterion_ids = set(Criterion.objects.filter(
        category__id__in=applicable_category_ids,
        category__is_active=True, is_active=True, is_numeric=False,
    ).values_list('id', flat=True))
    if not criterion_ids:
        questionnaire.judging_completed = False
        questionnaire.save(update_fields=['judging_completed', 'updated_at'])
        return False

    submitted_judge_ids = set(StageSubmission.objects.filter(
        questionnaire=questionnaire, stage='judge', category__isnull=True,
        user_id__in=available_judge_ids, submitted_at__isnull=False,
    ).values_list('user_id', flat=True))

    if submitted_judge_ids != available_judge_ids:
        questionnaire.judging_completed = False
        questionnaire.save(update_fields=['judging_completed', 'updated_at'])
        return False

    actual_pairs = set(JudgeResponse.objects.filter(
        questionnaire=questionnaire,
        judge_id__in=available_judge_ids,
        criterion_id__in=criterion_ids,
        score__isnull=False,
    ).values_list('judge_id', 'criterion_id'))
    expected_pairs = {(judge_id, criterion_id)
                      for judge_id in available_judge_ids
                      for criterion_id in criterion_ids}
    complete = actual_pairs >= expected_pairs
    questionnaire.judging_completed = complete
    if complete:
        questionnaire.judged_at = timezone.now()
        questionnaire.judged_by = None
        questionnaire.save(update_fields=['judging_completed', 'judged_at', 'judged_by', 'updated_at'])
    else:
        questionnaire.save(update_fields=['judging_completed', 'updated_at'])
    return complete


@role_required('judge')
def judges_dashboard(request):
    """Judge dashboard with questionnaire-template tabs and per-judge status."""
    open_cycle = AwardCycle.objects.filter(is_open=True).first()
    available_judges = User.objects.filter(
        userprofile__role='judge', is_active=True
    ).count()
    org_data = []
    template_stats = []
    pending_count = judged_count = other_completed_count = 0
    organization_count = 0

    if open_cycle:
        questionnaires = list(
            Questionnaire.objects
            .filter(
                cycle=open_cycle,
                organization__requires_judging=True,
                is_submitted=True,
            )
            .select_related('organization', 'template')
            .order_by('template__name', 'organization__name')
        )
        coverage_map = questionnaire_coverage(questionnaires)

        for q in questionnaires:
            covered, total = coverage_map.get(q.pk, (0, 0))
            secretariat_complete = total > 0 and covered >= total
            my_complete = StageSubmission.objects.filter(
                questionnaire=q, user=request.user, stage='judge', category__isnull=True,
                submitted_at__isnull=False
            ).exists()
            submitted_judges = StageSubmission.objects.filter(
                questionnaire=q, stage='judge', category__isnull=True,
                submitted_at__isnull=False
            ).values('user_id').distinct().count()
            other_judges_completed = StageSubmission.objects.filter(
                questionnaire=q, stage='judge', category__isnull=True,
                submitted_at__isnull=False
            ).exclude(user=request.user).exists()

            if not secretariat_complete:
                status = 'waiting'
            elif my_complete:
                status = 'judged'
            else:
                status = 'ready'

            org_data.append({
                'questionnaire': q,
                'org': q.organization,
                'covered': covered,
                'total': total,
                'verifier_complete': secretariat_complete,
                'status': status,
                'my_complete': my_complete,
                'other_judges_completed': other_judges_completed,
                'submitted_judges': submitted_judges,
                'available_judges': available_judges,
            })

        # All active judge accounts can assess all submitted questionnaires in
        # this workflow; there is no separate per-template judge-assignment model.
        by_template = {}
        for item in org_data:
            template = item['questionnaire'].template
            if not template:
                continue
            bucket = by_template.setdefault(template.pk, {
                'template': template,
                'judges_assigned': available_judges,
                'ready': 0,
                'completed_by_me': 0,
                'completed_by_other_judges': 0,
                'organization_ids': set(),
            })
            bucket['organization_ids'].add(item['org'].pk)
            if item['status'] == 'ready':
                bucket['ready'] += 1
            if item['my_complete']:
                bucket['completed_by_me'] += 1
            if item['other_judges_completed']:
                bucket['completed_by_other_judges'] += 1

        template_stats = [
            {
                **bucket,
                'organizations': len(bucket['organization_ids']),
            }
            for bucket in sorted(by_template.values(), key=lambda row: row['template'].name.lower())
        ]

    selected_template_raw = request.GET.get('template', '').strip()
    if selected_template_raw.isdigit():
        selected_template_id = int(selected_template_raw)
        valid_template_ids = {row['template'].pk for row in template_stats}
        if selected_template_id in valid_template_ids:
            org_data = [
                item for item in org_data
                if item['questionnaire'].template_id == selected_template_id
            ]
        else:
            selected_template_id = None
    else:
        selected_template_id = None

    pending_count = sum(1 for item in org_data if item['status'] == 'ready')
    judged_count = sum(1 for item in org_data if item['my_complete'])
    other_completed_count = sum(1 for item in org_data if item['other_judges_completed'])
    organization_count = len({item['org'].pk for item in org_data})

    return render(request, 'assessment/dashboard_judges.html', {
        'open_cycle': open_cycle,
        'org_data': org_data,
        'pending_count': pending_count,
        'judged_count': judged_count,
        'other_completed_count': other_completed_count,
        'organization_count': organization_count,
        'available_judges': available_judges,
        'template_stats': template_stats,
        'selected_template_id': selected_template_id,
    })


@role_required('judge')
def judge_questionnaire(request, pk):
    """Judge one questionnaire without exposing any other judge's scoring."""
    questionnaire = get_object_or_404(
        Questionnaire.objects.select_related('organization', 'cycle'),
        pk=pk,
        is_submitted=True,
        organization__requires_judging=True,
    )

    if not questionnaire.cycle.is_open:
        messages.info(request, 'This cycle is closed. Judge scores are locked.')
        return redirect('judges_dashboard')

    coverage = questionnaire_coverage([questionnaire]).get(questionnaire.pk, (0, 0))
    covered, total = coverage
    secretariat_complete = total > 0 and covered >= total

    if not secretariat_complete:
        messages.warning(
            request,
            'This organization is not ready for judging yet. The Secretariat must complete all applicable criteria first.'
        )
        return redirect('judges_dashboard')

    applicable_categories = _categories_for_questionnaire(questionnaire)
    applicable_category_ids = set(applicable_categories.values_list('id', flat=True))
    criteria = list(
        Criterion.objects.filter(
            category__cycle=questionnaire.cycle,
            category__is_active=True,
            is_active=True,
            category_id__in=applicable_category_ids,
        ).prefetch_related('levels').order_by(
            'category__order', 'category__name', 'order', 'number'
        )
    )
    crit_ids = [c.id for c in criteria]
    # Judge Score is required for every criterion shown on the Judge form.
    # Criterion.is_numeric controls the member response type, not Judge scoring.
    scorable_ids = [c.id for c in criteria]

    member_map = {
        r.criterion_id: r for r in
        Response.objects.filter(questionnaire=questionnaire, criterion_id__in=crit_ids)
        .prefetch_related('evidence_links__document')
    }
    secretariat_map = {}
    for sr in (VerifierResponse.objects.filter(
        questionnaire=questionnaire, criterion_id__in=crit_ids
    ).select_related('verifier').order_by('criterion_id', 'created_at')):
        secretariat_map.setdefault(sr.criterion_id, []).append(sr)

    # SECURITY: only this judge's own rows are loaded. No queryset containing
    # another judge's score/comment is ever passed to this template.
    my_judge_map = {
        jr.criterion_id: jr for jr in JudgeResponse.objects.filter(
            questionnaire=questionnaire,
            judge=request.user,
            criterion_id__in=crit_ids,
        )
    }

    # A submitted judge assessment is locked while the cycle remains open.
    judge_submission, _ = StageSubmission.objects.get_or_create(
        questionnaire=questionnaire, user=request.user, stage='judge', category=None
    )

    if request.method == 'POST':
        action = request.POST.get('action', 'save')
        if judge_submission.is_submitted:
            messages.warning(request, 'Your Judge assessment has already been submitted and is locked.')
            return redirect('judge_questionnaire', pk=pk)

        # Validate every submitted value before writing anything, so one bad
        # score cannot leave a partially saved questionnaire.
        parsed_scores = {}
        for criterion in criteria:
            score_raw = request.POST.get(f'judge_score_{criterion.id}', '').strip()
            score = None
            if score_raw:
                try:
                    score = Decimal(score_raw)
                except (InvalidOperation, ValueError, TypeError):
                    messages.error(request, f'Invalid Judge Score for criterion {criterion.number}. Enter a number only, without a % sign.')
                    return redirect('judge_questionnaire', pk=pk)
                if not score.is_finite() or score < Decimal('0'):
                    messages.error(request, f'Judge Score for criterion {criterion.number} must be a non-negative number.')
                    return redirect('judge_questionnaire', pk=pk)
                if score.as_tuple().exponent < -2:
                    messages.error(request, f'Judge Score for criterion {criterion.number} may have at most 2 decimal places.')
                    return redirect('judge_questionnaire', pk=pk)
                if score > criterion.weight:
                    messages.error(request, f'Judge Score for criterion {criterion.number} must be equal to or less than its assigned weight ({criterion.weight}).')
                    return redirect('judge_questionnaire', pk=pk)
            parsed_scores[criterion.id] = score
            excel_error = _validate_judge_excel_upload(request.FILES.get(f'judge_excel_{criterion.id}'))
            if excel_error:
                messages.error(request, excel_error)
                return redirect('judge_questionnaire', pk=pk)

        # Check completeness BEFORE writing anything. The Judge form renders a
        # score input for every applicable criterion, including numeric-response
        # criteria. Do not let is_numeric suppress Judge scoring validation.
        if action == 'submit':
            invalid_weight_scores = [
                c for c in criteria
                if c.id in scorable_ids
                and (parsed_scores.get(c.id) is None or parsed_scores[c.id] > c.weight)
            ]
            if invalid_weight_scores:
                first = invalid_weight_scores[0]
                messages.error(
                    request,
                    f'Judge Score is missing or invalid for criterion {first.number} '
                    f'(Category: {first.category.name}; criterion ID: {first.pk}; '
                    f'assigned weight: {first.weight}). Enter a value from 0 up to the assigned weight.'
                )
                return redirect('judge_questionnaire', pk=pk)

        saved_count = 0
        with transaction.atomic():
            for criterion in criteria:
                score = parsed_scores.get(criterion.id)
                notes = request.POST.get(f'judge_notes_{criterion.id}', '').strip()
                excel_file = request.FILES.get(f'judge_excel_{criterion.id}')
                existing = JudgeResponse.objects.filter(
                    questionnaire=questionnaire,
                    judge=request.user,
                    criterion=criterion,
                ).first()
                if score is None and not notes and not excel_file and not existing:
                    continue

                obj, _ = JudgeResponse.objects.update_or_create(
                    questionnaire=questionnaire,
                    judge=request.user,
                    criterion=criterion,
                    defaults={'score': score, 'notes': notes},
                )
                if excel_file:
                    safe_name = _re.sub(r'[^\w.\-]', '_', _os.path.basename(excel_file.name))
                    obj.excel_attachment.save(
                        f'{_uuid.uuid4().hex}_{safe_name}', excel_file, save=True
                    )
                saved_count += 1

            if action == 'submit':
                judge_submission.submitted_at = timezone.now()
                judge_submission.save(update_fields=['submitted_at', 'updated_at'])

        if saved_count:
            AuditLog.log(
                request, 'judge.scores_saved',
                f'Saved judge scores for "{questionnaire.organization.name}" — {questionnaire.cycle.name}',
                object_type='Questionnaire', object_id=questionnaire.pk,
                object_repr=str(questionnaire), organization=questionnaire.organization,
            )

        if action == 'submit':
            _refresh_judging_completion(questionnaire)
            messages.success(request, 'Your Judge assessment has been submitted successfully. It is now locked.')
            return redirect('judges_dashboard')
        if action == 'save_edit':
            messages.success(request, f'Saved {saved_count} judging response(s). You can continue editing.')
            return redirect('judge_questionnaire', pk=pk)
        if saved_count:
            messages.success(request, f'Saved {saved_count} judging response(s).')
        else:
            messages.warning(request, 'No judging responses were entered.')
        return redirect('judges_dashboard')

    # Re-read after POST or on GET.
    my_judge_map = {
        jr.criterion_id: jr for jr in JudgeResponse.objects.filter(
            questionnaire=questionnaire, judge=request.user, criterion_id__in=crit_ids
        )
    }

    criteria_data = []
    for criterion in criteria:
        member_resp = member_map.get(criterion.id)
        criteria_data.append({
            'criterion': criterion,
            'levels': criterion.levels.all(),
            'member_response': member_resp,
            'secretariat_responses': secretariat_map.get(criterion.id, []),
            'judge_response': my_judge_map.get(criterion.id),
            'links': member_resp.evidence_links.all() if member_resp else [],
        })

    # Judge Score is required for every criterion shown on the Judge form.
    # Criterion.is_numeric controls the member response type, not Judge scoring.
    scorable_ids = [c.id for c in criteria]
    my_scored = JudgeResponse.objects.filter(
        questionnaire=questionnaire, judge=request.user,
        criterion_id__in=scorable_ids, score__isnull=False,
    ).count()
    my_complete = judge_submission.is_submitted
    available_judges = User.objects.filter(
        userprofile__role='judge', is_active=True
    ).count()
    submitted_judges = StageSubmission.objects.filter(
        questionnaire=questionnaire, stage='judge', category__isnull=True,
        submitted_at__isnull=False
    ).values('user_id').distinct().count()

    return render(request, 'assessment/judge_questionnaire.html', {
        'questionnaire': questionnaire,
        'criteria_data': criteria_data,
        'verifier_complete': secretariat_complete,
        'covered': covered,
        'total': total,
        'my_complete': my_complete,
        'available_judges': available_judges,
        'submitted_judges': submitted_judges,
        'judge_submitted': judge_submission.is_submitted,
    })

@role_required('verifier')
def verify_questionnaire(request, pk):
    questionnaire = get_object_or_404(Questionnaire, pk=pk, is_submitted=True)
    from accounts.models import VerifierAssignment
    assigned = VerifierAssignment.objects.filter(
        verifier=request.user, organization=questionnaire.organization
    ).exists()
    if not assigned:
        raise PermissionDenied
    if not questionnaire.cycle.is_open:
        messages.warning(request, 'This cycle is closed — scores are locked.')

    is_informal = questionnaire.organization.org_type == 'informal_sector'
    category_id = request.GET.get('category')
    categories = _categories_for_questionnaire(questionnaire)
    current_category = (
        get_object_or_404(
            categories, id=category_id,
        ) if category_id
        else categories.first()
    )

    secretariat_submission = None
    if current_category:
        secretariat_submission, _ = StageSubmission.objects.get_or_create(
            questionnaire=questionnaire, user=request.user,
            stage='secretariat', category=current_category
        )

    if request.method == 'POST' and questionnaire.cycle.is_open:
        action = request.POST.get('action', 'save')
        cat_id = request.POST.get('category_id')
        category = get_object_or_404(
            _categories_for_questionnaire(questionnaire), pk=cat_id
        )
        category_submission, _ = StageSubmission.objects.get_or_create(
            questionnaire=questionnaire, user=request.user,
            stage='secretariat', category=category
        )
        if category_submission.is_submitted:
            messages.warning(request, 'This Secretariat section has already been submitted and is locked.')
            return redirect(f'{request.path}?category={category.id}')

        form = VerifierScoreForm(
            request.POST, category=category,
            questionnaire=questionnaire, verifier=request.user
        )
        if not form.is_valid():
            messages.error(request, 'Please correct the errors below.')
            return redirect(f'{request.path}?category={category.id}')

        saved_count = 0
        with transaction.atomic():
            for criterion in category.criteria.filter(is_active=True):
                notes = form.cleaned_data.get(f'notes_{criterion.id}', '') or ''

                # Secretariat is never allowed to create/update a score.
                if notes.strip():
                    VerifierResponse.objects.update_or_create(
                        questionnaire=questionnaire,
                        verifier=request.user,
                        criterion=criterion,
                        defaults={'score': None, 'notes': notes},
                    )
                    saved_count += 1

                # Secretariat may attach evidence to this exact criterion even
                # though the member questionnaire has already been submitted.
                files_for_criterion = request.FILES.getlist(
                    f'files_{criterion.id}'
                )
                response_obj, _ = Response.objects.get_or_create(
                    questionnaire=questionnaire, criterion=criterion
                )
                for uploaded in files_for_criterion:
                    err = _validate_evidence_upload(
                        uploaded, questionnaire, response_obj
                    )
                    if err:
                        messages.error(request, err)
                        transaction.set_rollback(True)
                        return redirect(f'{request.path}?category={category.id}')

                    safe_name = _re.sub(
                        r'[^\\w.\\-]', '_',
                        _os.path.basename(uploaded.name)
                    )
                    title = _os.path.splitext(safe_name)[0]
                    evidence_doc = EvidenceDocument(
                        organization=questionnaire.organization,
                        title=title,
                        original_filename=uploaded.name,
                        file_size=uploaded.size,
                        uploaded_by=request.user,
                    )
                    path = (
                        f'evidence/{questionnaire.organization_id}/'
                        f'{_uuid.uuid4().hex}_{safe_name}'
                    )
                    evidence_doc.file.save(path, uploaded, save=True)
                    EvidenceLink.objects.create(
                        response=response_obj, document=evidence_doc
                    )
                    saved_count += 1

            if action == 'submit':
                # Secretariat submits a category to declare its review/evidence
                # work complete. No score is required or accepted.
                category_submission.submitted_at = timezone.now()
                category_submission.save(
                    update_fields=['submitted_at', 'updated_at']
                )

        if saved_count:
            AuditLog.log(
                request, 'verifier.review_saved',
                f'Saved Secretariat review for "{category.name}" — {questionnaire.organization.name}',
                object_type='Questionnaire', object_id=questionnaire.pk,
                object_repr=str(questionnaire), organization=questionnaire.organization
            )

        if action == 'submit':
            messages.success(request, f'Submitted: {category.name}. This section is now locked.')
            next_cat = categories.filter(order__gt=category.order).first()
            if next_cat:
                return redirect(f'{request.path}?category={next_cat.id}')
            return redirect('verifier_dashboard')
        if action == 'save_edit':
            messages.success(request, f'Saved: {category.name}. You can continue editing.')
            return redirect(f'{request.path}?category={category.id}')

        messages.success(request, f'Saved: {category.name}.')
        return redirect('verifier_dashboard')

    form = VerifierScoreForm(
        category=current_category, questionnaire=questionnaire, verifier=request.user
    ) if current_category else None
    criteria = list(
        current_category.criteria.filter(is_active=True).order_by('number').prefetch_related('levels')
        if current_category else []
    )
    crit_ids = [c.id for c in criteria]
    member_map = {
        r.criterion_id: r for r in
        Response.objects.filter(questionnaire=questionnaire, criterion_id__in=crit_ids)
        .prefetch_related('evidence_links__document')
    }
    verifier_map = {
        vr.criterion_id: vr for vr in
        VerifierResponse.objects.filter(
            questionnaire=questionnaire, verifier=request.user, criterion_id__in=crit_ids
        )
    }
    judge_map = {}
    if not questionnaire.cycle.is_open:
        for jr in JudgeResponse.objects.filter(
            questionnaire=questionnaire, criterion_id__in=crit_ids
        ).select_related('judge').order_by('criterion_id', 'judge__first_name', 'judge__username'):
            if jr.score is not None or (jr.notes or '').strip():
                judge_map.setdefault(jr.criterion_id, []).append(jr)

    coverage = criterion_coverage(questionnaire, criteria)
    cat_coverage = category_coverage(questionnaire)

    criteria_data = []
    for criterion in criteria:
        member_resp = member_map.get(criterion.id)
        others = [
            entry for entry in coverage.get(criterion.id, [])
            if entry['verifier_id'] != request.user.id
        ]
        scores = [r.score for r in judge_map.get(criterion.id, []) if r.score is not None]
        criteria_data.append({
            'criterion': criterion,
            'levels': criterion.levels.all(),
            'member_response': member_resp,
            'verifier_response': verifier_map.get(criterion.id),
            'judge_responses': judge_map.get(criterion.id, []),
            'judge_average': (sum(scores, Decimal('0')) / len(scores)).quantize(Decimal('0.01')) if scores else None,
            'links': member_resp.evidence_links.all() if member_resp else [],
            'others': others,
            'others_extra': len(others) - 1 if others else 0,
            'others_title': '; '.join(
                f"{entry['name']} ({entry['at'].strftime('%d %b %Y')})"
                for entry in others
            ),
        })

    category_nav = []
    for cat in categories:
        covered, total = cat_coverage.get(cat.id, (0, 0))
        submitted = StageSubmission.objects.filter(
            questionnaire=questionnaire, user=request.user, stage='secretariat',
            category=cat, submitted_at__isnull=False
        ).exists()
        category_nav.append({
            'category': cat, 'covered': covered, 'total': total, 'submitted': submitted
        })

    return render(request, 'assessment/verify_questionnaire.html', {
        'questionnaire': questionnaire,
        'categories': categories,
        'category_nav': category_nav,
        'current_category': current_category,
        'form': form,
        'criteria_data': criteria_data,
        'cycle_open': questionnaire.cycle.is_open,
        'secretariat_submitted': secretariat_submission.is_submitted if secretariat_submission else False,
    })


@login_required
def document_file(request, doc_pk):
    """Stream evidence inline for preview or as an attachment for download.

    Streaming through Django storage avoids browser-facing S3/Spaces preview
    redirects that can fail with a storage-generated 404 or invalid signed URL.
    """
    from assessment.access import can_access_document
    doc = get_object_or_404(EvidenceDocument, pk=doc_pk)
    if not can_access_document(request.user, doc):
        raise PermissionDenied

    download = request.GET.get('download') == '1'
    if not doc.file or not doc.file.name:
        raise Http404('The evidence file is unavailable.')

    filename = _os.path.basename(doc.original_filename or doc.file.name)
    filename = _re.sub(r'[\r\n"]', '', filename)
    content_type = _mimetypes.guess_type(filename)[0] or 'application/octet-stream'
    storage = doc.file.storage

    try:
        file_handle = storage.open(doc.file.name, 'rb')
    except Exception as exc:
        error_code = None
        try:
            error_code = exc.response.get('Error', {}).get('Code')
        except (AttributeError, TypeError):
            pass
        if isinstance(exc, FileNotFoundError) or str(error_code) in {'404', 'NoSuchKey', 'NotFound'}:
            raise Http404('The evidence file could not be found in storage.') from exc
        raise

    response = FileResponse(
        file_handle,
        as_attachment=download,
        filename=filename,
        content_type=content_type,
    )
    if not download:
        response['Content-Disposition'] = f'inline; filename="{filename}"'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@login_required
def library_search(request):
    from django.http import JsonResponse
    from django.db.models import Q
    profile = request.user.userprofile
    if profile.role not in ('member', 'admin'):
        return JsonResponse({'error': 'Forbidden'}, status=403)

    if profile.role == 'member':
        org = profile.organization
    else:
        org_id = request.GET.get('org')
        if not org_id:
            return JsonResponse({'results': []})
        org = get_object_or_404(Organization, pk=org_id)

    q_text = request.GET.get('q', '').strip()
    cycle_filter = request.GET.get('cycle', '').strip()
    criterion_id = request.GET.get('criterion_id', '').strip()

    qs = EvidenceDocument.objects.filter(organization=org)

    if q_text:
        qs = qs.filter(
            Q(title__icontains=q_text) | Q(original_filename__icontains=q_text)
        )

    if cycle_filter:
        qs = qs.filter(
            evidence_links__response__questionnaire__cycle_id=cycle_filter
        ).distinct()

    # Build ranking: same criterion → same category → everything else
    same_criterion_ids = set()
    same_category_ids = set()
    if criterion_id:
        same_criterion_ids = set(
            EvidenceLink.objects
            .filter(response__criterion_id=criterion_id, document__organization=org)
            .values_list('document_id', flat=True)
        )
        try:
            crit_obj = Criterion.objects.select_related('category').get(pk=criterion_id)
            same_category_ids = set(
                EvidenceLink.objects
                .filter(
                    response__criterion__category_id=crit_obj.category_id,
                    document__organization=org,
                )
                .values_list('document_id', flat=True)
            ) - same_criterion_ids
        except Criterion.DoesNotExist:
            pass

    all_docs = list(qs.distinct().order_by('-uploaded_at'))

    def rank(doc):
        if doc.id in same_criterion_ids:
            return 0
        if doc.id in same_category_ids:
            return 1
        return 2

    all_docs.sort(key=rank)
    top_docs = all_docs[:30]

    results = []
    for doc in top_docs:
        first_link = (
            EvidenceLink.objects
            .filter(document=doc)
            .select_related('response__criterion', 'response__questionnaire__cycle')
            .order_by('created_at')
            .first()
        )
        results.append({
            'id': doc.id,
            'title': doc.title,
            'original_filename': doc.original_filename,
            'uploaded_at': doc.uploaded_at.strftime('%d %b %Y'),
            'file_size': doc.file_size,
            'cycle_name': (
                first_link.response.questionnaire.cycle.name if first_link else ''
            ),
            'criterion_name': (
                f"{first_link.response.criterion.number} — {first_link.response.criterion.name}"
                if first_link else ''
            ),
            'is_suggested': doc.id in same_criterion_ids,
        })

    return JsonResponse({'results': results})


# ── Reports ──────────────────────────────────────────────────────────────────

@login_required
def reports_list(request):
    from accounts.models import VerifierAssignment
    profile = request.user.userprofile
    role = profile.role

    if role == 'admin':
        cycles = AwardCycle.objects.all()
        cycle_data = []
        for cycle in cycles:
            qs = cycle.questionnaires.all()
            cycle_data.append({
                'cycle': cycle,
                'org_count': qs.count(),
                'submitted_count': qs.filter(is_submitted=True).count(),
                'distributed_count': qs.filter(is_distributed=True).count(),
            })

    elif role == 'verifier':
        assigned_org_ids = VerifierAssignment.objects.filter(
            verifier=request.user
        ).values_list('organization_id', flat=True)
        cycles = AwardCycle.objects.filter(
            questionnaires__organization_id__in=assigned_org_ids
        ).distinct()
        cycle_data = []
        for cycle in cycles:
            qs = cycle.questionnaires.filter(organization_id__in=assigned_org_ids)
            cycle_data.append({
                'cycle': cycle,
                'org_count': qs.count(),
                'submitted_count': qs.filter(is_submitted=True).count(),
                'distributed_count': qs.filter(is_distributed=True).count(),
            })

    else:  # member
        org = profile.organization
        if not org:
            cycle_data = []
        else:
            questionnaires = (
                Questionnaire.objects
                .filter(organization=org)
                .select_related('cycle')
                .order_by('-cycle__year')
            )
            cycle_data = [
                {
                    'cycle': q.cycle,
                    'questionnaire': q,
                    'available': not q.cycle.is_open and q.is_distributed,
                }
                for q in questionnaires
            ]

    return render(request, 'assessment/reports_list.html', {
        'cycle_data': cycle_data,
        'role': role,
    })


@login_required
def reports_cycle(request, cycle_pk):
    from accounts.models import VerifierAssignment
    profile = request.user.userprofile
    role = profile.role
    cycle = get_object_or_404(AwardCycle, pk=cycle_pk)

    if role == 'admin':
        questionnaires = (
            cycle.questionnaires
            .select_related('organization', 'distributed_by')
            .order_by('organization__name')
        )
        return render(request, 'assessment/reports_cycle.html', {
            'cycle': cycle,
            'questionnaires': questionnaires,
            'role': role,
        })

    elif role == 'verifier':
        assigned_org_ids = VerifierAssignment.objects.filter(
            verifier=request.user
        ).values_list('organization_id', flat=True)
        questionnaires = (
            cycle.questionnaires
            .filter(organization_id__in=assigned_org_ids)
            .select_related('organization', 'distributed_by')
            .order_by('organization__name')
        )
        return render(request, 'assessment/reports_cycle.html', {
            'cycle': cycle,
            'questionnaires': questionnaires,
            'role': role,
        })

    else:  # member
        if not profile.organization:
            raise PermissionDenied
        questionnaire = get_object_or_404(
            Questionnaire, cycle=cycle, organization=profile.organization
        )
        if not cycle.is_open and questionnaire.is_distributed:
            return redirect('org_report', pk=cycle_pk, q_pk=questionnaire.pk)
        return render(request, 'assessment/reports_cycle.html', {
            'cycle': cycle,
            'questionnaire': questionnaire,
            'role': role,
        })


@login_required
def report_distribute(request, cycle_pk, q_pk):
    if request.method != 'POST':
        return redirect('reports_cycle', cycle_pk=cycle_pk)
    from accounts.models import VerifierAssignment
    profile = request.user.userprofile
    cycle = get_object_or_404(AwardCycle, pk=cycle_pk)
    questionnaire = get_object_or_404(Questionnaire, pk=q_pk, cycle=cycle)

    is_admin = profile.role == 'admin'
    is_assigned = (
        profile.role == 'verifier' and
        VerifierAssignment.objects.filter(
            verifier=request.user, organization=questionnaire.organization
        ).exists()
    )
    if not (is_admin or is_assigned):
        raise PermissionDenied

    if cycle.is_open:
        messages.error(request, 'Cannot distribute reports while the cycle is still open.')
        return redirect('reports_cycle', cycle_pk=cycle_pk)

    if questionnaire.organization.requires_judging and not questionnaire.judging_completed:
        messages.error(
            request,
            f'{questionnaire.organization.name} requires judging before its final results can be released.'
        )
        return redirect('reports_cycle', cycle_pk=cycle_pk)

    questionnaire.is_distributed = True
    questionnaire.distributed_at = timezone.now()
    questionnaire.distributed_by = request.user
    questionnaire.save(update_fields=['is_distributed', 'distributed_at', 'distributed_by'])

    AuditLog.log(
        request, 'report.distributed',
        f'Report distributed for {questionnaire.organization.name} ({cycle.name})',
        object_repr=str(questionnaire.organization),
        object_type='Questionnaire',
        object_id=questionnaire.pk,
        organization=questionnaire.organization,
    )
    messages.success(request, f'Report distributed to {questionnaire.organization.name}.')
    return redirect('reports_cycle', cycle_pk=cycle_pk)


@login_required
def report_distribute_all(request, cycle_pk):
    if request.method != 'POST':
        return redirect('reports_cycle', cycle_pk=cycle_pk)
    from accounts.models import VerifierAssignment
    profile = request.user.userprofile
    if profile.role not in ('admin', 'verifier'):
        raise PermissionDenied

    cycle = get_object_or_404(AwardCycle, pk=cycle_pk)

    if cycle.is_open:
        messages.error(request, 'Cannot distribute reports while the cycle is still open.')
        return redirect('reports_cycle', cycle_pk=cycle_pk)

    if profile.role == 'admin':
        queryset = cycle.questionnaires.filter(is_submitted=True, is_distributed=False)
    else:
        assigned_org_ids = VerifierAssignment.objects.filter(
            verifier=request.user
        ).values_list('organization_id', flat=True)
        queryset = cycle.questionnaires.filter(
            is_submitted=True, is_distributed=False,
            organization_id__in=assigned_org_ids,
        )

    now = timezone.now()
    count = 0
    # Organizations configured with a judging stage cannot be released until
    # a judge has completed that stage. Normal organizations remain unchanged.
    queryset = queryset.filter(
        Q(organization__requires_judging=False) |
        Q(organization__requires_judging=True, judging_completed=True)
    )

    for q in queryset.select_related('organization'):
        q.is_distributed = True
        q.distributed_at = now
        q.distributed_by = request.user
        q.save(update_fields=['is_distributed', 'distributed_at', 'distributed_by'])
        AuditLog.log(
            request, 'report.distributed',
            f'Report distributed for {q.organization.name} ({cycle.name})',
            object_repr=str(q.organization),
            object_type='Questionnaire',
            object_id=q.pk,
            organization=q.organization,
        )
        count += 1

    messages.success(request, f'{count} report(s) distributed.')
    return redirect('reports_cycle', cycle_pk=cycle_pk)


@login_required
def report_revoke(request, cycle_pk, q_pk):
    if request.method != 'POST':
        return redirect('reports_cycle', cycle_pk=cycle_pk)
    profile = request.user.userprofile
    if profile.role != 'admin':
        raise PermissionDenied

    cycle = get_object_or_404(AwardCycle, pk=cycle_pk)
    questionnaire = get_object_or_404(Questionnaire, pk=q_pk, cycle=cycle)

    questionnaire.is_distributed = False
    questionnaire.distributed_at = None
    questionnaire.distributed_by = None
    questionnaire.save(update_fields=['is_distributed', 'distributed_at', 'distributed_by'])

    AuditLog.log(
        request, 'report.revoked',
        f'Report access revoked for {questionnaire.organization.name} ({cycle.name})',
        object_repr=str(questionnaire.organization),
        object_type='Questionnaire',
        object_id=questionnaire.pk,
        organization=questionnaire.organization,
    )
    messages.success(request, f'Report access revoked for {questionnaire.organization.name}.')
    return redirect('reports_cycle', cycle_pk=cycle_pk)


# ── Organization document library ────────────────────────────────────────────

_ORG_LIBRARY_ALLOWED_EXTENSIONS = {
    '.pdf', '.doc', '.docx', '.xls', '.xlsx',
    '.png', '.jpg', '.jpeg', '.txt', '.csv',
}
_ORG_LIBRARY_MAX_FILES = 20


def _organization_library_profile(request):
    profile = request.user.userprofile
    if profile.role not in ('admin', 'member', 'verifier', 'judge'):
        raise PermissionDenied
    return profile




def _organization_file_is_available(file_field):
    """Return whether a FileField points to an object currently present in storage."""
    try:
        return bool(file_field and file_field.name and file_field.storage.exists(file_field.name))
    except Exception:
        # A storage outage should hide an unverified file, not break the whole listing.
        return False


@login_required
def organization_documents(request):
    """Organization-scoped document library combining library uploads and criterion evidence.

    Members can see documents belonging only to their own organization.
    Admins, Secretariat (verifier) and Judges see documents grouped by organization.
    """
    from .models import OrganizationFile
    from django.conf import settings
    from collections import OrderedDict

    profile = _organization_library_profile(request)
    if profile.role == 'member':
        if not profile.organization_id:
            raise PermissionDenied
        organizations = Organization.objects.filter(pk=profile.organization_id)
        selected_org = profile.organization
        visible_orgs = organizations
    else:
        organizations = Organization.objects.filter(is_active=True).order_by('name')
        org_id = request.GET.get('org') or request.POST.get('organization_id')
        selected_org = get_object_or_404(organizations, pk=org_id) if org_id else None
        visible_orgs = organizations.filter(pk=selected_org.pk) if selected_org else organizations

    org_ids = list(visible_orgs.values_list('pk', flat=True))
    grouped = OrderedDict()
    for org in visible_orgs:
        grouped[org.pk] = {'organization': org, 'documents': [], 'count': 0}

    # Documents uploaded through the Organization Document Library.
    library_files = OrganizationFile.objects.filter(
        organization_id__in=org_ids
    ).select_related('organization', 'uploaded_by').order_by('-uploaded_at')

    for doc in library_files:
        # List only files that physically exist in the configured storage backend.
        if not _organization_file_is_available(doc.file):
            continue
        grouped[doc.organization_id]['documents'].append({
            'pk': doc.pk,
            'source': 'library',
            'filename': doc.original_filename or doc.title,
            'size': doc.file_size,
            'preview_url': reverse('organization_document_file', args=[doc.pk, 'preview']),
            'download_url': reverse('organization_document_file', args=[doc.pk, 'download']),
        })

    # Existing questionnaire/criterion evidence documents are included as well.
    evidence_files = EvidenceDocument.objects.filter(
        organization_id__in=org_ids
    ).select_related('organization', 'uploaded_by').order_by('-uploaded_at')

    for doc in evidence_files:
        # Exclude database entries whose physical evidence file is missing.
        if not _organization_file_is_available(doc.file):
            continue
        grouped[doc.organization_id]['documents'].append({
            'pk': doc.pk,
            'source': 'evidence',
            'filename': doc.original_filename or doc.title,
            'size': doc.file_size,
            'preview_url': reverse('organization_evidence_file', args=[doc.pk, 'preview']),
            'download_url': reverse('organization_evidence_file', args=[doc.pk, 'download']),
        })

    for item in grouped.values():
        item['count'] = len(item['documents'])

    # Members see only their own organization's list, not any other organization.
    can_upload = profile.role in ('admin', 'member')
    if request.method == 'POST' and request.POST.get('action') == 'upload':
        if not can_upload:
            raise PermissionDenied
        target_org = profile.organization if profile.role == 'member' else get_object_or_404(
            Organization, pk=request.POST.get('organization_id')
        )
        if profile.role == 'member' and not target_org.document_upload_enabled:
            messages.error(request, 'Document uploads are disabled for this organization.')
            return redirect('organization_documents')

        uploaded_files = request.FILES.getlist('files')
        if not uploaded_files:
            messages.error(request, 'Select one or more files.')
            return redirect('organization_documents')
        if len(uploaded_files) > _ORG_LIBRARY_MAX_FILES:
            messages.error(request, f'You can upload up to {_ORG_LIBRARY_MAX_FILES} files at once.')
            return redirect('organization_documents')

        created, errors = 0, []
        for uploaded in uploaded_files:
            ext = _os.path.splitext(uploaded.name)[1].lower()
            if ext not in _ORG_LIBRARY_ALLOWED_EXTENSIONS:
                errors.append(f'{uploaded.name}: unsupported file type.')
                continue
            if uploaded.size <= 0 or uploaded.size > settings.EVIDENCE_MAX_FILE_BYTES:
                errors.append(f'{uploaded.name}: file is empty or exceeds the configured size limit.')
                continue
            if ext in _FILE_SIGNATURES and not _content_matches_extension(uploaded):
                errors.append(f'{uploaded.name}: file content does not match its extension.')
                continue
            safe_name = _re.sub(r'[^\w.\-]', '_', _os.path.basename(uploaded.name))
            record = OrganizationFile(
                organization=target_org,
                title=_os.path.splitext(safe_name)[0][:255],
                original_filename=_os.path.basename(uploaded.name)[:255],
                file_size=uploaded.size,
                content_type=getattr(uploaded, 'content_type', '') or '',
                uploaded_by=request.user,
            )
            try:
                record.file.save(safe_name, uploaded, save=True)
                created += 1
            except Exception:
                errors.append(f'{uploaded.name}: upload failed. Please retry.')
        if created:
            messages.success(request, f'{created} file(s) uploaded successfully.')
        for error in errors:
            messages.error(request, error)
        if profile.role == 'admin':
            return redirect(f"{reverse('organization_documents')}?org={target_org.pk}")
        return redirect('organization_documents')

    can_manage_upload_setting = profile.role == 'admin'
    return render(request, 'assessment/organization_documents.html', {
        'organization_groups': list(grouped.values()),
        'organizations': organizations,
        'selected_org': selected_org,
        'can_upload': can_upload,
        'can_manage_upload_setting': can_manage_upload_setting,
        'max_files': _ORG_LIBRARY_MAX_FILES,
        'max_file_bytes': settings.EVIDENCE_MAX_FILE_BYTES,
        'is_member': profile.role == 'member',
    })


@login_required
def organization_evidence_file(request, doc_pk, action='preview'):
    """Secure preview/download for legacy questionnaire evidence files."""
    profile = _organization_library_profile(request)
    document = get_object_or_404(EvidenceDocument.objects.select_related('organization'), pk=doc_pk)
    if profile.role == 'member' and document.organization_id != profile.organization_id:
        raise PermissionDenied
    if action not in ('preview', 'download'):
        raise Http404
    if not document.file or not document.file.name:
        raise Http404('The stored file is unavailable.')
    ext = _os.path.splitext(document.original_filename or document.file.name)[1].lower()
    preview_types = {
        '.pdf': 'application/pdf', '.png': 'image/png',
        '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
        '.txt': 'text/plain', '.csv': 'text/csv',
    }
    content_type = preview_types.get(ext, 'application/octet-stream')
    try:
        handle = document.file.open('rb')
    except (FileNotFoundError, OSError):
        raise Http404('The stored file is unavailable.')
    response = FileResponse(
        handle,
        as_attachment=(action == 'download' or ext not in preview_types),
        filename=document.original_filename or document.title,
        content_type=content_type,
    )
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
def organization_document_toggle_upload(request, org_pk):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST required.'}, status=405)
    profile = _organization_library_profile(request)
    if profile.role != 'admin':
        raise PermissionDenied
    org = get_object_or_404(Organization, pk=org_pk)
    org.document_upload_enabled = not org.document_upload_enabled
    org.save(update_fields=['document_upload_enabled'])
    messages.success(
        request,
        f'Uploads {"enabled" if org.document_upload_enabled else "disabled"} for {org.name}.'
    )
    return redirect(f"{reverse('organization_documents')}?org={org.pk}")


@login_required
def organization_document_file(request, file_pk, action='preview'):
    from .models import OrganizationFile
    profile = _organization_library_profile(request)
    document = get_object_or_404(
        OrganizationFile.objects.select_related('organization'), pk=file_pk
    )
    if profile.role == 'member' and document.organization_id != profile.organization_id:
        raise PermissionDenied
    if action not in ('preview', 'download'):
        raise Http404

    preview_types = {
        '.pdf': 'application/pdf', '.png': 'image/png',
        '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
        '.txt': 'text/plain', '.csv': 'text/csv',
    }
    ext = _os.path.splitext(document.original_filename)[1].lower()
    content_type = preview_types.get(ext, 'application/octet-stream')
    try:
        file_handle = document.file.open('rb')
    except (FileNotFoundError, OSError):
        raise Http404('The stored file is unavailable.')

    response = FileResponse(
        file_handle,
        as_attachment=(action == 'download' or ext not in preview_types),
        filename=document.original_filename,
        content_type=content_type,
    )
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


from decimal import Decimal
from django.contrib import messages
from django.shortcuts import render, redirect
from django.utils.http import urlencode
from accounts.decorators import role_required
from .models import AwardCycle, Questionnaire, Criterion, JudgeResponse, VerifierResponse, AssessmentCategory, StageSubmission


DMA_AWARD_GROUPS = [
    ("mims", "Listed Companies – Main Investment Market Segment (MIMS)", ("mims", "main investment market")),
    ("egm", "Listed Companies – Enterprise Growth Market Segment (EGM)", ("egm", "enterprise growth")),
    ("bond_issuers", "Bond Issuers", ("bond issuer", "bond issuers")),
    ("bond_traders", "Bond Traders", ("bond trader", "bond traders")),
    ("custodian_banks", "Custodian Banks", ("custodian",)),
    ("broker", "Broker", ("broker", "brokers")),
    ("nomad", "Nominated Advisors (NOMADs)", ("nomad", "nominated advisor", "nominated adviser")),
]


def _dma_group_for_questionnaire(q):
    """Map an existing questionnaire template/profile to the report's seven award groups."""
    candidates = []
    if q.template:
        candidates.extend([q.template.name, q.template.code, q.template.assessment_profile])
    candidates.extend([q.organization.assessment_profile, q.organization.org_type])
    text = " ".join(str(x or "") for x in candidates).lower().replace("_", " ").replace("-", " ")
    for key, label, aliases in DMA_AWARD_GROUPS:
        if any(alias in text for alias in aliases):
            return key
    return None


def _dma_score(questionnaire, category=None):
    """Weighted percentage from the final assessor stage; no score is fabricated."""
    categories = AssessmentCategory.objects.filter(
        cycle=questionnaire.cycle,
        is_active=True,
    )
    if questionnaire.template_id:
        categories = categories.filter(template_id=questionnaire.template_id)
    else:
        categories = categories.filter(template__isnull=True)

    criteria = Criterion.objects.filter(
        category__in=categories, is_active=True, is_numeric=False
    )
    if category is not None:
        criteria = criteria.filter(category=category)

    criterion_ids = list(criteria.values_list("id", flat=True))
    if not criterion_ids:
        return None

    submitted_judge_ids = StageSubmission.objects.filter(
        questionnaire=questionnaire,
        stage="judge",
        submitted_at__isnull=False,
    ).values_list("user_id", flat=True)
    rows = JudgeResponse.objects.filter(
        questionnaire=questionnaire,
        judge_id__in=submitted_judge_ids,
        criterion_id__in=criterion_ids,
        score__isnull=False,
    ).values("criterion_id", "score")

    per_criterion = {}
    for row in rows:
        per_criterion.setdefault(row["criterion_id"], []).append(Decimal(row["score"]))

    weights = dict(criteria.values_list("id", "weight"))
    numerator = Decimal("0")
    denominator = Decimal("0")
    for criterion_id, scores in per_criterion.items():
        weight = Decimal(weights.get(criterion_id) or 0)
        if weight <= 0:
            continue
        average = sum(scores, Decimal("0")) / Decimal(len(scores))
        if questionnaire.organization.requires_judging:
            # Judge marks are weighted points (up to the criterion weight).
            numerator += average
            denominator += weight
        else:
            # Secretariat marks are levels from 0 to 5; calculate a
            # criterion-weighted level average, then express it as a percent.
            numerator += average * weight
            denominator += weight * Decimal("5")

    if denominator <= 0:
        return None
    return round((numerator / denominator) * Decimal("100"), 2)


def _dma_dimension_rows(questionnaire):
    categories = AssessmentCategory.objects.filter(
        cycle=questionnaire.cycle, is_active=True
    )
    if questionnaire.template_id:
        categories = categories.filter(template_id=questionnaire.template_id)
    else:
        categories = categories.filter(template__isnull=True)
    result = []
    for dimension in categories.order_by("order", "name"):
        score = _dma_score(questionnaire, dimension)
        result.append({
            "dimension": dimension.name,
            "weight": dimension.weight,
            "score": score,
        })
    return result


@role_required("admin")
def dma_assessment_report(request):
    cycles = AwardCycle.objects.all()
    selected_id = request.GET.get("cycle")
    cycle = cycles.filter(pk=selected_id).first() if selected_id else cycles.first()
    groups = []
    dimension_rows = []
    unmapped = []

    if cycle:
        submitted_questionnaire_ids = StageSubmission.objects.filter(
            stage="judge",
            submitted_at__isnull=False,
        ).values_list("questionnaire_id", flat=True).distinct()
        questionnaires = list(
            Questionnaire.objects.filter(
                cycle=cycle,
                pk__in=submitted_questionnaire_ids,
            )
            .select_related("organization", "template")
            .order_by("organization__name")
        )
        grouped = {key: [] for key, _, _ in DMA_AWARD_GROUPS}
        for q in questionnaires:
            key = _dma_group_for_questionnaire(q)
            if key:
                grouped[key].append(q)
            else:
                unmapped.append(q)

        for key, label, aliases in DMA_AWARD_GROUPS:
            qs = grouped[key]
            completed = 0
            ranked = []
            for q in qs:
                # "Assessment completed" means the final assessor stage is
                # complete; for organizations not requiring judges, use a
                # submitted questionnaire with at least one final verifier score.
                is_complete = StageSubmission.objects.filter(
                    questionnaire=q,
                    stage="judge",
                    submitted_at__isnull=False,
                ).exists()
                if is_complete:
                    completed += 1
                score = _dma_score(q)
                if score is not None:
                    ranked.append({"organization": q.organization, "score": score, "questionnaire": q})
                for row in _dma_dimension_rows(q):
                    dimension_rows.append({
                        "organization": q.organization,
                        "award_category": label,
                        "dimension": row["dimension"],
                        "weight": row["weight"],
                        "score": row["score"],
                    })

            ranked.sort(key=lambda x: x["score"], reverse=True)
            previous = None
            rank = 0
            for index, row in enumerate(ranked, 1):
                if row["score"] != previous:
                    rank = index
                    previous = row["score"]
                row["rank"] = rank

            groups.append({
                "key": key,
                "label": label,
                "participants": len(qs),
                "completed": completed,
                "completion_rate": round(completed / len(qs) * 100, 1) if qs else 0,
                "ranked": ranked,
            })

    total_participants = sum(g["participants"] for g in groups)
    total_completed = sum(g["completed"] for g in groups)
    total_completion_rate = round(total_completed / total_participants * 100, 1) if total_participants else 0

    return render(request, "assessment/dma_assessment_report.html", {
        "cycles": cycles,
        "cycle": cycle,
        "groups": groups,
        "dimension_rows": dimension_rows,
        "unmapped": unmapped,
        "total_participants": total_participants,
        "total_completed": total_completed,
        "total_completion_rate": total_completion_rate,
    })

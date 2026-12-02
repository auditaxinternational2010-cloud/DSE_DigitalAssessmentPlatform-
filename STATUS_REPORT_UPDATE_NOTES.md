STATUS REPORT UPDATE

Changes:
- Status Report now groups questionnaires into separate tables by QuestionnaireTemplate name.
- Only questionnaires in the open cycle that are member-submitted, require judging, and have all applicable Secretariat categories submitted are included.
- Added Export to Excel endpoint. Workbook contains a Summary worksheet and one worksheet per questionnaire template represented in the report. Worksheet names are sanitized to Excel's 31-character limit and made unique.
- No database migration is required.

Important workflow note:
The current project does not define a per-questionnaire judge assignment model. The judge dashboard explicitly makes all active users with UserProfile role='judge' available to assess all released questionnaires. Therefore the matrix and remaining count use all active judge accounts, matching the current application's workflow. If per-questionnaire assignment is desired, that requires a separate assignment model and workflow change.

Files changed:
- assessment/views.py
- assessment/urls.py
- assessment/templates/assessment/status_report.html

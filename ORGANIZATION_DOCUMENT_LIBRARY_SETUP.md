# Organization Document Library

## Features
- Members upload multiple files at once and see only their own organization's files.
- Members preview supported PDF/image/text files in the browser and download files.
- Admins can upload files for a selected organization and enable/disable that organization's uploads.
- Secretariat (`verifier`) and Judges (`judge`) can browse all organizations' files and preview/download them.
- Files are stored using Django's configured default storage backend. In production this should be the configured DigitalOcean Spaces backend.

## Deployment
1. Review the changed files and commit them to GitHub.
2. Ensure `django-storages[s3]>=1.14` and the DigitalOcean Spaces environment variables are configured.
3. Deploy the application.
4. Run `python manage.py migrate`.
5. Test upload, preview, download, organization isolation, and admin upload toggle.

## Upload rules
- Up to 20 files per upload submission.
- Allowed extensions: PDF, DOC, DOCX, XLS, XLSX, PNG, JPG, JPEG, TXT, CSV.
- Per-file size limit uses `EVIDENCE_MAX_FILE_BYTES`.
- The organization upload flag defaults to enabled for existing organizations.

## Security
- File endpoints require authentication.
- Members can only access files belonging to their own organization.
- Admin, Secretariat and Judges can view all organization files.
- Preview is inline only for PDF, common image formats, TXT and CSV. Other formats are downloaded as attachments.
- Admin-only POST action controls the organization upload flag.

This module creates a separate `OrganizationFile` model. It does not alter existing criterion-linked `EvidenceDocument` records.

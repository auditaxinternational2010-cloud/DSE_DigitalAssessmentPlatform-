# Adds the organization-level document upload permission flag.
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0015_participationrequest_questionnaires'),
    ]

    operations = [
        migrations.AddField(
            model_name='organization',
            name='document_upload_enabled',
            field=models.BooleanField(
                default=True,
                help_text='Allows this organization members to upload files to the organization document library.',
            ),
        ),
    ]

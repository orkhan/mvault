from django.db import migrations, models
from django.db.models import OuterRef, Subquery


def inherit_project_type(apps, schema_editor):
    Folder = apps.get_model("mvault_app", "Folder")
    Project = apps.get_model("mvault_app", "Project")
    Folder.objects.update(folder_type=Subquery(Project.objects.filter(pk=OuterRef("project_id")).values("project_type")[:1]))


class Migration(migrations.Migration):

    dependencies = [
        ("mvault_app", "0010_user_oidc_subject"),
    ]

    operations = [
        migrations.AddField(
            model_name="folder",
            name="folder_type",
            field=models.CharField(choices=[("password_vault", "Passwords"), ("bank_cards_vault", "Bank Cards"), ("secret_vault", "Secrets"), ("json_vault", "JSON"), ("file_vault", "Files")], default="", max_length=24),
            preserve_default=False,
        ),
        # Existing folders keep the behaviour they had: the type of their project. Reversing drops the column.
        migrations.RunPython(inherit_project_type, migrations.RunPython.noop),
    ]

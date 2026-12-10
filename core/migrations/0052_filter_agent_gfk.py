import django.db.models.deletion
from django.db import migrations, models
from django.contrib.contenttypes.models import ContentType


def copy_openai_links_to_gfk(apps, schema_editor):
    Filter = apps.get_model("core", "Filter")
    OpenAIAgent = apps.get_model("core", "OpenAIAgent")
    try:
        openai_ct = ContentType.objects.get(app_label="core", model="openaiagent")
    except Exception:
        return
    Filter.objects.filter(agent__isnull=False).update(
        agent_content_type_id=openai_ct.id, agent_object_id=models.F("agent_id")
    )


def copy_gfk_links_back_to_fk(apps, schema_editor):
    Filter = apps.get_model("core", "Filter")
    OpenAIAgent = apps.get_model("core", "OpenAIAgent")
    try:
        openai_ct = ContentType.objects.get(app_label="core", model="openaiagent")
    except Exception:
        return
    for flt in Filter.objects.filter(
        agent_content_type_id=openai_ct.id, agent_object_id__isnull=False
    ):
        if OpenAIAgent.objects.filter(pk=flt.agent_object_id).exists():
            flt.agent_id = flt.agent_object_id
            flt.save(update_fields=["agent"])


class Migration(migrations.Migration):
    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("core", "0051_decisions_agent"),
    ]

    operations = [
        migrations.AddField(
            model_name="filter",
            name="agent_content_type",
            field=models.ForeignKey(
                blank=True,
                default=None,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="filter_agents",
                to="contenttypes.contenttype",
            ),
        ),
        migrations.AddField(
            model_name="filter",
            name="agent_object_id",
            field=models.PositiveIntegerField(blank=True, default=None, null=True),
        ),
        migrations.RunPython(copy_openai_links_to_gfk, copy_gfk_links_back_to_fk),
        migrations.RemoveField(model_name="filter", name="agent"),
    ]

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('budgeting', '0018_budget_standing_currency'),
    ]

    operations = [
        migrations.AddField(
            model_name='userpreferences',
            name='commitments_in_budget',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='userpreferences',
            name='fixed_group_ids',
            field=models.JSONField(blank=True, default=list),
        ),
    ]

from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('budgeting', '0019_budget_settings_preferences'),
    ]

    operations = [
        migrations.AddField(
            model_name='commitment',
            name='total_amount',
            field=models.DecimalField(decimal_places=2, default=Decimal('0'), max_digits=14),
        ),
        migrations.AddField(
            model_name='commitment',
            name='down_payment',
            field=models.DecimalField(decimal_places=2, default=Decimal('0'), max_digits=14),
        ),
        migrations.AddField(
            model_name='commitment',
            name='down_payment_date',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='commitmentscheduleline',
            name='kind',
            field=models.CharField(default='installment', max_length=16),
        ),
    ]

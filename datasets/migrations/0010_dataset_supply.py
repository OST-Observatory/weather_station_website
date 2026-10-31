from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('datasets', '0009_rename_uploadsigningkey_index'),
    ]

    operations = [
        migrations.AddField(
            model_name='dataset',
            name='supply_voltage',
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='dataset',
            name='supply_current',
            field=models.FloatField(blank=True, null=True),
        ),
    ]

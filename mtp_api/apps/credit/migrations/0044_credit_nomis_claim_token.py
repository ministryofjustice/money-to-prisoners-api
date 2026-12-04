from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('credit', '0043_nomis_credit_attempt')]

    operations = [
        migrations.AddField(
            model_name='credit',
            name='nomis_claim_token',
            field=models.UUIDField(
                null=True, editable=False, db_comment='Identifier of the current automatic NOMIS credit attempt.',
            ),
        ),
    ]

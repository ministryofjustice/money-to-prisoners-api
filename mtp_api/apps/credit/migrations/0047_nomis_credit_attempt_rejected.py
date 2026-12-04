from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('credit', '0046_nomis_credit_claim_release'),
    ]

    operations = [
        migrations.AddField(
            model_name='nomiscreditattempt',
            name='rejected',
            field=models.BooleanField(default=False, db_comment='NOMIS definitively rejected the automatic POST.'),
        ),
    ]

from django.contrib.postgres.functions import RandomUUID
from django.db import migrations


def initialise_claim_tokens(apps, schema_editor):
    credit = apps.get_model('credit', 'Credit')
    credit.objects.using(schema_editor.connection.alias).filter(
        nomis_claim_token__isnull=True, nomis_attempt__isnull=False,
    ).update(nomis_claim_token=RandomUUID())


class Migration(migrations.Migration):
    dependencies = [('credit', '0044_credit_nomis_claim_token')]

    operations = [migrations.RunPython(initialise_claim_tokens, migrations.RunPython.noop)]

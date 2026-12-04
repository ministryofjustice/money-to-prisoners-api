
from rest_framework.test import APITestCase


class TestSwagger(APITestCase):

    def test_get(self):
        response = self.client.get(
            '/swagger/?format=openapi',
            follow=True
        )
        self.assertEqual(response.status_code, 200)
        claim = response.data['paths']['/credits/{credit_id}/actions/claim-nomis-credit/']['post']
        self.assertEqual(claim['operationId'], 'credits_actions_claim_nomis_credit')
        release = response.data['paths']['/credits/{credit_id}/actions/release-nomis-credit-claim/']['post']
        self.assertEqual(release['operationId'], 'credits_actions_release_nomis_credit_claim')
        rejection = response.data['paths']['/credits/{credit_id}/actions/record-nomis-credit-rejection/']['post']
        self.assertEqual(rejection['operationId'], 'credits_actions_record_nomis_credit_rejection')
        self.assertCountEqual(response.data['definitions']['NomisCreditClaim']['required'], [
            'prison', 'prisoner_number', 'amount',
        ])
        claim_token = response.data['definitions']['NomisCreditClaim']['properties']['claim_token']
        self.assertEqual(claim_token['format'], 'uuid')
        self.assertEqual(response.data['definitions']['NomisCreditRelease']['required'], ['claim_token'])
        self.assertEqual(response.data['definitions']['NomisCreditToken']['required'], ['claim_token'])

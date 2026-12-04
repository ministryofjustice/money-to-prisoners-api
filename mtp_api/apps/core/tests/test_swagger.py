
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
        self.assertCountEqual(response.data['definitions']['NomisCreditClaim']['required'], [
            'prison', 'prisoner_number', 'amount',
        ])
        self.assertEqual(response.data['definitions']['NomisCreditRelease']['required'], ['claim_token'])

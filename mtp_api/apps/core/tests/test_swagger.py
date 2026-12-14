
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
        self.assertCountEqual(response.data['definitions']['NomisCreditClaim']['required'], [
            'prison', 'prisoner_number', 'amount', 'claim_token',
        ])
        claim_token = response.data['definitions']['NomisCreditClaim']['properties']['claim_token']
        self.assertEqual(claim_token['format'], 'uuid')

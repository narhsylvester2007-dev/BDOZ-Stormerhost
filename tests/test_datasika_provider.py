import unittest
from unittest.mock import patch

from app.services import datasika, provider


class _Response:
    def __init__(self, data, status_code=200):
        self.data = data
        self.status_code = status_code

    def json(self):
        return self.data


class DataSikaProviderTests(unittest.TestCase):
    def test_catalog_maps_data_sika_networks_and_product_ids(self):
        response = _Response({
            'services': {
                'data_bundles': {
                    'available': True,
                    'items': [
                        {'product_id': 'mtn-5', 'network': 'MTN', 'bundle_gb': 5,
                         'price': 21, 'currency': 'GHS'},
                        {'product_id': 'at-2', 'network': 'AirtelTigo', 'bundle_gb': 2,
                         'price': 8, 'currency': 'GHS'},
                    ],
                },
            },
        })
        with patch('app.services.datasika.requests.request', return_value=response):
            bundles = datasika.get_bundles('AT')

        self.assertEqual(bundles['status'], 'success')
        self.assertEqual(bundles['data']['bundles'], [{
            'plan_id': 'at-2',
            'product_id': 'at-2',
            'plan_name': '2GB',
            'price': 8.0,
            'network': 'AT',
        }])

    def test_order_uses_product_id_and_transaction_reference_idempotency_key(self):
        with patch('app.services.datasika.get_bundles', return_value={
            'status': 'success',
            'data': {'bundles': [{
                'product_id': 'mtn-5', 'plan_name': '5GB', 'network': 'MTN',
            }]},
        }), patch('app.services.datasika.requests.post', return_value=_Response({
            'order_id': 'API-1',
            'status': 'Pending',
        }, 202)) as post:
            result = datasika.place_order('MTN', '5 GB', '0241234567', 'API_abcd1234')

        self.assertEqual(result['status'], 1)
        self.assertEqual(result['order_id'], 'API-1')
        args, kwargs = post.call_args
        self.assertTrue(args[0].endswith('/api-buy-data'))
        self.assertEqual(kwargs['json'], {'product_id': 'mtn-5', 'recipient': '0241234567'})
        self.assertEqual(kwargs['headers']['Idempotency-Key'], 'API_abcd1234')

    def test_order_without_idempotency_key_is_rejected_before_request(self):
        with patch('app.services.datasika.requests.post') as post:
            result = datasika.place_order('MTN', '5GB', '0241234567')

        self.assertEqual(result['status'], 0)
        self.assertFalse(result['outcome_unknown'])
        post.assert_not_called()

    def test_conflict_is_ambiguous_and_statuses_respect_terminal_flag(self):
        with patch('app.services.datasika.get_bundles', return_value={
            'status': 'success',
            'data': {'bundles': [{
                'product_id': 'mtn-5', 'plan_name': '5GB', 'network': 'MTN',
            }]},
        }), patch('app.services.datasika.requests.post', return_value=_Response({
            'error': 'request_in_progress',
        }, 409)):
            result = datasika.place_order('MTN', '5GB', '0241234567', 'API_abcd1234')

        self.assertEqual(result['status'], 0)
        self.assertTrue(result['outcome_unknown'])
        self.assertEqual(datasika._normalize_status('delivered', terminal=True), 'completed')
        self.assertEqual(datasika._normalize_status('failed', terminal=False), 'processing')
        self.assertEqual(datasika._normalize_status('refund_processing', terminal=False), 'processing')
        self.assertEqual(datasika._normalize_status('pending', terminal=False, held_for_review=True), 'on_hold')

    def test_status_request_maps_data_sika_order_state(self):
        with patch('app.services.datasika.requests.request', return_value=_Response({
            'order_id': 'API-1',
            'status': 'delivered',
            'terminal': True,
        })):
            result = datasika.get_order_status('API-1')

        self.assertEqual(result['status'], 'success')
        self.assertEqual(result['data']['status'], 'completed')
        self.assertTrue(result['data']['terminal'])

    def test_provider_router_dispatches_data_sika_operations(self):
        with patch.object(provider, 'get_provider_for_network', return_value='datasika'), \
                patch('app.services.datasika.place_order', return_value={'status': 1}) as place, \
                patch('app.services.datasika.get_order_status', return_value={'status': 'success'}) as status, \
                patch('app.services.datasika.get_balance', return_value={'status': 'success'}) as balance, \
                patch('app.services.datasika.get_bundles', return_value={'status': 'success'}) as bundles:
            order_result = provider.place_order('MTN', '5GB', '0241234567', 'API_ref')
            status_result = provider.get_order_status('API-1', 'datasika')
            balance_result = provider.get_balance('datasika')
            catalog_result = provider.get_bundles('MTN', 'datasika')

        self.assertEqual(order_result['provider'], 'datasika')
        self.assertEqual(status_result['status'], 'success')
        self.assertEqual(balance_result['status'], 'success')
        self.assertEqual(catalog_result['status'], 'success')
        place.assert_called_once()
        status.assert_called_once_with('API-1')
        balance.assert_called_once_with()
        bundles.assert_called_once_with('MTN')


if __name__ == '__main__':
    unittest.main()

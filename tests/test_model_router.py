# -*- coding: utf-8 -*-
from __future__ import annotations

import unittest

from model_router import (
    FAST_MODEL_ID,
    PRO_MODEL_ID,
    ModelRouter,
    fallback_models,
    is_approved_model,
)


class ModelRouterTests(unittest.TestCase):
    def test_default_router_is_fixed_to_approved_deepseek_models(self):
        router = ModelRouter()

        models = router.get_current_models()

        self.assertEqual(PRO_MODEL_ID, models["pro"]["id"])
        self.assertEqual(FAST_MODEL_ID, models["fast"]["id"])
        self.assertFalse(router.allow_network_refresh)

    def test_catalog_refresh_updates_metadata_without_changing_ids(self):
        def fake_catalog(_url: str, _timeout: float) -> dict:
            return {
                "data": [
                    {
                        "id": PRO_MODEL_ID,
                        "name": "Approved Pro",
                        "context_length": 1_000_000,
                        "pricing": {"prompt": "0.000001", "completion": "0.000004"},
                    },
                    {
                        "id": FAST_MODEL_ID,
                        "name": "Approved Fast",
                        "context_length": 500_000,
                        "pricing": {"prompt": "0.0000001", "completion": "0.0000002"},
                    },
                    {
                        "id": "unknown/free-model",
                        "name": "Must be ignored",
                        "context_length": 2_000_000,
                        "pricing": {"prompt": "0", "completion": "0"},
                    },
                ]
            }

        router = ModelRouter(fetch_catalog=fake_catalog)
        router.update_models()
        models = router.get_current_models()

        self.assertEqual(PRO_MODEL_ID, models["pro"]["id"])
        self.assertEqual(FAST_MODEL_ID, models["fast"]["id"])
        self.assertEqual(1.0, models["pro"]["input_price_per_million"])
        self.assertEqual(4.0, models["pro"]["output_price_per_million"])
        self.assertEqual(0.032, models["pro"]["estimated_two_stage_cost_usd"])

    def test_fallback_contract_and_allowlist_are_explicit(self):
        self.assertEqual((PRO_MODEL_ID, FAST_MODEL_ID), fallback_models(PRO_MODEL_ID))
        self.assertEqual((FAST_MODEL_ID,), fallback_models(FAST_MODEL_ID))
        self.assertTrue(is_approved_model(PRO_MODEL_ID))
        self.assertFalse(is_approved_model("unknown/free-model"))


if __name__ == "__main__":
    unittest.main()

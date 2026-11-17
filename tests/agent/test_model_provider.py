import os
import unittest
from unittest import mock

from runtime import model_provider


class ModelProviderTests(unittest.TestCase):
    def test_openai_models_keep_the_original_responses_path(self):
        provider, name, external = model_provider('gpt-6-luna')
        self.assertEqual((name, external, provider._use_responses), ('gpt-6-luna', False, True))

    def test_rightnow_models_use_chat_completions_with_their_own_key(self):
        with mock.patch.dict(os.environ, {'RIGHTNOW_API_KEY': 'test-key'}):
            provider, name, external = model_provider('rightnow:deepseek-v4-1-flash')
        self.assertEqual((name, external, provider._use_responses), ('deepseek-v4-1-flash', True, False))

    def test_missing_key_is_a_clear_error(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, 'RIGHTNOW_API_KEY'):
                model_provider('rightnow:qwen3-8-27b')

    def test_unknown_prefix_is_treated_as_an_openai_model_name(self):
        self.assertEqual(model_provider('ft:gpt-6-luna:custom')[1:], ('ft:gpt-6-luna:custom', False))


if __name__ == '__main__':
    unittest.main()

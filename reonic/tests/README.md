# reonic/tests

Tests that run on a clean clone, without keys and without Reonic's data:

- `python -m unittest reonic/tests/test_public_clone_and_killer_flow.py reonic/tests/test_listener_adapter.py -v` (one test is skipped without Reonic's full checklist)
- `node --test reonic/tests/test_overlay.mjs reonic/tests/test_client_qa.mjs`

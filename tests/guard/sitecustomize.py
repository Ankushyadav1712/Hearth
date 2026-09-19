# Loaded by every Python a test starts (tests/conftest.py puts this folder on PYTHONPATH), so
# child processes get the same guard as the test itself.
import hearth_test_guard

hearth_test_guard.install()

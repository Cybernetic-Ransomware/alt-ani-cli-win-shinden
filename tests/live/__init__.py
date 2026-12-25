import pytest

# pytest rewrites only test modules by itself, so python -O would strip every check in support.py
pytest.register_assert_rewrite(f"{__name__}.support")

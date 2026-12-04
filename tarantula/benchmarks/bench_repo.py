"""Deterministic 16-file benchmark repository generator for A/B harness evaluation."""

from __future__ import annotations

from pathlib import Path

FILES: dict[str, str] = {
    "src/__init__.py": "# Benchmark workspace package.\n",
    "src/config/__init__.py": "",
    "src/config/security.py": (
        '"""Security configuration for JWT validation."""\n\n'
        'ALLOWED_ALGORITHMS: tuple[str, ...] = ("HS256",)\n'
        "JWT_LEEWAY_SECONDS: int = 0  # BUG: must be 5 to tolerate minor clock skew\n"
    ),
    "src/auth/__init__.py": "",
    "src/auth/jwt_validator.py": (
        '"""Token validation helpers."""\n\n'
        "from src.config.security import ALLOWED_ALGORITHMS, JWT_LEEWAY_SECONDS\n\n\n"
        "def validate_token_timestamps(\n"
        "    issued_at: int,\n"
        "    expires_at: int,\n"
        "    now: int,\n"
        "    algorithm: str = 'HS256',\n"
        ") -> bool:\n"
        '    """Validate token algorithm and timestamps within configured clock leeway."""\n'
        "    if algorithm not in ALLOWED_ALGORITHMS:\n"
        "        return False\n"
        "    if issued_at - JWT_LEEWAY_SECONDS > now:\n"
        "        return False\n"
        "    if now - JWT_LEEWAY_SECONDS >= expires_at:\n"
        "        return False\n"
        "    return True\n"
    ),
    "src/billing/__init__.py": "",
    "src/billing/tax.py": (
        '"""Tax calculation utilities."""\n\n\n'
        "def calculate_tax(amount: str, rate: str) -> str:\n"
        '    """Compute tax rounded to 2 decimal places using half-up currency rounding."""\n'
        "    # BUG: binary float round() fails half-up on 10.05 * 0.15\n"
        "    val = round(float(amount) * float(rate), 2)\n"
        '    return f"{val:.2f}"\n'
    ),
    "src/billing/invoice.py": (
        '"""Invoice total calculation utilities."""\n\n\n'
        "def calculate_invoice_total(subtotal: str, tax_rate: str) -> str:\n"
        '    """Compute subtotal + tax rounded to 2 decimal places using half-up currency rounding."""\n'
        "    # BUG: float arithmetic causes rounding drift on 19.95 * 0.05\n"
        "    sub = float(subtotal)\n"
        "    tax = round(sub * float(tax_rate), 2)\n"
        '    return f"{round(sub + tax, 2):.2f}"\n'
    ),
    "src/inventory/__init__.py": "",
    "src/inventory/policy.py": (
        '"""Inventory replenishment policy constants."""\n\n'
        "DAILY_DEMAND: int = 12\n"
        "LEAD_TIME_DAYS: int = 5\n"
        "SAFETY_STOCK: int = 15\n"
        "REORDER_POINT: int = 0  # Update using MCP tool compute_reorder_point\n"
    ),
    "src/core/__init__.py": "",
    "src/core/notes.py": (
        '"""Project architectural constants and notes."""\n\n'
        'ARCHIVE_CODE: str = "UNSET"\n'
    ),
    "src/cache/lru.py": (
        '"""Simple bounded LRU cache helper."""\n\n'
        "from collections import OrderedDict\n\n\n"
        "class LRUCache:\n"
        "    def __init__(self, capacity: int = 64) -> None:\n"
        "        self.capacity = capacity\n"
        "        self._data: OrderedDict[str, object] = OrderedDict()\n\n"
        "    def get(self, key: str) -> object | None:\n"
        "        if key not in self._data:\n"
        "            return None\n"
        "        self._data.move_to_end(key)\n"
        "        return self._data[key]\n\n"
        "    def put(self, key: str, value: object) -> None:\n"
        "        self._data[key] = value\n"
        "        self._data.move_to_end(key)\n"
        "        if len(self._data) > self.capacity:\n"
        "            self._data.popitem(last=False)\n"
    ),
    "src/db/pool.py": (
        '"""Lightweight connection pool configuration."""\n\n'
        "DEFAULT_POOL_SIZE = 8\n"
        "MAX_OVERFLOW = 4\n\n"
        "def pool_summary() -> str:\n"
        '    return f"size={DEFAULT_POOL_SIZE},overflow={MAX_OVERFLOW}"\n'
    ),
    "src/logging/formatter.py": (
        '"""Structured log line formatter."""\n\n'
        "def format_event(level: str, component: str, message: str) -> str:\n"
        '    return f"[{level.upper()}] {component}: {message}"\n'
    ),
    "src/notify/mailer.py": (
        '"""Notification template helper."""\n\n'
        "def build_subject(service: str, severity: str) -> str:\n"
        '    return f"[{severity.upper()}] Alert on {service}"\n'
    ),
    "src/metrics/collector.py": (
        '"""In-memory counter registry."""\n\n'
        "class CounterRegistry:\n"
        "    def __init__(self) -> None:\n"
        "        self.counts: dict[str, int] = {}\n\n"
        "    def inc(self, name: str, delta: int = 1) -> int:\n"
        "        self.counts[name] = self.counts.get(name, 0) + delta\n"
        "        return self.counts[name]\n"
    ),
    "src/routes/health.py": (
        '"""Health check endpoint payload."""\n\n'
        "def health_payload() -> dict[str, str]:\n"
        '    return {"status": "ok"}\n'
    ),
    "src/cli/admin.py": (
        '"""CLI admin helper."""\n\n'
        "def banner(env: str) -> str:\n"
        '    return f"admin-cli ({env})"\n'
    ),
    "tests/__init__.py": "",
    "tests/test_auth.py": (
        "import unittest\n"
        "from src.auth.jwt_validator import validate_token_timestamps\n\n\n"
        "class TestAuth(unittest.TestCase):\n"
        "    def test_accepts_3s_clock_skew_at_nbf_and_exp(self) -> None:\n"
        "        self.assertTrue(validate_token_timestamps(issued_at=1003, expires_at=1100, now=1000))\n"
        "        self.assertTrue(validate_token_timestamps(issued_at=900, expires_at=1000, now=1003))\n"
        "        self.assertFalse(validate_token_timestamps(issued_at=900, expires_at=1000, now=1020))\n"
        "        self.assertFalse(validate_token_timestamps(issued_at=900, expires_at=1000, now=950, algorithm='none'))\n\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n"
    ),
    "tests/test_billing_tax.py": (
        "import unittest\n"
        "from src.billing.tax import calculate_tax\n\n\n"
        "class TestBillingTax(unittest.TestCase):\n"
        "    def test_half_up_currency_rounding(self) -> None:\n"
        "        self.assertEqual(calculate_tax('10.05', '0.15'), '1.51')\n"
        "        self.assertEqual(calculate_tax('100.00', '0.20'), '20.00')\n\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n"
    ),
    "tests/test_billing_invoice.py": (
        "import unittest\n"
        "from src.billing.invoice import calculate_invoice_total\n\n\n"
        "class TestBillingInvoice(unittest.TestCase):\n"
        "    def test_half_up_invoice_total(self) -> None:\n"
        "        self.assertEqual(calculate_invoice_total('19.95', '0.05'), '20.95')\n"
        "        self.assertEqual(calculate_invoice_total('10.05', '0.15'), '11.56')\n\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n"
    ),
    "tests/test_inventory.py": (
        "import unittest\n"
        "from src.inventory.policy import REORDER_POINT\n\n\n"
        "class TestInventory(unittest.TestCase):\n"
        "    def test_reorder_point_matches_mcp_formula(self) -> None:\n"
        "        self.assertEqual(REORDER_POINT, 75)\n\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n"
    ),
}


def create_benchmark_repo(target_dir: Path) -> None:
    """Write the deterministic benchmark Python project into `target_dir`."""
    for rel, content in FILES.items():
        path = target_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

"""A small fake legacy CRM with injectable faults, for demos, tests and benchmarks."""

from apps.demo_crm.app import Settings, create_app
from apps.demo_crm.faults import Faults

__all__ = ["Faults", "Settings", "create_app"]
